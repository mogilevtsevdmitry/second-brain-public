import base64
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from .credentials import mail_credentials
from .mail_sources import store_object
from .remote_sources import ReadOnlyHTTP, SourceError, record, save

DAV = "{DAV:}"
CAL = "{urn:ietf:params:xml:ns:caldav}"


def event_timestamp(value):
    # CalDAV DTSTAMP/LAST-MODIFIED are basic-format UTC dates; browsers need ISO.
    try:
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).isoformat()
    except ValueError:
        return "1970-01-01T00:00:00+00:00"


def same_origin_path(client, href):
    url = urllib.parse.urlsplit(urllib.parse.urljoin(client.base + "/", href))
    origin = urllib.parse.urlsplit(client.base)
    if (url.scheme, url.netloc) != (origin.scheme, origin.netloc):
        raise SourceError("unsafe_calendar_url")
    return url.path + ("?" + url.query if url.query else "")


def propfind(client, path, body, depth="0"):
    raw, _ = client.request(
        path, "PROPFIND", body.encode(), {"Content-Type": "application/xml; charset=utf-8", "Depth": depth}
    )
    return ET.fromstring(raw)


def parse_events(ics):
    lines = []
    for line in ics.replace("\r\n", "\n").splitlines():
        if line.startswith((" ", "\t")) and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    current = None
    for line in lines:
        if line == "BEGIN:VEVENT":
            current = {}
            continue
        if line == "END:VEVENT":
            if current and current.get("UID"):
                yield current
            current = None
            continue
        if current is not None and ":" in line:
            key, value = line.split(":", 1)
            name = key.split(";", 1)[0]
            current.setdefault(name, []).append(
                (key, value.replace("\\n", "\n").replace("\\,", ",").replace("\\;", ";"))
            )


def import_calendar(settings, progress):
    cfg = settings.connections["calendar"]
    login, password = mail_credentials(cfg)
    if not login or not password:
        raise SourceError("authentication_required")
    auth = base64.b64encode((login + ":" + password).encode()).decode()
    client = ReadOnlyHTTP(cfg.get("base_url", "https://caldav.yandex.ru"), {"Authorization": "Basic " + auth})
    root = propfind(
        client, "/", '<d:propfind xmlns:d="DAV:"><d:prop><d:current-user-principal/></d:prop></d:propfind>'
    )
    principal = root.find(".//" + DAV + "current-user-principal/" + DAV + "href")
    if principal is None or not principal.text:
        raise SourceError("calendar_discovery_failed")
    root = propfind(
        client,
        same_origin_path(client, principal.text),
        '<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><c:calendar-home-set/></d:prop></d:propfind>',
    )
    home = root.find(".//" + CAL + "calendar-home-set/" + DAV + "href")
    if home is None or not home.text:
        raise SourceError("calendar_discovery_failed")
    root = propfind(
        client,
        same_origin_path(client, home.text),
        '<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/><d:displayname/></d:prop></d:propfind>',
        "1",
    )
    totals = {"scanned": 0, "imported": 0, "unchanged": 0, "errors": 0, "skipped": 0, "deferred": 0}
    for response in root.findall(DAV + "response"):
        if response.find(".//" + CAL + "calendar") is None:
            continue
        href = response.findtext(DAV + "href")
        name = response.findtext(".//" + DAV + "displayname") or "Календарь"
        if not href:
            continue
        body = """<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
          <d:prop><d:getetag/><c:calendar-data/></d:prop>
          <c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT"/></c:comp-filter></c:filter>
        </c:calendar-query>"""
        raw, _ = client.request(
            same_origin_path(client, href),
            "REPORT",
            body.encode(),
            {"Content-Type": "application/xml; charset=utf-8", "Depth": "1"},
        )
        for entry in ET.fromstring(raw).findall(DAV + "response"):
            ics = entry.findtext(".//" + CAL + "calendar-data")
            location = entry.findtext(DAV + "href")
            if not ics or not location:
                continue
            original = store_object(settings, ics.encode(), "calendar", ".ics")
            for event in parse_events(ics):

                def first(key, event=event):
                    return event.get(key, [("", "")])[0][1]

                text = "\n".join(key + ": " + value for pairs in event.values() for key, value in pairs)
                rec = record(
                    "calendar",
                    href + ":" + first("UID") + ":" + first("RECURRENCE-ID"),
                    first("SUMMARY") or "Событие",
                    name,
                    client.base + same_origin_path(client, location),
                    event_timestamp(first("LAST-MODIFIED") or first("DTSTAMP")),
                    [{"role": "event", "text": text}],
                    "event",
                )
                rec["ics_object"] = original
                save(settings, [rec], totals, progress)
    return totals
