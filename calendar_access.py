"""
JARVIS Calendar Access — read Apple Calendar via AppleScript.

Strategy: fetch all events per-calendar in parallel (bulk property access),
filter dates in Python. Results cached and refreshed in background.
"""

import asyncio
import logging
import os
import platform
import time as _time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import httpx

log = logging.getLogger("jarvis.calendar")

_LOCAL_TZ = datetime.now().astimezone().tzinfo
_CALENDAR_PROVIDER = os.getenv("CALENDAR_PROVIDER", "").strip().lower()
_USE_GOOGLE = _CALENDAR_PROVIDER == "google" or (
    platform.system() != "Darwin" and _CALENDAR_PROVIDER != "apple"
)

def _read_calendar_accounts() -> list[str]:
    """Parse CALENDAR_ACCOUNTS env var into a list."""
    env = os.getenv("CALENDAR_ACCOUNTS", "")
    return [a.strip() for a in env.split(",") if a.strip()] if env.strip() else []


# Calendars to scan — set CALENDAR_ACCOUNTS env var to a comma-separated list,
# or leave empty to use provider defaults.
USER_CALENDARS: list[str] = _read_calendar_accounts()

_auto_discovered = False

# Cache: refreshed in background, never blocks responses
_event_cache: list[dict] = []
_cache_time: float = 0
_calendar_launched = False

# Google Calendar token cache
_google_access_token: str = ""
_google_token_expiry: float = 0.0
_google_token_lock = asyncio.Lock()
_google_env_warned = False

# Per-calendar AppleScript: bulk property access (fast), no `whose` clause
_BULK_SCRIPT = '''
tell application "Calendar"
    set cal to calendar "{cal_name}"
    set dateList to start date of every event of cal
    set summaryList to summary of every event of cal
    set allDayList to allday event of every event of cal
    set output to ""
    repeat with i from 1 to count of dateList
        set output to output & ((item i of dateList) as string) & "|||" & (item i of summaryList) & "|||" & (item i of allDayList) & linefeed
    end repeat
    return output
end tell
'''


def _format_time(dt: datetime) -> str:
    """Format time without platform-specific strftime flags."""
    return dt.strftime("%I:%M %p").lstrip("0")


def _localize_naive(dt: datetime) -> datetime:
    """Convert aware datetimes to local naive; keep naive as-is."""
    if dt.tzinfo is not None:
        return dt.astimezone(_LOCAL_TZ).replace(tzinfo=None)
    return dt


async def _ensure_calendar_running():
    """Launch Calendar.app if not already running."""
    global _calendar_launched
    if _calendar_launched:
        return
    try:
        proc = await asyncio.create_subprocess_exec(
            "open", "-a", "Calendar", "-g",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=5)
        await asyncio.sleep(2)
        _calendar_launched = True
        log.info("Calendar.app launched")
    except Exception as e:
        log.warning(f"Failed to launch Calendar: {e}")


async def _fetch_calendar_events(cal_name: str, timeout: float = 12.0) -> list[dict]:
    """Fetch all events from one calendar, filter to today in Python."""
    script = _BULK_SCRIPT.replace("{cal_name}", cal_name)
    try:
        proc = await asyncio.create_subprocess_exec(
            "osascript", "-e", script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        if proc.returncode != 0:
            return []

        raw = stdout.decode().strip()
        if not raw:
            return []

        # Parse and filter to today
        now = datetime.now()
        today_date = now.date()
        events = []

        for line in raw.split("\n"):
            parts = line.strip().split("|||")
            if len(parts) < 3:
                continue
            date_str = parts[0].strip()
            title = parts[1].strip()
            all_day = parts[2].strip().lower() == "true"

            # Parse AppleScript date: "Wednesday, March 18, 2026 at 2:00:00 PM"
            try:
                parsed = _parse_applescript_date(date_str)
                if parsed and parsed.date() == today_date:
                    parsed = _localize_naive(parsed)
                    time_str = "ALL_DAY" if all_day else _format_time(parsed)
                    events.append({
                        "calendar": cal_name,
                        "title": title,
                        "start": time_str,
                        "start_dt": parsed,
                        "all_day": all_day,
                    })
            except Exception:
                continue

        return events

    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        log.debug(f"Calendar {cal_name} timed out")
        return []
    except Exception as e:
        log.debug(f"Calendar {cal_name} error: {e}")
        return []


def _parse_applescript_date(s: str) -> datetime | None:
    """Parse 'Wednesday, March 18, 2026 at 2:00:00 PM' to datetime."""
    # Remove day name prefix
    if ", " in s:
        s = s.split(", ", 1)[1]
    # Try common formats
    for fmt in [
        "%B %d, %Y at %I:%M:%S %p",
        "%B %d, %Y at %H:%M:%S",
    ]:
        try:
            return datetime.strptime(s.strip(), fmt)
        except ValueError:
            continue
    return None


def _google_env() -> tuple[str, str, str, str]:
    client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    refresh_token = os.getenv("GOOGLE_REFRESH_TOKEN", "").strip()
    calendar_id = os.getenv("GOOGLE_CALENDAR_ID", "primary").strip() or "primary"
    return client_id, client_secret, refresh_token, calendar_id


async def _get_google_access_token() -> str | None:
    global _google_access_token, _google_token_expiry, _google_env_warned
    client_id, client_secret, refresh_token, _ = _google_env()
    if not client_id or not client_secret or not refresh_token:
        if not _google_env_warned:
            log.warning("Google Calendar not configured — set GOOGLE_CLIENT_ID/SECRET/REFRESH_TOKEN")
            _google_env_warned = True
        return None

    now = _time.time()
    if _google_access_token and now < (_google_token_expiry - 60):
        return _google_access_token

    async with _google_token_lock:
        now = _time.time()
        if _google_access_token and now < (_google_token_expiry - 60):
            return _google_access_token

        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
            )
        if resp.status_code != 200:
            log.warning(f"Google token refresh failed: HTTP {resp.status_code}")
            return None

        data = resp.json()
        _google_access_token = data.get("access_token", "")
        expires_in = float(data.get("expires_in", 0))
        _google_token_expiry = _time.time() + expires_in
        return _google_access_token or None


