"""Per-tab CDP automation for Gemini Web on desk.lan.

Coexistence rules (shared Chrome on :9222 with xhs-daemon):
- Connect ONLY to a Gemini tab via ws://<host>:<port>/devtools/page/<tab_id>.
- NEVER touch, navigate, reload, close, or attach to xiaohongshu.com tabs.
- NEVER call Browser.close().
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.parse
import urllib.request
from typing import Any

import websockets

from bridge.config import CDP_HOST, CDP_PORT, DEFAULT_SEARCH_GOOGLE, DEFAULT_TIMEOUT, NOVNC_URL
from bridge.markdown import html_to_markdown

log = logging.getLogger("gemini-bridge")

GEMINI_APP_URL = "https://gemini.google.com/app"
CONV_ID_RE = re.compile(r"/app/([a-zA-Z0-9_-]{8,})")


class BridgeError(RuntimeError):
    """Base error raised by the CDP browser controller."""


class CDPUnavailableError(BridgeError):
    """Chrome remote debugging endpoint could not be reached."""


class LoginRequiredError(BridgeError):
    """Google session appears signed out or blocked by login screen."""


class GenerationTimeoutError(BridgeError):
    """Gemini did not finish generating within the configured timeout."""


def _http_get_json(url: str, timeout: float = 5.0) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _list_page_targets(host: str, port: int) -> list[dict[str, Any]]:
    try:
        targets = _http_get_json(f"http://{host}:{port}/json/list")
    except Exception as exc:
        raise CDPUnavailableError(f"Cannot reach Chrome CDP at {host}:{port}: {exc}") from exc
    return [t for t in targets if t.get("type") == "page"]


def _find_gemini_tab(pages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return an existing Gemini tab; never return non-Gemini tabs."""
    for t in pages:
        url = t.get("url") or ""
        if "gemini.google.com/app" in url:
            return t
    for t in pages:
        url = t.get("url") or ""
        if "gemini.google.com" in url:
            return t
    return None


def _open_tab_via_http(host: str, port: int, target_url: str) -> dict[str, Any] | None:
    encoded = urllib.parse.quote(target_url, safe=":/?&=%-_.")
    req = urllib.request.Request(
        f"http://{host}:{port}/json/new?{encoded}",
        method="PUT",
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data, dict) and data.get("webSocketDebuggerUrl"):
            return data
    return None


async def _open_tab_via_browser_ws(host: str, port: int, target_url: str) -> str | None:
    ver = await asyncio.to_thread(_http_get_json, f"http://{host}:{port}/json/version")
    browser_ws = ver.get("webSocketDebuggerUrl")
    if not browser_ws:
        return None
    async with websockets.connect(browser_ws, open_timeout=5) as ws:
        await ws.send(
            json.dumps(
                {
                    "id": 1,
                    "method": "Target.createTarget",
                    "params": {"url": target_url},
                }
            )
        )
        while True:
            reply = json.loads(await ws.recv())
            if reply.get("id") == 1:
                return (reply.get("result") or {}).get("targetId")


async def _ensure_gemini_tab(host: str, port: int) -> dict[str, Any]:
    pages = await asyncio.to_thread(_list_page_targets, host, port)
    existing = _find_gemini_tab(pages)
    if existing and existing.get("webSocketDebuggerUrl"):
        return existing

    log.info("No Gemini tab found among %d page tab(s); creating dedicated Gemini tab", len(pages))
    try:
        created = await asyncio.to_thread(_open_tab_via_http, host, port, GEMINI_APP_URL)
        if created and created.get("webSocketDebuggerUrl"):
            return created
    except Exception as exc:
        log.debug("PUT /json/new failed (%s); falling back to Target.createTarget", exc)

    target_id = await _open_tab_via_browser_ws(host, port, GEMINI_APP_URL)
    if target_id:
        refreshed = await asyncio.to_thread(_list_page_targets, host, port)
        for t in refreshed:
            if t.get("id") == target_id and t.get("webSocketDebuggerUrl"):
                return t
        found = _find_gemini_tab(refreshed)
        if found and found.get("webSocketDebuggerUrl"):
            return found

    raise CDPUnavailableError("Failed to find or create a Gemini Chrome tab.")


