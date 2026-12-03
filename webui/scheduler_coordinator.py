"""Cross-scheduler coordination for shared ChatGPT account checks."""

from __future__ import annotations

import threading


# Plus and Team use different state machines but hit the same account API and
# can both trigger an OTP-backed password login. Only one full check cycle may
# own that recovery path at a time.
CHECK_CYCLE_LOCK = threading.BoundedSemaphore(1)


def try_acquire_check_cycle() -> bool:
    return CHECK_CYCLE_LOCK.acquire(blocking=False)


def release_check_cycle() -> None:
    CHECK_CYCLE_LOCK.release()