async def _google_api_get(path: str, params: dict | None = None) -> dict | None:
    token = await _get_google_access_token()
    if not token:
        return None

    url = f"https://www.googleapis.com/calendar/v3/{path.lstrip('/')}"
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=12.0) as client:
        resp = await client.get(url, headers=headers, params=params)

    if resp.status_code == 401:
        # Token expired or revoked — clear cache and retry once
        global _google_access_token, _google_token_expiry
        _google_access_token = ""
        _google_token_expiry = 0.0
        token = await _get_google_access_token()
        if not token:
            return None
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.get(url, headers=headers, params=params)

    if resp.status_code != 200:
        log.warning(f"Google Calendar API error: HTTP {resp.status_code}")
        return None
    return resp.json()


def _parse_rfc3339(value: str) -> datetime | None:
    try:
        if value.endswith("Z"):
            value = value.replace("Z", "+00:00")
        return datetime.fromisoformat(value)
    except Exception:
        return None


async def _google_list_calendars() -> list[dict]:
    data = await _google_api_get("users/me/calendarList", params={"fields": "items(id,summary,primary)"})
    if not data:
        return []
    return data.get("items", []) or []


def _filter_google_calendars(items: list[dict], requested: list[str], default_id: str) -> list[dict]:
    if requested:
        wanted = {r.strip().lower() for r in requested if r.strip()}
        filtered = []
        for item in items:
            cid = str(item.get("id", "")).lower()
            summary = str(item.get("summary", "")).lower()
            if cid in wanted or summary in wanted or ("primary" in wanted and item.get("primary")):
                filtered.append(item)
        return filtered

    # Default to GOOGLE_CALENDAR_ID if set
    if default_id:
        for item in items:
            if item.get("id") == default_id or (default_id == "primary" and item.get("primary")):
                return [item]
    return items


async def _google_fetch_events(calendar_id: str, calendar_name: str, time_min: str, time_max: str) -> list[dict]:
    data = await _google_api_get(
        f"calendars/{quote(calendar_id, safe='')}/events",
        params={
            "timeMin": time_min,
            "timeMax": time_max,
            "singleEvents": "true",
            "orderBy": "startTime",
        },
    )
    if not data:
        return []

    events: list[dict] = []
    for item in data.get("items", []) or []:
        if item.get("status") == "cancelled":
            continue
        title = item.get("summary", "(No title)")
        start_info = item.get("start", {})
        all_day = False
        start_dt: datetime | None = None

        if "date" in start_info:
            all_day = True
            try:
                start_dt = datetime.strptime(start_info["date"], "%Y-%m-%d")
            except Exception:
                start_dt = None
        elif "dateTime" in start_info:
            parsed = _parse_rfc3339(start_info["dateTime"])
            start_dt = _localize_naive(parsed) if parsed else None

        if not start_dt:
            continue

        time_str = "ALL_DAY" if all_day else _format_time(start_dt)
        events.append({
            "calendar": calendar_name,
            "title": title,
            "start": time_str,
            "start_dt": start_dt,
            "all_day": all_day,
        })

    return events


