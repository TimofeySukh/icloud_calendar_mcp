#!/usr/bin/env python3
import base64
import json
import os
import re
import sqlite3
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests
from dateutil import parser as date_parser
from dateutil.rrule import rrulestr
from lxml import etree


SERVER_NAME = "icloud-calendar-mcp-clean"
SERVER_VERSION = "0.1.0"
ICLOUD_CALDAV_URL = os.environ.get("ICLOUD_CALDAV_URL", "https://caldav.icloud.com")
DEFAULT_DB = Path.home() / ".local" / "share" / "icloud-calendar-mcp-clean" / "cache.sqlite3"
MAX_BODY_BYTES = int(os.environ.get("ICLOUD_CALDAV_MAX_BODY_BYTES", str(10 * 1024 * 1024)))
REQUEST_TIMEOUT = (15, 60)


NS = {
    "d": "DAV:",
    "c": "urn:ietf:params:xml:ns:caldav",
    "cs": "http://calendarserver.org/ns/",
    "ical": "http://apple.com/ns/ical/",
}


def eprint(*args: Any) -> None:
    print(*args, file=sys.stderr, flush=True)


def utc_now_basic() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def parse_xml(text: str) -> etree._Element:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=False)
    return etree.fromstring(text.encode("utf-8"), parser=parser)


def first_text(node: etree._Element, xpath: str) -> str | None:
    found = node.xpath(xpath, namespaces=NS)
    if not found:
        return None
    value = found[0]
    if isinstance(value, etree._Element):
        return (value.text or "").strip() or None
    return str(value).strip() or None


def all_text(node: etree._Element, xpath: str) -> list[str]:
    out: list[str] = []
    for value in node.xpath(xpath, namespaces=NS):
        if isinstance(value, etree._Element):
            text = (value.text or "").strip()
        else:
            text = str(value).strip()
        if text:
            out.append(text)
    return out


def normalize_etag(etag: str | None) -> str | None:
    if not etag:
        return None
    etag = etag.strip()
    if etag.startswith("W/"):
        etag = etag[2:].strip()
    return etag or None


def unfold_ics(ics: str) -> list[str]:
    normalized = ics.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for line in normalized.split("\n"):
        if line.startswith((" ", "\t")) and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    return lines