class _TabSession:
    """Thin request-scoped CDP wrapper for a single page WebSocket."""

    def __init__(self, ws):
        self._ws = ws
        self._next_id = 0

    async def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        cid = self._next_id
        await self._ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
        while True:
            raw = await self._ws.recv()
            msg = json.loads(raw)
            if msg.get("id") == cid:
                if "error" in msg:
                    err = msg["error"]
                    raise BridgeError(f"CDP {method} failed: {err.get('message', err)}")
                return msg.get("result") or {}

    async def eval(self, expression: str, *, await_promise: bool = True) -> Any:
        res = await self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            text = (
                details.get("exception", {}).get("description")
                or details.get("text")
                or str(details)
            )
            raise BridgeError(f"Page JS error: {text[:300]}")
        return (res.get("result") or {}).get("value")

    async def click_xy(self, x: float, y: float, delay: float = 0.35) -> None:
        await self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        await self.call(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
        )
        await self.call(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
        )
        if delay > 0:
            await asyncio.sleep(delay)

    async def move_xy(self, x: float, y: float, delay: float = 0.25) -> None:
        await self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        if delay > 0:
            await asyncio.sleep(delay)

    async def press_escape(self) -> None:
        await self.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape"})
        await self.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape"})

    async def press_shift_enter(self) -> None:
        await self.call(
            "Input.dispatchKeyEvent",
            {
                "type": "keyDown",
                "key": "Enter",
                "code": "Enter",
                "windowsVirtualKeyCode": 13,
                "nativeVirtualKeyCode": 13,
                "modifiers": 8,  # Shift
            },
        )
        await self.call(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "key": "Enter",
                "code": "Enter",
                "windowsVirtualKeyCode": 13,
                "nativeVirtualKeyCode": 13,
                "modifiers": 8,
            },
        )


