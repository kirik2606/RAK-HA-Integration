"""Release metadata only: numeric legacy versions or a real calendar date and daily build."""
from datetime import date
import re

LEGACY = r"[0-9]+\.[0-9]+\.[0-9]+"
CALENDAR = r"(?:[0-9]{2}|[1-9][0-9]{2,3})\.[0-9]{2}\.[0-9]{2}\.[1-9][0-9]*"
STABLE = rf"(?:{LEGACY}|{CALENDAR})"


def is_calendar(value):
    if not isinstance(value, str) or not re.fullmatch(CALENDAR, value):
        return False
    year, month, day, _ = value.split(".")
    try:
        date(2000 + int(year), int(month), int(day))
    except ValueError:
        return False
    return True


def stable(value):
    return isinstance(value, str) and (bool(re.fullmatch(LEGACY, value)) or is_calendar(value))
