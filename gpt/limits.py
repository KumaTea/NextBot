"""Per-model free-tier rate limiter and failover configuration for Gemini.

Google AI Studio enforces free-tier RPM and RPD independently per model, with
daily quotas resetting at midnight Pacific Time. Tracking each model in the
cascade separately lets the bot fail over from `gemini-4-hydrogen` to
`gemini-flash-lite-latest` automatically when the primary model's local budget
is spent or upstream returns 429/503/timeout.
"""

from __future__ import annotations

import os
import json
import asyncio
import logging
from time import monotonic
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from common.data import gpt_data_dir, gpt_usage_file
from common.info import (
    gpt_model,
    gpt_reasoning_effort,
    fallback_model,
    fallback_reasoning_effort,
)


try:
    PT_TZ = ZoneInfo('America/Los_Angeles')
except ZoneInfoNotFoundError:
    # Fallback for minimal containers without tzdata installed.
    PT_TZ = timezone(timedelta(hours=-8))


@dataclass(frozen=True)
class ModelSpec:
    name: str
    reasoning_effort: Optional[str] = None
    rpm: int = 10
    rpd: int = 100
    first_token_timeout: float = 30.0


class RateLimitExceeded(Exception):
    """Raised when a user cooldown or all configured model quotas are hit."""

    def __init__(self, reason: str, retry_after: float, user_message: str):
        super().__init__(user_message)
        self.reason = reason
        self.retry_after = retry_after
        self.user_message = user_message


def _read_int(section, key: str, default: int) -> int:
    try:
        raw = section.get(key)
        return int(raw) if raw not in (None, '') else default
    except (TypeError, ValueError):
        logging.warning(f'[gpt_limits]\tInvalid integer for [openai] {key}, using {default}')
        return default


def _read_float(section, key: str, default: float) -> float:
    try:
        raw = section.get(key)
        return float(raw) if raw not in (None, '') else default
    except (TypeError, ValueError):
        logging.warning(f'[gpt_limits]\tInvalid float for [openai] {key}, using {default}')
        return default


def _read_str(section, key: str, default: str) -> str:
    raw = section.get(key)
    if raw is None:
        return default
    return raw.strip()


def load_model_chain(config) -> tuple[list[ModelSpec], float]:
    """Build the ordered model cascade and user cooldown from config.ini."""
    section = config['openai'] if config.has_section('openai') else {}

    primary_name = _read_str(section, 'model', gpt_model) or gpt_model
    primary_effort = _read_str(section, 'reasoning_effort', gpt_reasoning_effort) or None
    primary = ModelSpec(
        name=primary_name,
        reasoning_effort=primary_effort,
        rpm=_read_int(section, 'rpm', 5),
        rpd=_read_int(section, 'rpd', 20),
        first_token_timeout=_read_float(section, 'first_token_timeout', 20.0),
    )

    models = [primary]
    fb_name = _read_str(section, 'fallback_model', fallback_model)
    if fb_name and fb_name != primary.name:
        fb_effort = _read_str(
            section, 'fallback_reasoning_effort', fallback_reasoning_effort
        ) or None
        models.append(ModelSpec(
            name=fb_name,
            reasoning_effort=fb_effort,
            rpm=_read_int(section, 'fallback_rpm', 15),
            rpd=_read_int(section, 'fallback_rpd', 500),
            first_token_timeout=_read_float(section, 'fallback_first_token_timeout', 60.0),
        ))

    user_cooldown = _read_float(section, 'user_cooldown', 5.0)
    return models, user_cooldown