async def refresh_cache():
    """Refresh the event cache. Called from background loop."""
    global _event_cache, _cache_time, USER_CALENDARS, _auto_discovered
    USER_CALENDARS = _read_calendar_accounts()

    if _USE_GOOGLE:
        start = _time.time()
        client_id, client_secret, refresh_token, default_id = _google_env()
        if not client_id or not client_secret or not refresh_token:
            _event_cache = []
            _cache_time = _time.time()
            return

        calendars = await _google_list_calendars()
        if not calendars:
            _event_cache = []
            _cache_time = _time.time()
            return

        selected = _filter_google_calendars(calendars, USER_CALENDARS, default_id)
        if not selected:
            log.warning("No matching Google calendars — check CALENDAR_ACCOUNTS")
            _event_cache = []
            _cache_time = _time.time()
            return

        now = datetime.now().astimezone()
        start_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end_day = start_day + timedelta(days=1)
        time_min = start_day.isoformat()
        time_max = end_day.isoformat()

        all_events: list[dict] = []
        results = await asyncio.gather(
            *[_google_fetch_events(c["id"], c.get("summary", "Calendar"), time_min, time_max) for c in selected],
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, list):
                all_events.extend(result)

        all_events.sort(key=lambda e: (not e["all_day"], e.get("start_dt") or datetime.max))
        _event_cache = all_events
        _cache_time = _time.time()
        elapsed = _time.time() - start
        log.info(f"Calendar cache refreshed: {len(all_events)} events today ({elapsed:.1f}s)")
        return

    await _ensure_calendar_running()

    # Auto-discover calendars if none configured
    if not USER_CALENDARS and not _auto_discovered:
        _auto_discovered = True
        discovered = await get_calendar_names()
        if discovered:
            USER_CALENDARS = discovered
            log.info(f"Auto-discovered calendars: {USER_CALENDARS}")
        else:
            log.warning("No calendars discovered — set CALENDAR_ACCOUNTS env var")
            return

    if not USER_CALENDARS:
        return

    start = _time.time()
    # Fetch calendars in small batches — Calendar.app chokes on too many parallel osascript
    all_events = []
    batch_size = 2
    for i in range(0, len(USER_CALENDARS), batch_size):
        batch = USER_CALENDARS[i:i + batch_size]
        results = await asyncio.gather(
            *[_fetch_calendar_events(cal, timeout=15) for cal in batch],
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, list):
                all_events.extend(result)

    # Sort by time (all-day first, then by start time)
    all_events.sort(key=lambda e: (not e["all_day"], e.get("start_dt") or datetime.max))

    _event_cache = all_events
    _cache_time = _time.time()
    elapsed = _time.time() - start
    log.info(f"Calendar cache refreshed: {len(all_events)} events today ({elapsed:.1f}s)")


async def get_todays_events() -> list[dict]:
    """Get today's events from cache. Returns cached data immediately."""
    if not _event_cache and _cache_time == 0:
        # First call — try a quick refresh
        await refresh_cache()
    return _event_cache


async def get_upcoming_events(hours: int = 4) -> list[dict]:
    """Get events in the next N hours from cache."""
    events = await get_todays_events()
    now = datetime.now()
    cutoff = now + timedelta(hours=hours)
    return [
        e for e in events
        if not e["all_day"] and e.get("start_dt") and now <= e["start_dt"] <= cutoff
    ]


async def get_next_event() -> dict | None:
    """Get the single next upcoming event."""
    events = await get_upcoming_events(hours=24)
    return events[0] if events else None


async def get_calendar_names() -> list[str]:
    """Get list of all calendar names."""
    if _USE_GOOGLE:
        calendars = await _google_list_calendars()
        return [c.get("summary", "").strip() for c in calendars if c.get("summary")]

    await _ensure_calendar_running()
    try:
        proc = await asyncio.create_subprocess_exec(
            "osascript", "-e",
            'tell application "Calendar" to return name of every calendar',
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        if proc.returncode == 0:
            return [c.strip() for c in stdout.decode().strip().split(",") if c.strip()]
    except Exception:
        pass
    return []


def format_events_for_context(events: list[dict]) -> str:
    """Format events as context for the LLM."""
    if not events:
        return "No events scheduled today."

    lines = []
    for evt in events:
        if evt.get("all_day"):
            entry = f"  All day — {evt['title']}"
        else:
            entry = f"  {evt['start']} — {evt['title']}"
        if evt.get("calendar"):
            entry += f" [{evt['calendar']}]"
        lines.append(entry)

    return "\n".join(lines)


def format_schedule_summary(events: list[dict]) -> str:
    """Format a brief voice-friendly summary of the schedule."""
    if not events:
        return "Your schedule is clear today, sir."

    count = len(events)
    if count == 1:
        evt = events[0]
        if evt.get("all_day"):
            return f"You have one all-day event: {evt['title']}."
        return f"You have one event: {evt['title']} at {evt['start']}."

    summaries = []
    for evt in events[:5]:
        if evt.get("all_day"):
            summaries.append(f"{evt['title']} all day")
        else:
            summaries.append(f"{evt['title']} at {evt['start']}")

    result = f"You have {count} events today. "
    result += ". ".join(summaries[:3])
    if count > 3:
        result += f". And {count - 3} more."
    return result
