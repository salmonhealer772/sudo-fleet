"""aidancohen-calendar MCP server.

Streamable-HTTP MCP (path /mcp, port 8080) that drives Aidan's open-source
CalDAV calendar (Radicale at cal.aidancohen.com). Every agent and Aidan's phone
read/write the same CalDAV store, so what an agent books shows up on the phone.

Env:
  CALDAV_URL       e.g. https://cal.aidancohen.com/
  CALDAV_USER      e.g. aidan
  CALDAV_PASSWORD
  CAL_TZ           default America/Los_Angeles (naive times are read in this zone)
  CAL_DEFAULT      default calendar display name (created if missing), default "Aidan"
"""

from __future__ import annotations

import datetime as dt
import os
import uuid
from typing import Any, Optional
from zoneinfo import ZoneInfo

import caldav
from icalendar import Calendar, Event, vRecur
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

URL = os.environ.get("CALDAV_URL", "http://127.0.0.1:5232/")
USER = os.environ.get("CALDAV_USER", "aidan")
PASSWORD = os.environ.get("CALDAV_PASSWORD", "")
TZ = ZoneInfo(os.environ.get("CAL_TZ", "America/Los_Angeles"))
DEFAULT_CAL = os.environ.get("CAL_DEFAULT", "Aidan")

mcp = FastMCP(
    "aidancohen-calendar",
    host="0.0.0.0",
    port=int(os.environ.get("PORT", "8080")),
    stateless_http=True,
)


# ── CalDAV helpers ──────────────────────────────────────────────────────────

def _principal() -> caldav.Principal:
    client = caldav.DAVClient(url=URL, username=USER, password=PASSWORD, timeout=30)
    return client.principal()


def _cal_name(cal: caldav.Calendar) -> str:
    try:
        return cal.get_display_name() or str(cal.url).rstrip("/").split("/")[-1]
    except Exception:
        return str(cal.url).rstrip("/").split("/")[-1]


def _calendars(principal=None) -> list[caldav.Calendar]:
    principal = principal or _principal()
    cals = principal.calendars()
    if not cals:
        principal.make_calendar(name=DEFAULT_CAL)
        cals = principal.calendars()
    return cals


def _get_cal(name: Optional[str] = None) -> caldav.Calendar:
    cals = _calendars()
    want = (name or DEFAULT_CAL).strip().lower()
    for c in cals:
        if _cal_name(c).strip().lower() == want:
            return c
    if name:
        raise ValueError(f"no calendar named {name!r}; have: {[_cal_name(c) for c in cals]}")
    return cals[0]


def _parse(value: str, all_day: bool = False):
    """ISO 8601 -> aware datetime (naive read in CAL_TZ), or a date when all_day / date-only."""
    value = value.strip()
    if all_day or (len(value) == 10 and value[4] == "-"):
        return dt.date.fromisoformat(value[:10])
    d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=TZ)
    return d


def _window(start: Optional[str], end: Optional[str], default_days: int):
    s = _parse(start) if start else dt.datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    if isinstance(s, dt.date) and not isinstance(s, dt.datetime):
        s = dt.datetime.combine(s, dt.time(), TZ)
    e = _parse(end) if end else s + dt.timedelta(days=default_days)
    if isinstance(e, dt.date) and not isinstance(e, dt.datetime):
        e = dt.datetime.combine(e, dt.time(), TZ)
    return s, e


def _iso(v) -> Optional[str]:
    if v is None:
        return None
    v = getattr(v, "dt", v)
    if isinstance(v, dt.datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=TZ)
        return v.astimezone(TZ).isoformat()
    return v.isoformat()


def _vevent(obj) -> Any:
    for comp in obj.icalendar_instance.walk("VEVENT"):
        return comp
    return None


def _serialize(obj, cal_name: str) -> dict:
    ev = _vevent(obj)
    if ev is None:
        return {}
    start = ev.get("dtstart")
    all_day = start is not None and not isinstance(start.dt, dt.datetime)
    out = {
        "uid": str(ev.get("uid")),
        "title": str(ev.get("summary", "")),
        "start": _iso(start),
        "end": _iso(ev.get("dtend")) if ev.get("dtend") else None,
        "all_day": all_day,
        "calendar": cal_name,
    }
    for key, field in (("location", "location"), ("description", "description")):
        if ev.get(field):
            out[key] = str(ev.get(field))
    if ev.get("rrule"):
        out["rrule"] = ev.get("rrule").to_ical().decode()
    if ev.get("recurrence-id"):
        out["occurrence"] = _iso(ev.get("recurrence-id"))
    return out


def _sort_key(e: dict) -> str:
    s = e.get("start") or ""
    return s if "T" in s else s + "T00:00:00"


def _find(uid: str):
    for cal in _calendars():
        try:
            return cal, cal.event_by_uid(uid)
        except Exception:
            continue
    raise ValueError(f"no event with uid {uid!r}")


# ── Tools ───────────────────────────────────────────────────────────────────

@mcp.tool()
def now() -> dict:
    """Current date/time in Aidan's timezone. Call this before booking anything relative ("tomorrow", "next Friday")."""
    n = dt.datetime.now(TZ)
    return {"now": n.isoformat(), "weekday": n.strftime("%A"), "timezone": str(TZ)}


@mcp.tool()
def list_calendars() -> dict:
    """List Aidan's calendars (name + url). The default calendar is used when a tool's `calendar` arg is omitted."""
    cals = [{"name": _cal_name(c), "url": str(c.url), "default": _cal_name(c).lower() == DEFAULT_CAL.lower()} for c in _calendars()]
    return {"count": len(cals), "calendars": cals}