def _seconds_until_pt_midnight(now_utc: datetime) -> float:
    now_pt = now_utc.astimezone(PT_TZ)
    next_midnight = (now_pt + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return max(1.0, (next_midnight - now_pt).total_seconds())


def _is_daily_quota_error(message: str) -> bool:
    low = (message or '').lower()
    return any(tok in low for tok in (
        'perday', 'per_day', 'per day', 'daily', 'requestsperday',
    ))


class RateLimiter:
    """Async-safe per-user cooldown + per-model RPM/RPD/backoff tracker."""

    def __init__(
        self,
        models: list[ModelSpec],
        *,
        user_cooldown: float = 5.0,
        usage_file: Optional[str] = gpt_usage_file,
        now_monotonic: Callable[[], float] = monotonic,
        now_utc: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        if not models:
            raise ValueError('RateLimiter requires at least one ModelSpec')
        self.models = list(models)
        self._by_name = {m.name: m for m in self.models}
        self.user_cooldown = max(0.0, user_cooldown)
        self.usage_file = usage_file
        self._monotonic = now_monotonic
        self._now_utc = now_utc

        self._lock = asyncio.Lock()
        self._rpm_windows: dict[str, deque[float]] = {m.name: deque() for m in self.models}
        self._backoff_until: dict[str, float] = {}
        self._user_last: dict[int, float] = {}
        self._day: str = self._pt_today()
        self._daily_counts: dict[str, int] = {}

        self._load()

    def _pt_today(self) -> str:
        return self._now_utc().astimezone(PT_TZ).date().isoformat()

    def _rollover_if_needed(self):
        today = self._pt_today()
        if today != self._day:
            self._day = today
            self._daily_counts = {}
            self._save()

    def _prune_rpm(self, model_name: str, now: float):
        window = self._rpm_windows[model_name]
        cutoff = now - 60.0
        while window and window[0] <= cutoff:
            window.popleft()

    def _prune_users(self, now: float):
        if len(self._user_last) <= 500:
            return
        cutoff = now - max(60.0, self.user_cooldown * 2)
        stale = [uid for uid, ts in self._user_last.items() if ts < cutoff]
        for uid in stale:
            self._user_last.pop(uid, None)

    def _load(self):
        if not self.usage_file or not os.path.isfile(self.usage_file):
            return
        try:
            with open(self.usage_file, encoding='utf-8') as f:
                payload = json.load(f)
            if payload.get('date') == self._day:
                counts = payload.get('counts') or {}
                self._daily_counts = {
                    str(k): int(v) for k, v in counts.items() if int(v) >= 0
                }
                logging.info(
                    f'[gpt_limits]\tLoaded usage for {self._day}: {self._daily_counts}'
                )
        except (OSError, ValueError, TypeError) as e:
            logging.warning(f'[gpt_limits]\tIgnoring unreadable usage file: {e}')

    def _save(self):
        if not self.usage_file:
            return
        os.makedirs(os.path.dirname(self.usage_file) or gpt_data_dir, exist_ok=True)
        payload = {
            'date': self._day,
            'counts': self._daily_counts,
        }
        tmp = f'{self.usage_file}.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.usage_file)
        except OSError as e:
            logging.error(f'[gpt_limits]\tCould not save usage file: {e}')

    async def acquire(
        self,
        user_id: Optional[int],
        *,
        is_admin: bool = False,
        exclude: Optional[set[str]] = None,
    ) -> ModelSpec:
        """Reserve a slot on the first eligible model in the cascade."""
        excluded = exclude or set()
        async with self._lock:
            now = self._monotonic()
            self._rollover_if_needed()

            # Per-user cooldown applies only on the initial attempt, not on
            # transparent primary -> fallback failover within the same turn.
            if (
                not excluded
                and not is_admin
                and user_id
                and self.user_cooldown > 0
            ):
                last = self._user_last.get(user_id)
                if last is not None:
                    wait = self.user_cooldown - (now - last)
                    if wait > 0:
                        secs = max(1, int(wait + 0.999))
                        raise RateLimitExceeded(
                            'cooldown',
                            wait,
                            f'慢点说，{secs} 秒后再试捏',
                        )

            earliest_wait: Optional[float] = None
            all_rpd_spent = True

            for spec in self.models:
                if spec.name in excluded:
                    continue

                # Daily RPD check
                used_today = self._daily_counts.get(spec.name, 0)
                if spec.rpd > 0 and used_today >= spec.rpd:
                    continue
                all_rpd_spent = False

                # Upstream backoff check
                backoff_until = self._backoff_until.get(spec.name, 0.0)
                if backoff_until > now:
                    wait = backoff_until - now
                    earliest_wait = wait if earliest_wait is None else min(earliest_wait, wait)
                    continue

                # Rolling 60s RPM check
                self._prune_rpm(spec.name, now)
                window = self._rpm_windows[spec.name]
                if spec.rpm > 0 and len(window) >= spec.rpm:
                    wait = max(1.0, 60.0 - (now - window[0]))
                    earliest_wait = wait if earliest_wait is None else min(earliest_wait, wait)
                    continue

                # Eligible! Reserve slot.
                window.append(now)
                self._daily_counts[spec.name] = used_today + 1
                self._save()
                if user_id and not excluded:
                    self._user_last[user_id] = now
                    self._prune_users(now)
                return spec

            if all_rpd_spent and not excluded:
                wait = _seconds_until_pt_midnight(self._now_utc())
                raise RateLimitExceeded(
                    'rpd',
                    wait,
                    '今天的免费额度用完啦，明天（太平洋时间零点）刷新后再聊吧',
                )

            wait = earliest_wait if earliest_wait is not None else 30.0
            secs = max(1, int(wait + 0.999))
            raise RateLimitExceeded(
                'rpm',
                wait,
                f'聊得太快啦，请等 {secs} 秒再试',
            )

    async def report_upstream_error(
        self,
        model_name: str,
        *,
        status_code: Optional[int] = None,
        message: str = '',
        retry_after: Optional[float] = None,
        is_timeout: bool = False,
        is_connection_error: bool = False,
    ):
        """Apply backoff or mark daily exhaustion after an upstream failure."""
        spec = self._by_name.get(model_name)
        if spec is None:
            return
        async with self._lock:
            now = self._monotonic()
            self._rollover_if_needed()

            if status_code == 429:
                if _is_daily_quota_error(message) and spec.rpd > 0:
                    self._daily_counts[model_name] = max(
                        self._daily_counts.get(model_name, 0), spec.rpd
                    )
                    self._save()
                    logging.warning(
                        f'[gpt_limits]\t{model_name} hit daily quota; marked exhausted for {self._day}'
                    )
                else:
                    delay = retry_after if (retry_after and retry_after > 0) else 60.0
                    self._backoff_until[model_name] = max(
                        self._backoff_until.get(model_name, 0.0), now + delay
                    )
                    logging.warning(
                        f'[gpt_limits]\t{model_name} rate-limited (429); backing off {delay:.0f}s'
                    )
            elif is_connection_error:
                # Local/network blip did not consume upstream daily quota.
                cur = self._daily_counts.get(model_name, 0)
                if cur > 0:
                    self._daily_counts[model_name] = cur - 1
                    self._save()
                delay = 5.0
                self._backoff_until[model_name] = max(
                    self._backoff_until.get(model_name, 0.0), now + delay
                )
                logging.warning(
                    f'[gpt_limits]\t{model_name} connection error; backing off {delay:.0f}s'
                )
            elif is_timeout or (status_code is not None and status_code >= 500):
                # Upstream 5xx (e.g. 503 high demand) did not spend free-tier RPD.
                if status_code is not None and status_code >= 500:
                    cur = self._daily_counts.get(model_name, 0)
                    if cur > 0:
                        self._daily_counts[model_name] = cur - 1
                        self._save()
                delay = 30.0
                self._backoff_until[model_name] = max(
                    self._backoff_until.get(model_name, 0.0), now + delay
                )
                logging.warning(
                    f'[gpt_limits]\t{model_name} unavailable ({status_code or "timeout"}); backing off {delay:.0f}s'
                )

    def status(self) -> dict[str, dict]:
        now = self._monotonic()
        self._rollover_if_needed()
        out = {}
        for spec in self.models:
            self._prune_rpm(spec.name, now)
            out[spec.name] = {
                'rpm_used': len(self._rpm_windows[spec.name]),
                'rpm_limit': spec.rpm,
                'rpd_used': self._daily_counts.get(spec.name, 0),
                'rpd_limit': spec.rpd,
                'backoff_remaining': round(max(0.0, self._backoff_until.get(spec.name, 0.0) - now), 1),
            }
        return out
