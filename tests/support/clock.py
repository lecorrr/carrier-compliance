from datetime import UTC, datetime, timedelta


class Clock:
    """Starts at the real time, because the database and the federal stub use theirs, and moves
    only when a test says so."""

    def __init__(self) -> None:
        self._now = datetime.now(tz=UTC)

    def __call__(self) -> datetime:
        return self._now

    def advance(self, by: timedelta) -> None:
        self._now += by