@mcp.tool()
def create_calendar(name: str) -> dict:
    """Create a new calendar (e.g. "Work", "SBACO"). It appears on Aidan's phone automatically."""
    cal = _principal().make_calendar(name=name)
    return {"created": name, "url": str(cal.url)}


@mcp.tool()
def list_events(start: Optional[str] = None, end: Optional[str] = None, calendar: Optional[str] = None) -> dict:
    """List events between `start` and `end` (ISO 8601, e.g. "2026-12-01" or "2026-12-01T09:00").
    Defaults: start = today 00:00, end = start + 7 days. Recurring events are expanded into occurrences.
    `calendar` = calendar name; omit to search ALL calendars."""
    s, e = _window(start, end, 7)
    cals = [_get_cal(calendar)] if calendar else _calendars()
    out = []
    for cal in cals:
        name = _cal_name(cal)
        for obj in cal.search(start=s, end=e, event=True, expand=True):
            out.append(_serialize(obj, name))
    out = sorted(out, key=_sort_key)
    return {"window": [s.isoformat(), e.isoformat()], "count": len(out), "events": out}


@mcp.tool()
def search_events(query: str, start: Optional[str] = None, end: Optional[str] = None) -> dict:
    """Case-insensitive text search over title/location/description across all calendars.
    Window defaults to 30 days ago -> 365 days ahead."""
    n = dt.datetime.now(TZ)
    s, e = _window(start or (n - dt.timedelta(days=30)).isoformat(),
                   end or (n + dt.timedelta(days=365)).isoformat(), 365)
    q = query.lower()
    out = []
    for cal in _calendars():
        name = _cal_name(cal)
        for obj in cal.search(start=s, end=e, event=True, expand=True):
            ev = _serialize(obj, name)
            hay = " ".join(str(ev.get(k, "")) for k in ("title", "location", "description")).lower()
            if q in hay:
                out.append(ev)
    out = sorted(out, key=_sort_key)
    return {"window": [s.isoformat(), e.isoformat()], "count": len(out), "events": out}


@mcp.tool()
def get_event(uid: str) -> dict:
    """Get one event by uid (uids come from list_events / search_events)."""
    cal, obj = _find(uid)
    return _serialize(obj, _cal_name(cal))


@mcp.tool()
def create_event(
    title: str,
    start: str,
    end: Optional[str] = None,
    all_day: bool = False,
    location: Optional[str] = None,
    description: Optional[str] = None,
    calendar: Optional[str] = None,
    rrule: Optional[str] = None,
) -> dict:
    """Create an event. `start`/`end` are ISO 8601; times without an offset are Aidan's local time (America/Los_Angeles).
    Timed events default to 1 hour. all_day=true takes dates ("2026-12-25"); end is exclusive and defaults to the next day.
    `rrule` is an iCal recurrence rule without the "RRULE:" prefix, e.g. "FREQ=WEEKLY;BYDAY=MO;COUNT=10".
    Returns the created event (with its uid)."""
    s = _parse(start, all_day)
    if end:
        e = _parse(end, all_day)
    elif isinstance(s, dt.datetime):
        e = s + dt.timedelta(hours=1)
    else:
        e = s + dt.timedelta(days=1)
    ev = Event()
    uid = f"{uuid.uuid4()}@aidancohen.com"
    ev.add("uid", uid)
    ev.add("summary", title)
    ev.add("dtstart", s)
    ev.add("dtend", e)
    ev.add("dtstamp", dt.datetime.now(dt.timezone.utc))
    if location:
        ev.add("location", location)
    if description:
        ev.add("description", description)
    if rrule:
        ev.add("rrule", vRecur.from_ical(rrule.removeprefix("RRULE:")))
    c = Calendar()
    c.add("prodid", "-//aidancohen-calendar-mcp//EN")
    c.add("version", "2.0")
    c.add_component(ev)
    cal = _get_cal(calendar)
    obj = cal.save_event(c.to_ical().decode())
    return {"created": True, **_serialize(obj, _cal_name(cal))}


@mcp.tool()
def update_event(
    uid: str,
    title: Optional[str] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
    location: Optional[str] = None,
    description: Optional[str] = None,
) -> dict:
    """Change fields on an existing event (only the fields you pass). Moving `start` without `end` keeps the duration.
    For recurring events this edits the whole series."""
    cal, obj = _find(uid)
    inst = obj.icalendar_instance
    ev = next(iter(inst.walk("VEVENT")))
    old_s = ev.get("dtstart").dt
    old_e = ev.get("dtend").dt if ev.get("dtend") else None
    all_day = not isinstance(old_s, dt.datetime)
    if title is not None:
        ev["summary"] = title
    if location is not None:
        ev.pop("location", None)
        if location:
            ev.add("location", location)
    if description is not None:
        ev.pop("description", None)
        if description:
            ev.add("description", description)
    if start is not None:
        new_s = _parse(start, all_day)
        ev.pop("dtstart", None)
        ev.add("dtstart", new_s)
        if end is None and old_e is not None:
            ev.pop("dtend", None)
            ev.add("dtend", new_s + (old_e - old_s))
    if end is not None:
        ev.pop("dtend", None)
        ev.add("dtend", _parse(end, all_day))
    ev.pop("dtstamp", None)
    ev.add("dtstamp", dt.datetime.now(dt.timezone.utc))
    seq = int(ev.get("sequence", 0)) + 1
    ev.pop("sequence", None)
    ev.add("sequence", seq)
    obj.icalendar_instance = inst
    obj.save()
    return {"updated": True, **_serialize(obj, _cal_name(cal))}


@mcp.tool()
def delete_event(uid: str) -> dict:
    """Delete an event by uid (deletes the whole series for recurring events)."""
    cal, obj = _find(uid)
    summary = _serialize(obj, _cal_name(cal))
    obj.delete()
    return {"deleted": True, **summary}


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
