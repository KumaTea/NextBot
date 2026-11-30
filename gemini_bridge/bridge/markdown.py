"""Convert Gemini response DOM HTML to clean Markdown."""

from __future__ import annotations

import re
from bs4 import BeautifulSoup, NavigableString, Tag


_BLANK_LINES_RE = re.compile(r"\n{3,}")
_SKIP_TAGS = {
    "button",
    "mat-icon",
    "script",
    "style",
    "svg",
    "model-thoughts",
    "elicitations",
    "follow-up-suggestions",
    "suggested-prompts",
}
_SKIP_CLASS_TOKENS = {"elicitations", "follow-up-button", "follow-up-suggestions", "suggested-prompts"}
_UI_NOISE_TEXT = {"copy code", "copy", "复制代码", "复制"}


def _is_skipped(tag: Tag) -> bool:
    name = (tag.name or "").lower()
    if name in _SKIP_TAGS or "elicitation" in name or name.startswith("follow-up"):
        return True
    if tag.get("aria-hidden") == "true":
        return True
    classes = {c.lower() for c in (tag.get("class") or [])}
    if classes & _SKIP_CLASS_TOKENS:
        return True
    return False


def _extract_code_block(node: Tag) -> tuple[str, str]:
    """Return (language, code_text) from a <code-block> or <pre> element."""
    lang = ""
    code_el = node.find("code")

    if node.name == "code-block":
        # Gemini places the language label in a header decoration span.
        for header_sel in (".code-block-decoration", "[class*='header']", "span"):
            for candidate in node.select(header_sel):
                if candidate.find("code") or candidate.find("pre"):
                    continue
                if candidate.find_parent("button"):
                    continue
                text = candidate.get_text(" ", strip=True)
                if text and text.lower() not in _UI_NOISE_TEXT and len(text) <= 32:
                    # Take first token if multiple words appear
                    lang = text.split()[0].lower()
                    break
            if lang:
                break

    if not lang and code_el is not None:
        for cls in code_el.get("class") or []:
            if cls.startswith("language-"):
                lang = cls.removeprefix("language-").lower()
                break

    lang = re.sub(r"[^a-z0-9_+\-#.]", "", lang)
    target = code_el or node.find("pre") or node
    code_text = target.get_text("", strip=False).strip("\n")
    return lang, code_text


def _render_inline_code(text: str) -> str:
    if "`" not in text:
        return f"`{text}`"
    longest = max((len(m.group(0)) for m in re.finditer(r"`+", text)), default=1)
    fence = "`" * (longest + 1)
    return f"{fence} {text} {fence}"


def _render_table(table: Tag) -> str:
    rows: list[list[str]] = []
    for tr in table.find_all("tr"):
        cells = [
            re.sub(r"\s+", " ", _render_children(cell)).strip().replace("|", "\\|")
            for cell in tr.find_all(["th", "td"], recursive=False)
        ]
        if cells:
            rows.append(cells)
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    norm = [r + [""] * (width - len(r)) for r in rows]
    lines = [
        "| " + " | ".join(norm[0]) + " |",
        "| " + " | ".join("---" for _ in range(width)) + " |",
    ]
    for r in norm[1:]:
        lines.append("| " + " | ".join(r) + " |")
    return "\n\n" + "\n".join(lines) + "\n\n"


def _render_list(tag: Tag, depth: int = 0) -> str:
    ordered = tag.name == "ol"
    start = 1
    if ordered and tag.get("start"):
        try:
            start = int(tag["start"])
        except (ValueError, TypeError):
            start = 1

    lines: list[str] = []
    indent = "  " * depth
    idx = start
    for li in tag.find_all("li", recursive=False):
        prefix = f"{idx}. " if ordered else "- "
        idx += 1

        inline_parts: list[str] = []
        nested_parts: list[str] = []
        for child in li.children:
            if isinstance(child, Tag) and child.name in ("ul", "ol"):
                nested_parts.append(_render_list(child, depth + 1))
            else:
                inline_parts.append(_render_node(child))

        item_text = "".join(inline_parts).strip()
        item_text = re.sub(r"\n{2,}", "\n", item_text)
        # Indent continuation lines inside the list item
        item_lines = item_text.splitlines() or [""]
        first = f"{indent}{prefix}{item_lines[0]}"
        rest = "\n".join(f"{indent}  {ln}" if ln else "" for ln in item_lines[1:])
        block = first if not rest else f"{first}\n{rest}"
        if nested_parts:
            block = block + "\n" + "\n".join(nested_parts)
        lines.append(block)

    rendered = "\n".join(lines)
    if depth == 0:
        return f"\n\n{rendered}\n\n"
    return rendered


def _render_children(tag: Tag) -> str:
    return "".join(_render_node(c) for c in tag.children)


def _render_node(node) -> str:
    if isinstance(node, NavigableString):
        return str(node)
    if not isinstance(node, Tag) or _is_skipped(node):
        return ""

    name = node.name.lower()
    if name in ("code-block", "pre"):
        lang, code = _extract_code_block(node)
        fence = "````" if "```" in code else "```"
        return f"\n\n{fence}{lang}\n{code}\n{fence}\n\n"

    if name == "code":
        return _render_inline_code(node.get_text("", strip=False))

    if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
        level = int(name[1])
        text = re.sub(r"\s+", " ", _render_children(node)).strip()
        return f"\n\n{'#' * level} {text}\n\n" if text else ""

    if name in ("b", "strong"):
        inner = _render_children(node).strip()
        return f"**{inner}**" if inner else ""

    if name in ("i", "em"):
        inner = _render_children(node).strip()
        return f"*{inner}*" if inner else ""

    if name in ("s", "del", "strike"):
        inner = _render_children(node).strip()
        return f"~~{inner}~~" if inner else ""

    if name == "a":
        inner = _render_children(node).strip()
        href = (node.get("href") or "").strip()
        if href.startswith(("http://", "https://")) and inner:
            return f"[{inner}]({href})"
        return inner

    if name in ("ul", "ol"):
        return _render_list(node, depth=0)

    if name == "blockquote":
        inner = _BLANK_LINES_RE.sub("\n\n", _render_children(node)).strip()
        if not inner:
            return ""
        quoted = "\n".join(f"> {ln}" if ln else ">" for ln in inner.splitlines())
        return f"\n\n{quoted}\n\n"

    if name == "table":
        return _render_table(node)

    if name == "br":
        return "\n"

    if name == "hr":
        return "\n\n---\n\n"

    if name in ("p", "div", "section", "article"):
        inner = _render_children(node).strip()
        return f"\n\n{inner}\n\n" if inner else ""

    return _render_children(node)


def html_to_markdown(html_str: str) -> str:
    """Convert a Gemini response HTML fragment into clean Markdown."""
    if not html_str or not html_str.strip():
        return ""
    soup = BeautifulSoup(html_str, "html.parser")
    raw = _render_node(soup) if soup.name else "".join(_render_node(c) for c in soup.contents)
    # Trim trailing spaces per line and collapse multiple blank lines
    lines = [ln.rstrip() for ln in raw.splitlines()]
    joined = "\n".join(lines)
    return _BLANK_LINES_RE.sub("\n\n", joined).strip()
