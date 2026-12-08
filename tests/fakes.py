"""Test doubles shared across test modules."""

from datetime import UTC, datetime, timedelta


class FakeClock:
    """Starts at real time (events are stamped with it) and only moves on sleep."""

    def __init__(self, offset_seconds: float = 0.0) -> None:
        self.current = datetime.now(UTC) + timedelta(seconds=offset_seconds)
        self.slept: list[float] = []

    def now(self) -> datetime:
        return self.current

    def monotonic(self) -> float:
        # Moves only on sleep: a test can step `current` like a wall clock.
        return sum(self.slept)

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.current += timedelta(seconds=seconds)
