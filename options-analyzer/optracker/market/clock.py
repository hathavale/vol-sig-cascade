"""F02: market clock (legacy market_data.py:13-34). Mon-Fri 09:30-16:00 ET inclusive, holidays closed."""
from datetime import datetime, time
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
_OPEN = time(9, 30)
_CLOSE = time(16, 0)


def is_market_open(now=None, holidays=None) -> bool:
    now = now or datetime.now(ET)
    if now.tzinfo is None:
        now = now.replace(tzinfo=ET)
    now = now.astimezone(ET)
    if now.weekday() >= 5:
        return False
    if holidays and now.strftime("%Y-%m-%d") in holidays:
        return False
    return _OPEN <= now.time() <= _CLOSE