def unescape_ics_text(value: str) -> str:
    return (
        value.replace("\\n", "\n")
        .replace("\\N", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
    )


def split_ics_prop(line: str) -> tuple[str, dict[str, str], str] | None:
    if ":" not in line:
        return None
    left, value = line.split(":", 1)
    parts = left.split(";")
    name = parts[0].upper()
    params: dict[str, str] = {}
    for part in parts[1:]:
        if "=" in part:
            key, val = part.split("=", 1)
            params[key.upper()] = val.strip('"')
    return name, params, value


def escape_ics_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace(";", "\\;").replace(",", "\\,")


def fold_ics_line(line: str) -> str:
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    out: list[str] = []
    current = ""
    for ch in line:
        if len((current + ch).encode("utf-8")) > 75:
            out.append(current)
            current = " " + ch
        else:
            current += ch
    out.append(current)
    return "\r\n".join(out)


def format_dt(value: str, timezone_name: str | None = None) -> str:
    dt = date_parser.isoparse(value)
    if dt.tzinfo is None and timezone_name:
        return dt.strftime("%Y%m%dT%H%M%S")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def combine_date_time(date_value: Any, time_value: Any) -> str:
    time_text = str(time_value)
    if "T" in time_text:
        return time_text
    date_text = str(date_value) if date_value else ""
    if not date_text:
        raise RuntimeError("date is required when time is not a full datetime")
    return f"{date_text}T{time_text}"


def parse_ics_datetime(value: str, params: dict[str, str]) -> tuple[str | None, str | None, bool]:
    if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", value):
        return None, f"{value[0:4]}-{value[4:6]}-{value[6:8]}", True
    try:
        if value.endswith("Z"):
            dt = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            return dt.isoformat().replace("+00:00", "Z"), None, False
        dt = datetime.strptime(value, "%Y%m%dT%H%M%S")
        tzid = params.get("TZID")
        return dt.isoformat(), None, False if not tzid else False
    except ValueError:
        return value, None, False


def parse_ics_events(ics: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    current: list[tuple[str, dict[str, str], str]] | None = None
    for line in unfold_ics(ics):
        if line.upper() == "BEGIN:VEVENT":
            current = []
            continue
        if line.upper() == "END:VEVENT":
            if current is not None:
                parsed = parse_vevent(current)
                if parsed:
                    events.append(parsed)
            current = None
            continue
        if current is not None:
            prop = split_ics_prop(line)
            if prop:
                current.append(prop)
    return events


def patch_ics_event(ics: str, updates: dict[str, Any]) -> str:
    lines = unfold_ics(ics)
    output: list[str] = []
    in_event = False
    event_buffer: list[str] = []
    seen: set[str] = set()

    def updated_line(name: str, params: dict[str, str], old_value: str, seen_props: set[str]) -> str | None:
        if name == "SUMMARY" and "title" in updates:
            seen_props.add("SUMMARY")
            return f"SUMMARY:{escape_ics_text(str(updates['title']))}"
        if name == "DESCRIPTION" and "description" in updates:
            seen_props.add("DESCRIPTION")
            value = updates.get("description")
            return f"DESCRIPTION:{escape_ics_text(str(value))}" if value else None
        if name == "LOCATION" and "location" in updates:
            seen_props.add("LOCATION")
            value = updates.get("location")
            return f"LOCATION:{escape_ics_text(str(value))}" if value else None
        if name == "DTSTART" and ("start_time" in updates or "start_date" in updates or "is_all_day" in updates):
            seen_props.add("DTSTART")
            if updates.get("is_all_day"):
                start_date = updates.get("start_date")
                if not start_date:
                    raise RuntimeError("start_date is required when changing to all-day")
                return f"DTSTART;VALUE=DATE:{str(start_date).replace('-', '')}"
            start_time = updates.get("start_time")
            if not start_time:
                return None
            tz = updates.get("timezone")
            prefix = f";TZID={tz}" if tz else ""
            value = combine_date_time(updates.get("start_date"), start_time)
            return f"DTSTART{prefix}:{format_dt(value, tz)}"
        if name == "DTEND" and ("end_time" in updates or "end_date" in updates or "is_all_day" in updates):
            seen_props.add("DTEND")
            if updates.get("is_all_day"):
                end_date = updates.get("end_date") or updates.get("start_date")
                if not end_date:
                    raise RuntimeError("end_date or start_date is required when changing to all-day")
                exclusive = (datetime.strptime(str(end_date), "%Y-%m-%d").date() + timedelta(days=1)).strftime("%Y%m%d")
                return f"DTEND;VALUE=DATE:{exclusive}"
            end_time = updates.get("end_time")
            if not end_time:
                return None
            tz = updates.get("end_timezone") or updates.get("timezone")
            prefix = f";TZID={tz}" if tz else ""
            value = combine_date_time(updates.get("end_date") or updates.get("start_date"), end_time)
            return f"DTEND{prefix}:{format_dt(value, tz)}"
        if name == "LAST-MODIFIED":
            seen_props.add("LAST-MODIFIED")
            return f"LAST-MODIFIED:{utc_now_basic()}"
        return fold_ics_line(";".join([name] + [f"{k}={v}" for k, v in params.items()]) + f":{old_value}")

    def patch_event_buffer(buffer: list[str]) -> list[str]:
        # Recurrence overrides carry RECURRENCE-ID. Leave those untouched when
        # updating a whole series; otherwise iCloud rejects the resource.
        if any(line.upper().startswith("RECURRENCE-ID") for line in buffer):
            return buffer

        patched: list[str] = []
        seen_props: set[str] = set()
        for line in buffer:
            upper = line.upper()
            if upper in {"BEGIN:VEVENT", "END:VEVENT"}:
                if upper == "END:VEVENT":
                    if "title" in updates and "SUMMARY" not in seen_props:
                        patched.append(f"SUMMARY:{escape_ics_text(str(updates['title']))}")
                    if "description" in updates and "DESCRIPTION" not in seen_props and updates.get("description"):
                        patched.append(f"DESCRIPTION:{escape_ics_text(str(updates['description']))}")
                    if "location" in updates and "LOCATION" not in seen_props and updates.get("location"):
                        patched.append(f"LOCATION:{escape_ics_text(str(updates['location']))}")
                    if ("start_time" in updates or "start_date" in updates or "is_all_day" in updates) and "DTSTART" not in seen_props:
                        if updates.get("is_all_day"):
                            patched.append(f"DTSTART;VALUE=DATE:{str(updates['start_date']).replace('-', '')}")
                        else:
                            tz = updates.get("timezone")
                            prefix = f";TZID={tz}" if tz else ""
                            value = combine_date_time(updates.get("start_date"), updates["start_time"])
                            patched.append(f"DTSTART{prefix}:{format_dt(value, tz)}")
                    if ("end_time" in updates or "end_date" in updates or "is_all_day" in updates) and "DTEND" not in seen_props:
                        if updates.get("is_all_day"):
                            end_date = updates.get("end_date") or updates.get("start_date")
                            exclusive = (datetime.strptime(str(end_date), "%Y-%m-%d").date() + timedelta(days=1)).strftime("%Y%m%d")
                            patched.append(f"DTEND;VALUE=DATE:{exclusive}")
                        else:
                            tz = updates.get("end_timezone") or updates.get("timezone")
                            prefix = f";TZID={tz}" if tz else ""
                            value = combine_date_time(updates.get("end_date") or updates.get("start_date"), updates["end_time"])
                            patched.append(f"DTEND{prefix}:{format_dt(value, tz)}")
                    if "LAST-MODIFIED" not in seen_props:
                        patched.append(f"LAST-MODIFIED:{utc_now_basic()}")
                patched.append(line)
                continue
            prop = split_ics_prop(line)
            if prop:
                replacement = updated_line(*prop, seen_props)
                if replacement:
                    patched.append(replacement)
            else:
                patched.append(line)
        return patched

    for line in lines:
        upper = line.upper()
        if upper == "BEGIN:VEVENT":
            in_event = True
            event_buffer = [line]
            continue
        if in_event:
            event_buffer.append(line)
        if upper == "END:VEVENT" and in_event:
            output.extend(patch_event_buffer(event_buffer))
            in_event = False
            event_buffer = []
            continue
        if not in_event:
            output.append(line)
    return "\r\n".join(output) + "\r\n"


def parse_vevent(props: list[tuple[str, dict[str, str], str]]) -> dict[str, Any] | None:
    event: dict[str, Any] = {"isAllDay": False}
    categories: list[str] = []
    alarms: list[dict[str, Any]] = []
    for name, params, value in props:
        if name == "UID":
            event["uid"] = value.strip()
        elif name == "SUMMARY":
            event["summary"] = unescape_ics_text(value)
        elif name == "DESCRIPTION":
            event["description"] = unescape_ics_text(value)
        elif name == "LOCATION":
            event["location"] = unescape_ics_text(value)
        elif name == "STATUS":
            event["status"] = value
        elif name == "URL":
            event["url"] = value
        elif name == "RRULE":
            event["rrule"] = value
        elif name == "RECURRENCE-ID":
            dt, date, all_day = parse_ics_datetime(value, params)
            event["recurrenceId"] = date if all_day else dt
        elif name == "CATEGORIES":
            categories.extend([unescape_ics_text(v) for v in value.split(",") if v])
        elif name == "DTSTART":
            dt, date, all_day = parse_ics_datetime(value, params)
            event["isAllDay"] = all_day
            if all_day:
                event["startDate"] = date
            else:
                event["startTime"] = dt
                if params.get("TZID"):
                    event["timezone"] = params["TZID"]
        elif name == "DTEND":
            dt, date, all_day = parse_ics_datetime(value, params)
            if all_day and date:
                try:
                    end = datetime.strptime(date, "%Y-%m-%d").date() - timedelta(days=1)
                    event["endDate"] = end.isoformat()
                except ValueError:
                    event["endDate"] = date
            else:
                event["endTime"] = dt
                if params.get("TZID"):
                    event["endTimezone"] = params["TZID"]
        elif name == "TRIGGER":
            alarms.append({"trigger": value})
    if categories:
        event["categories"] = categories
    if alarms:
        event["alarms"] = alarms
    if not event.get("uid"):
        return None
    event.setdefault("summary", "")
    if event.get("status") == "CANCELLED":
        event["cancelled"] = True
    return event


def event_start_dt(event: dict[str, Any]) -> datetime | None:
    value = event.get("startDate") or event.get("startTime")
    if not value:
        return None
    try:
        if event.get("isAllDay"):
            return datetime.strptime(str(value), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        dt = date_parser.isoparse(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


def event_end_dt(event: dict[str, Any]) -> datetime | None:
    value = event.get("endDate") or event.get("endTime")
    if not value:
        return None
    try:
        if event.get("isAllDay"):
            return datetime.strptime(str(value), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        dt = date_parser.isoparse(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


def event_in_range(event: dict[str, Any], start_date: str, end_date: str) -> bool:
    start = event_start_dt(event)
    if start is None:
        return True
    window_start = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    window_end = (datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)).replace(tzinfo=timezone.utc)
    end = event_end_dt(event) or start
    return start < window_end and end >= window_start


def with_shifted_occurrence(event: dict[str, Any], occurrence: datetime) -> dict[str, Any]:
    original_start = event_start_dt(event)
    original_end = event_end_dt(event)
    shifted = dict(event)
    shifted.pop("rrule", None)
    shifted["recurringMasterUid"] = event.get("uid")
    shifted["occurrenceId"] = occurrence.isoformat().replace("+00:00", "Z")
    if original_start and original_end:
        duration = original_end - original_start
    else:
        duration = timedelta(days=0 if event.get("isAllDay") else 1)

    if event.get("isAllDay"):
        shifted["startDate"] = occurrence.date().isoformat()
        shifted["endDate"] = (occurrence + duration).date().isoformat()
    else:
        original_had_zone = str(event.get("startTime", "")).endswith("Z") or "+" in str(event.get("startTime", ""))
        if original_had_zone:
            shifted["startTime"] = occurrence.isoformat().replace("+00:00", "Z")
            shifted["endTime"] = (occurrence + duration).isoformat().replace("+00:00", "Z")
        else:
            shifted["startTime"] = occurrence.replace(tzinfo=None).isoformat()
            shifted["endTime"] = (occurrence + duration).replace(tzinfo=None).isoformat()
    return shifted


def expand_event_for_range(
    event: dict[str, Any],
    start_date: str,
    end_date: str,
    excluded_occurrence_starts: set[str] | None = None,
) -> list[dict[str, Any]]:
    if not event.get("rrule") or event.get("recurrenceId"):
        return [event] if event_in_range(event, start_date, end_date) else []

    excluded_occurrence_starts = excluded_occurrence_starts or set()
    dtstart = event_start_dt(event)
    if dtstart is None:
        return [event]
    window_start = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    window_end = (datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)).replace(tzinfo=timezone.utc)
    try:
        rule = rrulestr(str(event["rrule"]), dtstart=dtstart)
        occurrences = rule.between(window_start, window_end, inc=True)
    except Exception:
        return [event] if event_in_range(event, start_date, end_date) else []
    expanded = [with_shifted_occurrence(event, occurrence) for occurrence in occurrences]
    return [
        occurrence
        for occurrence in expanded
        if (occurrence.get("startTime") or occurrence.get("startDate") or occurrence.get("occurrenceId")) not in excluded_occurrence_starts
    ]


@dataclass
class Calendar:
    id: str
    href: str
    url: str
    name: str
    color: str | None
    read_only: bool


@dataclass
class CalDavEvent:
    uid: str
    href: str
    url: str
    etag: str | None
    ics: str
    calendar_id: str


class Cache:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute(
            """
            create table if not exists events (
                uid text primary key,
                href text not null,
                url text not null,
                etag text,
                calendar_id text not null,
                ics text not null,
                updated_at text not null
            )
            """
        )
        self.db.commit()

    def upsert(self, event: CalDavEvent) -> None:
        self.db.execute(
            """
            insert into events(uid, href, url, etag, calendar_id, ics, updated_at)
            values (?, ?, ?, ?, ?, ?, ?)
            on conflict(uid) do update set
                href=excluded.href,
                url=excluded.url,
                etag=excluded.etag,
                calendar_id=excluded.calendar_id,
                ics=excluded.ics,
                updated_at=excluded.updated_at
            """,
            (event.uid, event.href, event.url, event.etag, event.calendar_id, event.ics, utc_now_basic()),
        )
        self.db.commit()

    def get(self, uid: str) -> CalDavEvent | None:
        row = self.db.execute("select * from events where uid = ?", (uid,)).fetchone()
        if not row:
            return None
        return CalDavEvent(row["uid"], row["href"], row["url"], row["etag"], row["ics"], row["calendar_id"])

    def delete(self, uid: str) -> None:
        self.db.execute("delete from events where uid = ?", (uid,))
        self.db.commit()


class CalDavClient:
    def __init__(self, username: str, password: str, cache: Cache, base_url: str = ICLOUD_CALDAV_URL) -> None:
        self.base_url = base_url.rstrip("/")
        self.cache = cache
        self.session = requests.Session()
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        self.session.headers.update({"Authorization": f"Basic {token}", "User-Agent": f"{SERVER_NAME}/{SERVER_VERSION}"})
        self._calendars: list[Calendar] | None = None

    def request(self, method: str, url: str, body: str | None = None, headers: dict[str, str] | None = None) -> requests.Response:
        req_headers = dict(headers or {})
        if body is not None:
            req_headers.setdefault("Content-Type", "application/xml; charset=utf-8")
        response = self.session.request(method, url, data=body.encode("utf-8") if body else None, headers=req_headers, timeout=REQUEST_TIMEOUT)
        content_length = int(response.headers.get("Content-Length") or 0)
        if content_length > MAX_BODY_BYTES or len(response.content) > MAX_BODY_BYTES:
            raise RuntimeError(f"CalDAV response too large: {max(content_length, len(response.content))} bytes")
        if response.status_code not in (*range(200, 300), 207):
            raise RuntimeError(f"CalDAV {method} {url} failed with HTTP {response.status_code}: {response.text[:500]}")
        return response

    def propfind(self, url: str, body: str, depth: str = "0") -> str:
        return self.request("PROPFIND", url, body, {"Depth": depth}).text

    def report(self, url: str, body: str, depth: str = "1") -> str:
        return self.request("REPORT", url, body, {"Depth": depth}).text

    def discover(self) -> list[str]:
        principal_xml = """<?xml version="1.0" encoding="UTF-8"?><D:propfind xmlns:D="DAV:"><D:prop><D:current-user-principal/></D:prop></D:propfind>"""
        root = parse_xml(self.propfind(self.base_url, principal_xml, "0"))
        principal = first_text(root, ".//d:current-user-principal/d:href")
        if not principal:
            raise RuntimeError("Could not discover current-user-principal")
        principal_url = urljoin(self.base_url + "/", principal)

        homes_xml = """<?xml version="1.0" encoding="UTF-8"?><D:propfind xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav"><D:prop><C:calendar-home-set/></D:prop></D:propfind>"""
        root = parse_xml(self.propfind(principal_url, homes_xml, "0"))
        homes = all_text(root, ".//c:calendar-home-set/d:href")
        if not homes:
            raise RuntimeError("Could not discover calendar-home-set")
        return homes

    def list_calendars(self, force: bool = False) -> list[Calendar]:
        if self._calendars is not None and not force:
            return self._calendars
        body = """<?xml version="1.0" encoding="UTF-8"?>
<D:propfind xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav" xmlns:CS="http://calendarserver.org/ns/" xmlns:ICAL="http://apple.com/ns/ical/">
  <D:prop>
    <D:displayname/><D:resourcetype/><CS:getctag/><ICAL:calendar-color/><D:current-user-privilege-set/><C:supported-calendar-component-set/>
  </D:prop>
</D:propfind>"""
        calendars: list[Calendar] = []
        seen: set[str] = set()
        for home in self.discover():
            root = parse_xml(self.propfind(urljoin(self.base_url + "/", home), body, "1"))
            for response in root.xpath(".//d:response", namespaces=NS):
                href = first_text(response, "./d:href")
                if not href or href in seen:
                    continue
                resourcetype = response.xpath(".//d:propstat[contains(d:status, '200')]/d:prop/d:resourcetype/c:calendar", namespaces=NS)
                if not resourcetype:
                    continue
                prop = response.xpath(".//d:propstat[contains(d:status, '200')]/d:prop", namespaces=NS)
                prop_node = prop[0] if prop else response
                name = first_text(prop_node, ".//d:displayname") or href.strip("/").split("/")[-1]
                color = first_text(prop_node, ".//ical:calendar-color")
                privileges = [etree.QName(x).localname for x in prop_node.xpath(".//d:current-user-privilege-set/d:privilege/*", namespaces=NS)]
                read_only = bool(privileges) and not any(p in {"write", "write-content"} for p in privileges)
                calendars.append(Calendar(href.strip("/").split("/")[-1], href, urljoin(self.base_url + "/", href), name, color, read_only))
                seen.add(href)
        self._calendars = calendars
        return calendars

    def calendar_by_id(self, calendar_id: str) -> Calendar:
        for calendar in self.list_calendars():
            if calendar.id == calendar_id or calendar.href == calendar_id or calendar.name == calendar_id:
                return calendar
        raise RuntimeError(f"Calendar not found: {calendar_id}")

    def get_events(self, calendar_id: str, start_date: str, end_date: str, include_cancelled: bool = False, raw: bool = False) -> dict[str, Any]:
        calendar = self.calendar_by_id(calendar_id)
        body = f"""<?xml version="1.0" encoding="UTF-8"?>
<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
  <D:prop><D:getetag/><C:calendar-data/></D:prop>
  <C:filter><C:comp-filter name="VCALENDAR"><C:comp-filter name="VEVENT"><C:time-range start="{start_date.replace('-', '')}T000000Z" end="{end_date.replace('-', '')}T235959Z"/></C:comp-filter></C:comp-filter></C:filter>
</C:calendar-query>"""
        xml = self.report(calendar.url, body, "1")
        root = parse_xml(xml)
        parsed_events: list[dict[str, Any]] = []
        raw_count = 0
        parse_failures: list[dict[str, str]] = []
        for response in root.xpath(".//d:response", namespaces=NS):
            status = " ".join(all_text(response, ".//d:status"))
            if "200" not in status:
                continue
            href = first_text(response, "./d:href")
            ics = first_text(response, ".//c:calendar-data")
            if not href or not ics:
                continue
            raw_count += 1
            etag = normalize_etag(first_text(response, ".//d:getetag"))
            event_objects = parse_ics_events(ics)
            if not event_objects:
                parse_failures.append({"href": href, "reason": "No VEVENT parsed from calendar-data"})
                continue
            overrides_by_uid: dict[str, set[str]] = {}
            for event_obj in event_objects:
                recurrence_id = event_obj.get("recurrenceId")
                if recurrence_id:
                    overrides_by_uid.setdefault(event_obj["uid"], set()).add(str(recurrence_id))
            for event_obj in event_objects:
                uid = event_obj["uid"]
                caldav_event = CalDavEvent(uid, href, urljoin(self.base_url + "/", href), etag, ics, calendar.id)
                self.cache.upsert(caldav_event)
                excluded_starts = overrides_by_uid.get(uid) if event_obj.get("rrule") and not event_obj.get("recurrenceId") else None
                for occurrence in expand_event_for_range(event_obj, start_date, end_date, excluded_starts):
                    if occurrence.get("cancelled") and not include_cancelled:
                        continue
                    occurrence.update({"href": href, "etag": etag, "calendarId": calendar.id})
                    parsed_events.append(occurrence)
        result: dict[str, Any] = {
            "events": sorted(parsed_events, key=lambda item: item.get("startTime") or item.get("startDate") or ""),
            "diagnostics": {"rawResources": raw_count, "returnedEvents": len(parsed_events), "parseFailures": parse_failures},
        }
        if raw:
            result["rawXml"] = xml
        return result

    def create_event(self, calendar_id: str, title: str, start_time: str | None = None, end_time: str | None = None,
                     start_date: str | None = None, end_date: str | None = None, is_all_day: bool = False,
                     description: str | None = None, location: str | None = None, timezone_name: str | None = None) -> dict[str, Any]:
        calendar = self.calendar_by_id(calendar_id)
        if calendar.read_only:
            raise RuntimeError(f"Calendar is read-only: {calendar.name}")
        uid = f"{uuid.uuid4()}@{SERVER_NAME}"
        dtstamp = utc_now_basic()
        lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:-//{SERVER_NAME}//EN", "BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{dtstamp}", f"SUMMARY:{escape_ics_text(title)}"]
        if is_all_day:
            if not start_date:
                raise RuntimeError("start_date is required for all-day events")
            inclusive_end = end_date or start_date
            exclusive_end = (datetime.strptime(inclusive_end, "%Y-%m-%d").date() + timedelta(days=1)).strftime("%Y%m%d")
            lines.append(f"DTSTART;VALUE=DATE:{start_date.replace('-', '')}")
            lines.append(f"DTEND;VALUE=DATE:{exclusive_end}")
        else:
            if not start_time or not end_time:
                raise RuntimeError("start_time and end_time are required for timed events")
            prefix = f";TZID={timezone_name}" if timezone_name else ""
            lines.append(f"DTSTART{prefix}:{format_dt(start_time, timezone_name)}")
            lines.append(f"DTEND{prefix}:{format_dt(end_time, timezone_name)}")
        if description:
            lines.append(f"DESCRIPTION:{escape_ics_text(description)}")
        if location:
            lines.append(f"LOCATION:{escape_ics_text(location)}")
        lines.extend(["END:VEVENT", "END:VCALENDAR"])
        ics = "\r\n".join(fold_ics_line(line) for line in lines) + "\r\n"
        href = f"{calendar.href.rstrip('/')}/{uuid.uuid4()}.ics"
        url = urljoin(self.base_url + "/", href)
        response = self.session.put(url, data=ics.encode("utf-8"), headers={"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"}, timeout=REQUEST_TIMEOUT)
        if response.status_code not in (*range(200, 300), 207):
            raise RuntimeError(f"CalDAV PUT failed with HTTP {response.status_code}: {response.text[:500]}")
        event = CalDavEvent(uid, href, url, normalize_etag(response.headers.get("ETag")), ics, calendar.id)
        self.cache.upsert(event)
        parsed = parse_ics_events(ics)[0]
        parsed.update({"href": href, "etag": event.etag, "calendarId": calendar.id})
        return {"event": parsed}

    def resolve_event(self, event_id: str, calendar_id: str | None = None, start_date: str | None = None, end_date: str | None = None) -> CalDavEvent:
        if event_id.startswith(("http://", "https://", "/")):
            href = event_id if event_id.startswith("/") else "/" + event_id.split("/", 3)[-1]
            return CalDavEvent(event_id, href, event_id if event_id.startswith("http") else urljoin(self.base_url + "/", href), None, "", calendar_id or "")
        cached = self.cache.get(event_id)
        if cached:
            return cached
        if calendar_id and start_date and end_date:
            self.get_events(calendar_id, start_date, end_date)
            cached = self.cache.get(event_id)
            if cached:
                return cached
        raise RuntimeError("Event not found in cache. Provide calendar_id/start_date/end_date so it can be resolved via CalDAV.")

    def delete_event(self, event_id: str, calendar_id: str | None = None, start_date: str | None = None, end_date: str | None = None) -> dict[str, Any]:
        event = self.resolve_event(event_id, calendar_id, start_date, end_date)
        headers: dict[str, str] = {}
        if event.etag:
            headers["If-Match"] = event.etag
        response = self.session.delete(event.url, headers=headers, timeout=REQUEST_TIMEOUT)
        if response.status_code not in (*range(200, 300), 404):
            raise RuntimeError(f"CalDAV DELETE failed with HTTP {response.status_code}: {response.text[:500]}")
        if event.uid:
            self.cache.delete(event.uid)
        return {"success": True, "status": response.status_code}

    def update_event(self, event_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        event = self.resolve_event(event_id, updates.get("calendar_id"), updates.get("start_date"), updates.get("end_date"))
        if not event.ics:
            raise RuntimeError("Cannot update direct href/URL without cached ICS. Resolve by UID with calendar_id/start_date/end_date first.")
        allowed = {
            "title", "description", "location", "start_time", "end_time", "start_date", "end_date",
            "is_all_day", "timezone", "end_timezone",
        }
        patch = {k: v for k, v in updates.items() if k in allowed}
        if not patch:
            raise RuntimeError("No update fields provided")
        new_ics = patch_ics_event(event.ics, patch)
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        if event.etag:
            headers["If-Match"] = event.etag
        response = self.session.put(event.url, data=new_ics.encode("utf-8"), headers=headers, timeout=REQUEST_TIMEOUT)
        if response.status_code not in (*range(200, 300), 207):
            raise RuntimeError(f"CalDAV PUT failed with HTTP {response.status_code}: {response.text[:500]}")
        updated = CalDavEvent(event.uid, event.href, event.url, normalize_etag(response.headers.get("ETag")) or event.etag, new_ics, event.calendar_id)
        self.cache.upsert(updated)
        parsed = parse_ics_events(new_ics)
        payload = parsed[0] if parsed else {"uid": event.uid}
        payload.update({"href": event.href, "etag": updated.etag, "calendarId": event.calendar_id})
        return {"event": payload}


def credentials() -> tuple[str, str]:
    username = os.environ.get("ICLOUD_USERNAME")
    password = os.environ.get("ICLOUD_PASSWORD")
    if not username or not password:
        raise RuntimeError("Set ICLOUD_USERNAME and ICLOUD_PASSWORD")
    return username, password


def make_client() -> CalDavClient:
    username, password = credentials()
    db_path = Path(os.environ.get("ICLOUD_CALDAV_CACHE", str(DEFAULT_DB)))
    return CalDavClient(username, password, Cache(db_path))


TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_calendars",
        "description": "List calendars from the connected iCloud account.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_events",
        "description": "Get events from a calendar date range. Returns diagnostics so missing events are visible.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "calendar_id": {"type": "string"},
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
                "include_cancelled": {"type": "boolean"},
                "raw": {"type": "boolean"},
            },
            "required": ["calendar_id", "start_date", "end_date"],
        },
    },
    {
        "name": "create_event",
        "description": "Create a calendar event.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "calendar_id": {"type": "string"},
                "title": {"type": "string"},
                "start_time": {"type": "string"},
                "end_time": {"type": "string"},
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
                "is_all_day": {"type": "boolean"},
                "description": {"type": "string"},
                "location": {"type": "string"},
                "timezone": {"type": "string"},
            },
            "required": ["calendar_id", "title"],
        },
    },
    {
        "name": "delete_event",
        "description": "Delete by UID, href, or URL. If UID is not cached, pass calendar_id/start_date/end_date to resolve it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "calendar_id": {"type": "string"},
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
            },
            "required": ["event_id"],
        },
    },
    {
        "name": "update_event",
        "description": "Update a cached event by UID. If UID is not cached, pass calendar_id/start_date/end_date to resolve it first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "calendar_id": {"type": "string"},
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "location": {"type": "string"},
                "start_time": {"type": "string"},
                "end_time": {"type": "string"},
                "is_all_day": {"type": "boolean"},
                "timezone": {"type": "string"},
                "end_timezone": {"type": "string"},
            },
            "required": ["event_id"],
        },
    },
]


