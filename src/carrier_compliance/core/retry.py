WEBHOOK_DELAYS_S = (30, 120, 600, 1800, 7200, 21600)
WEBHOOK_ATTEMPTS = len(WEBHOOK_DELAYS_S) + 1

CHECK_DELAYS_S = (60, 300, 900, 1800)


def delay_before_next(attempt: int, delays_s: tuple[int, ...]) -> int:
    """Seconds to wait after the given failed attempt, counted from 1. The last delay repeats."""
    return delays_s[min(attempt, len(delays_s)) - 1]