class GeminiBrowser:
    """Serialized controller for Gemini Web inside the shared Chrome browser."""

    def __init__(self, host: str = CDP_HOST, port: int = CDP_PORT):
        self.host = host
        self.port = port
        self._lock = asyncio.Lock()

    async def health(self) -> dict[str, Any]:
        ver = await asyncio.to_thread(_http_get_json, f"http://{self.host}:{self.port}/json/version")
        pages = await asyncio.to_thread(_list_page_targets, self.host, self.port)
        gem = _find_gemini_tab(pages)
        return {
            "status": "ok",
            "browser": ver.get("Browser"),
            "gemini_tab_found": gem is not None,
            "gemini_url": gem.get("url") if gem else None,
            "busy": self._lock.locked(),
        }

    async def chat(
        self,
        prompt: str,
        *,
        model: str = "auto",
        effort: str | None = None,
        conv_id: str | None = None,
        search_google: bool = DEFAULT_SEARCH_GOOGLE,
        timeout: int = DEFAULT_TIMEOUT,
    ) -> dict[str, Any]:
        prompt = prompt.strip()
        if not prompt:
            raise BridgeError("Prompt cannot be empty.")

        async with self._lock:
            started = time.monotonic()
            tab = await _ensure_gemini_tab(self.host, self.port)
            ws_url = tab["webSocketDebuggerUrl"]
            log.info(
                "Starting Gemini request: model=%s effort=%s conv_id=%s search_google=%s prompt_len=%d",
                model,
                effort,
                conv_id,
                search_google,
                len(prompt),
            )
            async with websockets.connect(ws_url, open_timeout=8, max_size=32 * 1024 * 1024) as ws:
                cdp = _TabSession(ws)
                await cdp.call("Page.bringToFront")
                await self._ensure_page_ready(cdp, conv_id=conv_id)
                await self._select_model_and_effort(cdp, model=model, effort=effort)
                if search_google:
                    await self._ensure_search_google(cdp)
                prev_count = await self._response_count(cdp)
                await self._insert_prompt(cdp, prompt)
                await self._click_send(cdp)
                await self._wait_for_generation(cdp, prev_count=prev_count, timeout=timeout)
                result = await self._extract_result(cdp, fallback_conv_id=conv_id)
                result["model"] = model
                result["effort"] = effort
                result["elapsed"] = round(time.monotonic() - started, 2)
                log.info(
                    "Completed Gemini request: conv_id=%s elapsed=%.2fs text_len=%d",
                    result.get("conv_id"),
                    result["elapsed"],
                    len(result.get("markdown") or ""),
                )
                return result

    async def _ensure_page_ready(self, cdp: _TabSession, *, conv_id: str | None) -> None:
        state = await cdp.eval(
            """(() => ({
                href: location.href,
                pathname: location.pathname,
                hostname: location.hostname,
                responses: document.querySelectorAll('model-response').length
            }))()"""
        )
        pathname = (state or {}).get("pathname") or ""
        responses = (state or {}).get("responses") or 0

        if conv_id:
            target_url = f"{GEMINI_APP_URL}/{conv_id}"
            need_nav = not pathname.rstrip("/").endswith(f"/app/{conv_id}")
        else:
            target_url = GEMINI_APP_URL
            need_nav = (pathname.rstrip("/") != "/app") or (responses > 0)

        if need_nav:
            log.info("Navigating Gemini tab to %s", target_url)
            await cdp.call("Page.navigate", {"url": target_url})
            await asyncio.sleep(1.0)

        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            probe = await cdp.eval(
                """(() => {
                    const host = location.hostname || '';
                    if (host.includes('accounts.google.com')) {
                        return {state: 'login'};
                    }
                    const signIn = Array.from(document.querySelectorAll('a, button')).some(el => {
                        const r = el.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) return false;
                        const t = (el.innerText || '').trim().toLowerCase();
                        return t === 'sign in' || t === '登录';
                    });
                    const box = document.querySelector('[role="textbox"][contenteditable="true"]');
                    const modeBtn = Array.from(document.querySelectorAll('button')).find(b => {
                        const r = b.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) return false;
                        const aria = (b.getAttribute('aria-label') || '').toLowerCase();
                        const tid = b.getAttribute('data-test-id') || '';
                        return aria.includes('mode picker') || aria.includes('模式') || tid === 'bard-mode-menu-button';
                    });
                    const ready = !!(box && box.getBoundingClientRect().width > 0 && modeBtn);
                    return {
                        state: ready ? 'ready' : (signIn ? 'login' : 'loading'),
                        href: location.href,
                        pathname: location.pathname,
                        responses: document.querySelectorAll('model-response').length
                    };
                })()"""
            )
            st = (probe or {}).get("state")
            if st == "login":
                raise LoginRequiredError(
                    f"Google account is signed out or requires login. Open {NOVNC_URL} to sign in."
                )
            if st == "ready":
                if conv_id:
                    # Wait briefly for existing messages to populate when opening a thread
                    if (probe or {}).get("responses", 0) > 0:
                        await asyncio.sleep(0.4)
                        return
                    if time.monotonic() > deadline - 18.0:
                        return
                else:
                    await asyncio.sleep(0.3)
                    return
            await asyncio.sleep(0.5)

        raise LoginRequiredError(
            f"Gemini input box did not become ready (login or network issue). Check {NOVNC_URL}."
        )

    async def _mode_menu_items(self, cdp: _TabSession) -> list[dict[str, Any]]:
        return await cdp.eval(
            """(() => {
                const items = Array.from(document.querySelectorAll('[role="menuitemradio"], [role="menuitem"]'));
                return items.map((el, idx) => {
                    const r = el.getBoundingClientRect();
                    return {
                        idx,
                        role: el.getAttribute('role') || '',
                        checked: el.getAttribute('aria-checked'),
                        text: (el.innerText || '').trim().replace(/\\s+/g, ' '),
                        visible: r.width > 0 && r.height > 0,
                        x: r.x + r.width / 2,
                        y: r.y + r.height / 2,
                    };
                });
            })()"""
        ) or []

    async def _is_mode_menu_open(self, cdp: _TabSession) -> bool:
        items = await self._mode_menu_items(cdp)
        visible_radios = [
            it for it in items
            if it["visible"] and it["role"] == "menuitemradio"
            and any(k in it["text"].lower() for k in ("auto", "hydrogen", "neon"))
        ]
        return len(visible_radios) >= 2

    async def _get_mode_button(self, cdp: _TabSession) -> dict[str, Any] | None:
        return await cdp.eval(
            """(() => {
                const btns = Array.from(document.querySelectorAll('button')).filter(b => {
                    const r = b.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const aria = (b.getAttribute('aria-label') || '').toLowerCase();
                    const tid = b.getAttribute('data-test-id') || '';
                    return aria.includes('mode picker') || aria.includes('模式') || tid === 'bard-mode-menu-button';
                });
                const b = btns[0];
                if (!b) return null;
                const r = b.getBoundingClientRect();
                return {
                    aria: b.getAttribute('aria-label') || '',
                    text: (b.innerText || '').trim(),
                    x: r.x + r.width / 2,
                    y: r.y + r.height / 2,
                };
            })()"""
        )

    async def _ensure_mode_menu_open(self, cdp: _TabSession) -> None:
        for _ in range(4):
            if await self._is_mode_menu_open(cdp):
                return
            btn = await self._get_mode_button(cdp)
            if not btn:
                raise BridgeError("Could not find Gemini mode picker button.")
            await cdp.click_xy(btn["x"], btn["y"], delay=0.55)
        if not await self._is_mode_menu_open(cdp):
            raise BridgeError("Could not open Gemini mode picker menu.")

    async def _ensure_mode_menu_closed(self, cdp: _TabSession) -> None:
        if await self._is_mode_menu_open(cdp):
            await cdp.press_escape()
            await asyncio.sleep(0.25)

    async def _select_model_and_effort(
        self,
        cdp: _TabSession,
        *,
        model: str,
        effort: str | None,
    ) -> None:
        model_key = model.lower()
        target_word = {"auto": "auto", "hydrogen": "hydrogen", "neon": "neon"}[model_key]

        await self._ensure_mode_menu_open(cdp)
        items = await self._mode_menu_items(cdp)

        def _matches_model(it: dict[str, Any]) -> bool:
            if not it["visible"] or it["role"] != "menuitemradio":
                return False
            t = it["text"].lower()
            if model_key == "auto":
                return t.startswith("auto") or "adapts to your needs" in t
            if model_key == "hydrogen":
                return "hydrogen" in t
            if model_key == "neon":
                return "neon" in t
            return False

        target = next((it for it in items if _matches_model(it)), None)
        if not target:
            await self._ensure_mode_menu_closed(cdp)
            raise BridgeError(f"Model option '{model}' was not found in mode picker.")

        if target["checked"] != "true":
            await cdp.click_xy(target["x"], target["y"], delay=0.5)

        if model_key in ("hydrogen", "neon") and effort in ("low", "medium", "high"):
            # Selecting a model closes the menu; reopen to check/set Thinking level.
            await self._ensure_mode_menu_open(cdp)
            items = await self._mode_menu_items(cdp)
            effort_prefix = effort.lower()

            def _is_effort_item(it: dict[str, Any]) -> bool:
                if it["role"] != "menuitemradio":
                    return False
                t = it["text"].lower()
                return t.startswith("low ") or t.startswith("medium ") or t.startswith("high ") or t in ("low", "medium", "high")

            effort_items = [it for it in items if _is_effort_item(it)]
            already = any(
                it["text"].lower().startswith(effort_prefix) and it["checked"] == "true"
                for it in effort_items
            )
            if not already:
                tl_item = next(
                    (
                        it for it in items
                        if it["visible"] and it["role"] == "menuitem"
                        and ("thinking level" in it["text"].lower() or "思考" in it["text"])
                    ),
                    None,
                )
                if tl_item:
                    await cdp.move_xy(tl_item["x"], tl_item["y"], delay=0.35)
                    # Check if hover opened submenu; if not, click it.
                    sub_items = [it for it in await self._mode_menu_items(cdp) if _is_effort_item(it) and it["visible"]]
                    if not sub_items:
                        await cdp.click_xy(tl_item["x"], tl_item["y"], delay=0.45)
                        sub_items = [it for it in await self._mode_menu_items(cdp) if _is_effort_item(it) and it["visible"]]
                else:
                    sub_items = [it for it in effort_items if it["visible"]]

                chosen = next((it for it in sub_items if it["text"].lower().startswith(effort_prefix)), None)
                if not chosen:
                    await self._ensure_mode_menu_closed(cdp)
                    raise BridgeError(f"Thinking level '{effort}' was not found for model '{model}'.")
                await cdp.click_xy(chosen["x"], chosen["y"], delay=0.45)

        await self._ensure_mode_menu_closed(cdp)
        btn = await self._get_mode_button(cdp)
        btn_desc = f"{(btn or {}).get('text', '')} {(btn or {}).get('aria', '')}".lower()
        if target_word not in btn_desc:
            raise BridgeError(f"Mode picker did not switch to '{model}' (current button: {btn_desc!r}).")

    async def _is_search_google_active(self, cdp: _TabSession) -> bool:
        val = await cdp.eval(
            """(() => {
                const inputArea =
                    document.querySelector('input-container, .input-area-container, rich-textarea')
                        ?.closest('input-container, .input-area-container, form') || document.body;
                return Array.from(inputArea.querySelectorAll('button')).some(el => {
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const aria = (el.getAttribute('aria-label') || '').toLowerCase();
                    const text = (el.innerText || '').trim().toLowerCase();
                    return (
                        aria.includes('deselect search google') ||
                        (aria.includes('取消') && aria.includes('google')) ||
                        text === 'search google' ||
                        text === 'google 搜索' ||
                        text === '搜索 google'
                    );
                });
            })()"""
        )
        return bool(val)

    async def _get_tools_button(self, cdp: _TabSession) -> dict[str, Any] | None:
        return await cdp.eval(
            """(() => {
                const inputArea =
                    document.querySelector('input-container, .input-area-container, rich-textarea')
                        ?.closest('input-container, .input-area-container, form') || document.body;
                const b = Array.from(inputArea.querySelectorAll('button')).find(el => {
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const aria = (el.getAttribute('aria-label') || '').toLowerCase();
                    if (aria.includes('mode') || aria.includes('模式')) return false;
                    return (
                        aria.includes('upload & tools') ||
                        aria.includes('upload') ||
                        aria.includes('上传') ||
                        aria.includes('工具')
                    );
                });
                if (!b) return null;
                const r = b.getBoundingClientRect();
                return {
                    aria: b.getAttribute('aria-label') || '',
                    expanded: b.getAttribute('aria-expanded'),
                    x: r.x + r.width / 2,
                    y: r.y + r.height / 2,
                };
            })()"""
        )

    async def _find_search_google_menu_item(self, cdp: _TabSession) -> dict[str, Any] | None:
        return await cdp.eval(
            """(() => {
                const root = document.querySelector('.cdk-overlay-container') || document.body;
                const items = Array.from(
                    root.querySelectorAll('[role="menuitemcheckbox"], [role="menuitem"], gem-menu-item')
                );
                for (const el of items) {
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) continue;
                    const text = (el.innerText || '').trim().replace(/\\s+/g, ' ').toLowerCase();
                    const aria = (el.getAttribute('aria-label') || '').toLowerCase();
                    if (
                        text === 'search google' ||
                        text.startsWith('search google') ||
                        text.includes('google 搜索') ||
                        text.includes('搜索 google') ||
                        aria.includes('search google')
                    ) {
                        return {
                            text,
                            checked: el.getAttribute('aria-checked'),
                            x: r.x + r.width / 2,
                            y: r.y + r.height / 2,
                        };
                    }
                }
                return null;
            })()"""
        )

    async def _ensure_search_google(self, cdp: _TabSession) -> None:
        """Ensure the 'Search Google' tool is turned on for internet access."""
        if await self._is_search_google_active(cdp):
            return

        for attempt in range(3):
            btn = await self._get_tools_button(cdp)
            if not btn:
                log.warning("Could not locate 'Upload & tools' (+) button to enable Search Google")
                return

            await cdp.click_xy(btn["x"], btn["y"], delay=0.45)
            item = await self._find_search_google_menu_item(cdp)
            if not item:
                await cdp.press_escape()
                await asyncio.sleep(0.25)
                continue

            if item.get("checked") != "true":
                await cdp.click_xy(item["x"], item["y"], delay=0.4)
            else:
                await cdp.press_escape()
                await asyncio.sleep(0.2)

            # Close menu if clicking the item kept the overlay open.
            if await self._find_search_google_menu_item(cdp):
                await cdp.press_escape()
                await asyncio.sleep(0.2)

            if await self._is_search_google_active(cdp):
                log.info("Enabled 'Search Google' tool (attempt %d)", attempt + 1)
                return

        log.warning("Could not confirm 'Search Google' tool activation; continuing without failing chat")

    async def _response_count(self, cdp: _TabSession) -> int:
        val = await cdp.eval("document.querySelectorAll('model-response').length")
        return int(val or 0)

    async def _insert_prompt(self, cdp: _TabSession, prompt: str) -> None:
        box = await cdp.eval(
            """(() => {
                const el = document.querySelector('[role="textbox"][contenteditable="true"]');
                if (!el) return null;
                const r = el.getBoundingClientRect();
                return {x: r.x + Math.min(r.width / 2, 120), y: r.y + r.height / 2};
            })()"""
        )
        if not box:
            raise BridgeError("Could not locate Gemini prompt input box.")

        await cdp.click_xy(box["x"], box["y"], delay=0.2)
        # Clear any existing text without touching innerHTML (Gemini enforces TrustedHTML).
        await cdp.eval(
            """(() => {
                const el = document.querySelector('[role="textbox"][contenteditable="true"]');
                if (!el) return;
                el.focus();
                const sel = window.getSelection();
                const range = document.createRange();
                range.selectNodeContents(el);
                sel.removeAllRanges();
                sel.addRange(range);
            })()"""
        )
        await cdp.call(
            "Input.dispatchKeyEvent",
            {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8, "nativeVirtualKeyCode": 8},
        )
        await cdp.call(
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8, "nativeVirtualKeyCode": 8},
        )
        await asyncio.sleep(0.1)

        # Insert multiline prompt using native CDP Input.insertText + Shift+Enter
        # (single path, no synthetic paste race).
        normalized = prompt.replace("\r\n", "\n").replace("\r", "\n")
        lines = normalized.split("\n")
        for idx, line in enumerate(lines):
            if line:
                await cdp.call("Input.insertText", {"text": line})
            if idx < len(lines) - 1:
                await cdp.press_shift_enter()
        await asyncio.sleep(0.15)

        actual = await cdp.eval(
            "((document.querySelector('[role=\"textbox\"][contenteditable=\"true\"]')?.innerText) || '').trim()"
        )
        if not actual:
            raise BridgeError("Failed to insert prompt text into Gemini input box.")
        log.info("Inserted prompt into textbox (%d chars)", len(actual))

    async def _click_send(self, cdp: _TabSession) -> None:
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            btn = await cdp.eval(
                """(() => {
                    const el = Array.from(document.querySelectorAll('button')).find(b => {
                        const r = b.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0 || b.disabled) return false;
                        const aria = (b.getAttribute('aria-label') || '').toLowerCase();
                        return aria.includes('send') || aria.includes('发送');
                    });
                    if (!el) return null;
                    const r = el.getBoundingClientRect();
                    return {x: r.x + r.width / 2, y: r.y + r.height / 2};
                })()"""
            )
            if btn:
                await cdp.click_xy(btn["x"], btn["y"], delay=0.3)
                return
            await asyncio.sleep(0.2)
        raise BridgeError("Gemini Send button did not appear or remained disabled.")

    async def _wait_for_generation(self, cdp: _TabSession, *, prev_count: int, timeout: int) -> None:
        start_time = time.monotonic()
        start_deadline = start_time + 30.0
        started = False

        while time.monotonic() < start_deadline:
            st = await cdp.eval(
                f"""(() => {{
                    const stop = Array.from(document.querySelectorAll('button')).some(b => {{
                        const r = b.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) return false;
                        const aria = (b.getAttribute('aria-label') || '').toLowerCase();
                        return aria.includes('stop') || aria.includes('停止');
                    }});
                    const count = document.querySelectorAll('model-response').length;
                    return {{stop, count, href: location.href}};
                }})()"""
            )
            if st and (st["stop"] or st["count"] > prev_count or CONV_ID_RE.search(st["href"] or "")):
                started = True
                break
            await asyncio.sleep(0.35)

        if not started:
            raise BridgeError("Gemini did not start generating after clicking Send.")

        hard_deadline = start_time + max(timeout, 30)
        last_text = ""
        last_change = time.monotonic()

        while time.monotonic() < hard_deadline:
            st = await cdp.eval(
                """(() => {
                    const stop = Array.from(document.querySelectorAll('button')).some(b => {
                        const r = b.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) return false;
                        const aria = (b.getAttribute('aria-label') || '').toLowerCase();
                        return aria.includes('stop') || aria.includes('停止');
                    });
                    const mrs = Array.from(document.querySelectorAll('model-response'));
                    const count = mrs.length;
                    const last = mrs[count - 1];
                    if (!last) return {stop, count, busy: true, hasCopy: false, text: ''};
                    const content = last.querySelector('message-content .markdown') || last.querySelector('message-content');
                    const busy = content ? content.getAttribute('aria-busy') === 'true' : true;
                    const hasCopy = Array.from(last.querySelectorAll('button')).some(b => {
                        const aria = (b.getAttribute('aria-label') || '').toLowerCase();
                        return aria.includes('copy') || aria.includes('复制');
                    });
                    const text = content ? (content.innerText || '').trim() : '';
                    return {stop, count, busy, hasCopy, text};
                })()"""
            )
            if not st:
                await asyncio.sleep(0.5)
                continue

            cur_text = st.get("text") or ""
            if cur_text != last_text:
                last_text = cur_text
                last_change = time.monotonic()

            has_new_response = st["count"] > prev_count
            if has_new_response and not st["stop"] and not st["busy"]:
                if st["hasCopy"] or (cur_text and time.monotonic() - last_change >= 2.5):
                    await asyncio.sleep(0.5)
                    return

            await asyncio.sleep(0.5)

        raise GenerationTimeoutError(f"Gemini response did not complete within {timeout}s.")

    async def _extract_result(self, cdp: _TabSession, *, fallback_conv_id: str | None) -> dict[str, Any]:
        # Wait briefly if the URL conversation ID is still settling after generation stops
        url = ""
        conv_id = fallback_conv_id
        for _ in range(8):
            url = (await cdp.eval("location.href")) or ""
            m = CONV_ID_RE.search(url)
            if m:
                conv_id = m.group(1)
                break
            await asyncio.sleep(0.4)

        extracted = await cdp.eval(
            """(() => {
                const mrs = Array.from(document.querySelectorAll('model-response'));
                const last = mrs[mrs.length - 1];
                if (!last) return null;
                const md = last.querySelector('message-content .markdown') || last.querySelector('message-content');
                if (!md) return null;
                const clone = md.cloneNode(true);
                clone.querySelectorAll('elicitations, follow-up-suggestions, suggested-prompts, model-thoughts').forEach(el => el.remove());
                return {
                    html: clone.outerHTML || '',
                    text: (clone.innerText || '').trim()
                };
            })()"""
        )
        if not extracted:
            raise BridgeError("No Gemini response content found in DOM after completion.")

        raw_html = extracted.get("html") or ""
        plain_text = extracted.get("text") or ""
        md_text = html_to_markdown(raw_html) or plain_text
        return {
            "conv_id": conv_id,
            "url": url,
            "text": plain_text,
            "markdown": md_text,
        }
