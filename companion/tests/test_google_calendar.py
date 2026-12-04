"""Tests for Google Calendar API integration and ICS fallback.

    uv run python tests/test_google_calendar.py
"""
import asyncio
import datetime as dt
import pathlib
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

from deskhub import calendar_feed as cf  # noqa: E402
from deskhub import google_calendar as gc  # noqa: E402


def _mock_transport(token_calls: list):
    now = dt.datetime.now().astimezone()
    start_iso = (now + dt.timedelta(hours=1)).isoformat()
    end_iso = (now + dt.timedelta(hours=2)).isoformat()
    past_start = (now - dt.timedelta(hours=4)).isoformat()
    past_end = (now - dt.timedelta(hours=3)).isoformat()
    tomorrow = (now + dt.timedelta(days=1)).date().isoformat()
    after = (now + dt.timedelta(days=2)).date().isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == gc.GOOGLE_TOKEN_URL:
            token_calls.append(1)
            return httpx.Response(200, json={
                "access_token": "fresh-token",
                "expires_in": 3600,
            })
        if url == f"{gc.GOOGLE_CAL_BASE}/colors":
            return httpx.Response(200, json={
                "event": {
                    "1": {"background": "#a4bdfc"},
                    "11": {"background": "#dc2127"},
                }
            })
        if url == f"{gc.GOOGLE_CAL_BASE}/users/me/calendarList":
            return httpx.Response(200, json={
                "items": [
                    {"id": "user@gmail.com", "summary": "Pessoal", "primary": True,
                     "backgroundColor": "#4285f4"},
                ]
            })
        if "/events" in url:
            return httpx.Response(200, json={
                "items": [
                    {
                        "summary": "Reunião Colorida",
                        "location": "Sala 1",
                        "colorId": "11",
                        "htmlLink": "https://www.google.com/calendar/event?eid=abc123",
                        "start": {"dateTime": start_iso},
                        "end": {"dateTime": end_iso},
                    },
                    {
                        "summary": "Sem cor individual",
                        "start": {"date": tomorrow},
                        "end": {"date": after},
                    },
                    {
                        "summary": "Cancelado",
                        "status": "cancelled",
                        "start": {"dateTime": start_iso},
                        "end": {"dateTime": end_iso},
                    },
                    {
                        "summary": "Passado",
                        "start": {"dateTime": past_start},
                        "end": {"dateTime": past_end},
                    },
                ]
            })
        return httpx.Response(404)

    return httpx.MockTransport(handler)


async def run_tests():
    gc._colors_cache.clear()
    token_calls = []
    now = dt.datetime.now().astimezone()
    start = now - dt.timedelta(days=1)
    stop = now + dt.timedelta(days=7)

    creds = {
        "client_id": "cid",
        "client_secret": "csec",
        "refresh_token": "rtok",
        "access_token": "expired-token",
        "expires_at": int(time.time()) - 10,
    }
    feed = {
        "type": "google_api",
        "name": "Google",
        "account": "user@gmail.com",
        "calendars": ["primary"],
        "color": "#4285f4",
    }

    async with httpx.AsyncClient(transport=_mock_transport(token_calls)) as client:
        events = await gc.fetch_google_events(client, feed, start, stop, now, creds=creds)

    assert len(token_calls) == 1, f"expected 1 token refresh, got {len(token_calls)}"
    assert creds["access_token"] == "fresh-token"
    assert len(events) == 2, f"expected 2 active events, got {len(events)}: {events}"

    ev_colored = next(e for e in events if "Colorida" in e["title"])
    assert ev_colored["color"] == "#dc2127", f"expected #dc2127, got {ev_colored['color']}"
    assert ev_colored["url"] == "https://www.google.com/calendar/event?eid=abc123"
    assert not ev_colored["all_day"]
    assert ev_colored["loc"] == "Sala 1"

    ev_default = next(e for e in events if "Sem cor" in e["title"])
    assert ev_default["color"] == "#4285f4", f"expected #4285f4, got {ev_default['color']}"
    assert ev_default["all_day"]

    # Test ICS fallback when google_api fails (e.g. missing credentials in keyring)
    ics_start = (now + dt.timedelta(hours=2)).astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    ics_end = (now + dt.timedelta(hours=3)).astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    ics_body = "\r\n".join([
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "BEGIN:VEVENT",
        "UID:fallback-1@test",
        "SUMMARY:Evento ICS Fallback",
        f"DTSTART:{ics_start}",
        f"DTEND:{ics_end}",
        "END:VEVENT",
        "END:VCALENDAR",
    ])
    with tempfile.NamedTemporaryFile("w", suffix=".ics", delete=False, encoding="utf-8", newline="") as f:
        f.write(ics_body)
        ics_path = f.name
    try:
        fb_feed = {
            "type": "google_api",
            "name": "Google",
            "account": "nonexistent-test-account@example.com",
            "url": ics_path,
            "color": "#00aa88",
        }
        fb_events = await cf.fetch_events([fb_feed], 7)
        assert len(fb_events) == 1, f"expected 1 fallback event, got {fb_events}"
        assert fb_events[0]["title"] == "Evento ICS Fallback"
        assert fb_events[0]["color"] == "#00aa88"
    finally:
        pathlib.Path(ics_path).unlink(missing_ok=True)

    print("OK")


if __name__ == "__main__":
    asyncio.run(run_tests())
