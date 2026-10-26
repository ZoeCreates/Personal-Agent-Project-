"""Guest (public demo) mode: open access with read-only tools and usage caps."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone

TRUTHY = {"1", "true", "yes", "on"}

# 访客只能用无副作用、不碰文件和账号的工具
GUEST_TOOLS = frozenset(
    {
        "calculator",
        "search",
        "get_weather",
        "get_stock_price",
        "get_current_time",
        "load_skill",
    }
)

GUEST_PROMPT_NOTE = """

You are running as a public demo for visitors. You only have read-only tools (calculator, web search, stock prices, current time). You cannot read or write files, set reminders, or access any accounts. If asked to do those things, say they are disabled in the public demo. Keep answers short."""


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def guest_mode_enabled() -> bool:
    return os.getenv("GUEST_MODE", "").strip().lower() in TRUTHY


def guest_tool_allowed(tool_name: str) -> bool:
    return tool_name in GUEST_TOOLS


@dataclass(frozen=True)
class GuestDecision:
    allowed: bool
    reason: str = ""
    remaining: int = 0


class GuestLimiter:
    """In-memory daily caps per visitor, per IP and globally, plus a per-IP burst limit."""

    def __init__(self, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._day = ""
        self._visitor: dict[str, int] = {}
        self._ip: dict[str, int] = {}
        self._total = 0
        self._recent: dict[str, list[float]] = {}

    @staticmethod
    def max_per_visitor() -> int:
        return _env_int("GUEST_MAX_PER_VISITOR", 10)

    @staticmethod
    def max_per_ip() -> int:
        return _env_int("GUEST_MAX_PER_IP", 20)

    @staticmethod
    def max_per_day() -> int:
        return _env_int("GUEST_MAX_PER_DAY", 200)

    @staticmethod
    def max_per_minute() -> int:
        return _env_int("GUEST_MAX_PER_MINUTE", 5)

    @staticmethod
    def max_chars() -> int:
        return _env_int("GUEST_MAX_CHARS", 500)

    def _roll_day(self) -> None:
        today = datetime.fromtimestamp(self._clock(), timezone.utc).strftime("%Y-%m-%d")
        if today != self._day:
            self._day = today
            self._visitor.clear()
            self._ip.clear()
            self._total = 0
            self._recent.clear()

    def remaining(self, visitor_id: str) -> int:
        with self._lock:
            self._roll_day()
            return max(0, self.max_per_visitor() - self._visitor.get(visitor_id, 0))

    def check_and_count(self, visitor_id: str, ip: str, text: str) -> GuestDecision:
        """Count one message if it is within every cap; otherwise reject without counting."""
        if len(text) > self.max_chars():
            return GuestDecision(
                False, f"Message too long (max {self.max_chars()} characters)."
            )

        with self._lock:
            self._roll_day()
            now = self._clock()
            used = self._visitor.get(visitor_id, 0)

            if self._total >= self.max_per_day():
                return GuestDecision(
                    False, "The demo has reached its daily limit. Please try again tomorrow."
                )
            if used >= self.max_per_visitor():
                return GuestDecision(
                    False,
                    f"You've used all {self.max_per_visitor()} free demo messages for today.",
                )
            if self._ip.get(ip, 0) >= self.max_per_ip():
                return GuestDecision(
                    False, "Too many demo messages from your network today. Try again tomorrow."
                )
            recent = [t for t in self._recent.get(ip, []) if t > now - 60]
            if len(recent) >= self.max_per_minute():
                self._recent[ip] = recent
                return GuestDecision(False, "Slow down a little and try again in a minute.")

            recent.append(now)
            self._recent[ip] = recent
            self._visitor[visitor_id] = used + 1
            self._ip[ip] = self._ip.get(ip, 0) + 1
            self._total += 1
            return GuestDecision(
                True, remaining=max(0, self.max_per_visitor() - (used + 1))
            )


_limiter = GuestLimiter()


def get_guest_limiter() -> GuestLimiter:
    return _limiter
