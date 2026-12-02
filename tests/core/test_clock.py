from datetime import UTC

from oncer.core.clock import SystemClock


async def test_system_clock_is_aware_utc_and_sleeps() -> None:
    clock = SystemClock()
    before = clock.now()
    await clock.sleep(0)
    assert before.tzinfo is UTC
    assert clock.now() >= before