def tool_result(payload: Any, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": is_error}


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    client = make_client()
    if name == "list_calendars":
        calendars = [
            {"id": c.id, "name": c.name, "href": c.href, "color": c.color, "readOnly": c.read_only}
            for c in client.list_calendars(force=True)
        ]
        return tool_result({"calendars": calendars})
    if name == "get_events":
        return tool_result(client.get_events(args["calendar_id"], args["start_date"], args["end_date"], bool(args.get("include_cancelled")), bool(args.get("raw"))))
    if name == "create_event":
        return tool_result(client.create_event(
            args["calendar_id"],
            args["title"],
            args.get("start_time"),
            args.get("end_time"),
            args.get("start_date"),
            args.get("end_date"),
            bool(args.get("is_all_day")),
            args.get("description"),
            args.get("location"),
            args.get("timezone"),
        ))
    if name == "delete_event":
        return tool_result(client.delete_event(args["event_id"], args.get("calendar_id"), args.get("start_date"), args.get("end_date")))
    if name == "update_event":
        event_id = args["event_id"]
        updates = {k: v for k, v in args.items() if k != "event_id"}
        return tool_result(client.update_event(event_id, updates))
    raise RuntimeError(f"Unknown tool: {name}")


def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    try:
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }
        if method == "notifications/initialized":
            return None
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            params = message.get("params") or {}
            result = call_tool(params.get("name"), params.get("arguments") or {})
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        if request_id is not None:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        return None
    except Exception as exc:
        eprint(f"{type(exc).__name__}: {exc}")
        if request_id is None:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "result": tool_result({"error": str(exc), "type": type(exc).__name__}, True)}


def main() -> None:
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
            response = handle(message)
            if response is not None:
                print(json.dumps(response, ensure_ascii=False), flush=True)
        except Exception as exc:
            eprint(f"Invalid JSON-RPC input: {exc}")


if __name__ == "__main__":
    main()
