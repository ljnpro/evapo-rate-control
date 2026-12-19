"""UTC for ordering; IANA Eastern time for human-facing experiment records."""
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

DISPLAY_TIME_ZONE = "America/New_York"
_ZONE_FILE = Path(__file__).resolve().parent / "assets" / "timezones" / "America_New_York"
# Bundle the single IANA zone so a frozen Windows build has the same DST rules.
with _ZONE_FILE.open("rb") as _stream:
    EASTERN = ZoneInfo.from_file(_stream, key=DISPLAY_TIME_ZONE)


def eastern_iso(value: str | datetime) -> str:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    if stamp.tzinfo is None:
        raise ValueError("An offset-aware timestamp is required")
    return stamp.astimezone(EASTERN).isoformat(timespec="milliseconds")


def eastern_now() -> datetime:
    return datetime.now(timezone.utc).astimezone(EASTERN)
