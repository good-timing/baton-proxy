"""Events this process did not deliver, by reason (SPEC §11.2 rule 8): every
event is either delivered or counted here, except at close, where the count
is best effort. The HTTP sink reports the totals (SPEC §11.4.7)."""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from collections import Counter
from typing import Literal

DropReason = Literal[
    "buffer_full", "refused", "encode_failed", "write_failed", "after_close", "unsent_at_close"
]

_RECOVERY_LOG_SECONDS = 60.0

logger = logging.getLogger(__name__)


class DropCounts:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reset()

    def add(self, reason: DropReason, n: int = 1) -> None:
        if n <= 0:
            return
        with self._lock:
            self._total[reason] += n
            self._since_delivery[reason] += n

    def total(self) -> dict[str, int]:
        with self._lock:
            return dict(self._total)

    def next_report_sequence(self) -> int:
        """By the clock, in microseconds, so the numbers rise across the
        process's reports and take nothing from the events' own counter."""
        with self._lock:
            self._report_sequence = max(self._report_sequence + 1, time.time_ns() // 1000)
            return self._report_sequence

    def log_recovery(self) -> None:
        """Called on each delivery: names what was lost before it, the other
        half of a drop's own warning, which says only that loss started."""
        if not self._since_delivery:
            return
        now = time.monotonic()
        with self._lock:
            if now - self._last_recovery_log < _RECOVERY_LOG_SECONDS:
                return
            lost = dict(self._since_delivery)
            self._since_delivery.clear()
            self._last_recovery_log = now
        logger.warning(
            "baton-proxy: delivering again; %d event(s) lost before this: %s.",
            sum(lost.values()),
            ", ".join(f"{reason} {n}" for reason, n in sorted(lost.items())),
        )

    def _reset(self) -> None:
        self.instance_id = str(uuid.uuid4())
        with self._lock:
            self._total: Counter[str] = Counter()
            self._since_delivery: Counter[str] = Counter()
            self._last_recovery_log = -_RECOVERY_LOG_SECONDS
            self._report_sequence = 0


PROCESS_DROPS = DropCounts()


def _after_fork_in_child() -> None:
    # A forked child is a new process: its own id and counts. The parent's
    # lock may have been held by another thread at fork, so it is replaced.
    PROCESS_DROPS._lock = threading.Lock()
    PROCESS_DROPS._reset()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
