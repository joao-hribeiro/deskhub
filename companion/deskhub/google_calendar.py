"""Google Calendar API (OAuth2) client with per-event color support."""
import base64
import datetime as dt
import hashlib
import http.server
import json
import secrets
import threading
import time
import urllib.parse
import webbrowser

import httpx

from .text import ascii_fold

GOOGLE_KEYRING_SERVICE = "deskhub-google-cal"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_CAL_BASE = "https://www.googleapis.com/calendar/v3"
GOOGLE_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"

_colors_cache: dict[str, dict[str, str]] = {}


def get_google_creds(account: str) -> dict | None:
    import keyring
    raw = keyring.get_password(GOOGLE_KEYRING_SERVICE, account)
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def save_google_creds(account: str, creds: dict) -> None:
    import keyring
    keyring.set_password(GOOGLE_KEYRING_SERVICE, account, json.dumps(creds))


def delete_google_creds(account: str) -> None:
    import keyring
    try:
        keyring.delete_password(GOOGLE_KEYRING_SERVICE, account)
    except keyring.errors.PasswordDeleteError:
        pass


def _pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _oauth_callback_server(expected_state: str):
    """Spin up a one-shot loopback HTTP server to capture the OAuth2 auth code."""
    result = {"code": None, "error": None}
    done = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            state = (qs.get("state") or [""])[0]
            if state != expected_state:
                result["error"] = "state_mismatch"
            elif "error" in qs:
                result["error"] = qs["error"][0]
            elif "code" in qs:
                result["code"] = qs["code"][0]
            else:
                result["error"] = "missing_code"

            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            ok = result["code"] is not None
            body = (
                "<h2>DeskHub conectado ao Google Agenda!</h2><p>Você já pode fechar esta aba.</p>"
                if ok else f"<h2>Erro na autenticação: {result['error']}</h2>"
            )
            self.wfile.write(body.encode("utf-8"))
            done.set()

        def log_message(self, format, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 1.0
    port = server.server_address[1]
    return server, port, result, done


def authorize_google(client_id: str, client_secret: str, timeout: int = 180) -> tuple[str, dict]:
    """Run interactive OAuth2 Desktop flow in the browser. Returns (account_email, creds)."""
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(16)
    server, port, result, done = _oauth_callback_server(state)
    redirect_uri = f"http://127.0.0.1:{port}/callback"

    params = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": GOOGLE_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    })
    auth_url = f"{GOOGLE_AUTH_URL}?{params}"

    def serve():
        deadline = time.monotonic() + timeout
        while not done.is_set() and time.monotonic() < deadline:
            server.handle_request()
        server.server_close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    webbrowser.open(auth_url)

    if not done.wait(timeout):
        raise RuntimeError("Tempo esgotado aguardando autorização no navegador.")
    if result["error"] or not result["code"]:
        raise RuntimeError(f"Autorização recusada: {result['error']}")

    r = httpx.post(GOOGLE_TOKEN_URL, data={
        "code": result["code"],
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
        "code_verifier": verifier,
    }, timeout=20)
    r.raise_for_status()
    tok = r.json()
    if "refresh_token" not in tok:
        raise RuntimeError("Google não retornou refresh_token. Tente remover o acesso e autorizar novamente.")

    creds = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": tok["refresh_token"],
        "access_token": tok["access_token"],
        "expires_at": int(time.time()) + int(tok.get("expires_in", 3600)),
    }

    # Resolve primary calendar ID (user's Google email) to key the credential store.
    cal_r = httpx.get(
        f"{GOOGLE_CAL_BASE}/calendars/primary",
        headers={"Authorization": f"Bearer {creds['access_token']}"},
        timeout=20,
    )
    cal_r.raise_for_status()
    account = cal_r.json().get("id") or "google-primary"
    return account, creds


def list_google_calendars(creds: dict) -> list[dict]:
    """Return user's Google calendars [{id, summary, primary, backgroundColor}]. Blocking."""
    r = httpx.get(
        f"{GOOGLE_CAL_BASE}/users/me/calendarList",
        headers={"Authorization": f"Bearer {creds['access_token']}"},
        timeout=20,
    )
    r.raise_for_status()
    return r.json().get("items", [])


async def _ensure_access_token(client: httpx.AsyncClient, account: str, creds: dict,
                               persist: bool = True) -> str:
    if creds.get("access_token") and time.time() < float(creds.get("expires_at", 0)) - 60:
        return creds["access_token"]
    r = await client.post(GOOGLE_TOKEN_URL, data={
        "client_id": creds["client_id"],
        "client_secret": creds["client_secret"],
        "refresh_token": creds["refresh_token"],
        "grant_type": "refresh_token",
    })
    r.raise_for_status()
    tok = r.json()
    creds["access_token"] = tok["access_token"]
    creds["expires_at"] = int(time.time()) + int(tok.get("expires_in", 3600))
    if tok.get("refresh_token"):
        creds["refresh_token"] = tok["refresh_token"]
    if persist:
        save_google_creds(account, creds)
    return creds["access_token"]


def _parse_google_dt(obj: dict) -> tuple[int, bool]:
    """Parse Google Calendar start/end object ({dateTime} or {date}) to (epoch, all_day)."""
    if "dateTime" in obj:
        parsed = dt.datetime.fromisoformat(obj["dateTime"])
        if parsed.tzinfo is None:
            parsed = parsed.astimezone()
        return int(parsed.timestamp()), False
    d = dt.date.fromisoformat(obj["date"])
    midnight = dt.datetime.combine(d, dt.time.min).astimezone()
    return int(midnight.timestamp()), True


async def _get_event_colors(client: httpx.AsyncClient, account: str, token: str) -> dict[str, str]:
    if account in _colors_cache:
        return _colors_cache[account]
    r = await client.get(
        f"{GOOGLE_CAL_BASE}/colors",
        headers={"Authorization": f"Bearer {token}"},
    )
    r.raise_for_status()
    ev_colors = r.json().get("event", {})
    mapping = {
        str(cid): str(info["background"]).lower()
        for cid, info in ev_colors.items()
        if isinstance(info, dict) and info.get("background")
    }
    _colors_cache[account] = mapping
    return mapping


async def fetch_google_events(
    client: httpx.AsyncClient,
    feed: dict,
    start: dt.datetime,
    stop: dt.datetime,
    now: dt.datetime,
    creds: dict | None = None,
) -> list[dict]:
    """Fetch upcoming events from Google Calendar API with per-event colors."""
    account = (feed.get("account") or "").strip()
    if not account:
        raise RuntimeError("missing 'account' in google_api feed")
    persist = creds is None
    if creds is None:
        creds = get_google_creds(account)
    if not creds:
        raise RuntimeError(
            f"no Google OAuth credentials stored for {account!r}; run: uv run deskhub-calendars"
        )

    token = await _ensure_access_token(client, account, creds, persist=persist)
    headers = {"Authorization": f"Bearer {token}"}
    event_colors = await _get_event_colors(client, account, token)

    # Resolve calendar list to get per-calendar backgroundColor and display names
    cal_r = await client.get(f"{GOOGLE_CAL_BASE}/users/me/calendarList", headers=headers)
    cal_r.raise_for_status()
    cal_items = cal_r.json().get("items", [])

    wanted = [str(c).strip() for c in (feed.get("calendars") or []) if str(c).strip()]
    if not wanted:
        selected = [c for c in cal_items if c.get("primary")] or cal_items[:1]
    else:
        wanted_cf = {w.casefold() for w in wanted}
        selected = [
            c for c in cal_items
            if (c.get("id") or "").casefold() in wanted_cf
            or (c.get("summary") or "").casefold() in wanted_cf
            or ("primary" in wanted_cf and c.get("primary"))
        ]

    fallback_color = feed.get("color", "#4285f4")
    events: list[dict] = []
    time_min = start.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    time_max = stop.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")

    for cal_info in selected:
        cal_id = cal_info["id"]
        cal_name = feed.get("name") or cal_info.get("summary") or "Google"
        if len(selected) > 1 and cal_info.get("summary"):
            cal_name = cal_info["summary"]
        cal_bg = cal_info.get("backgroundColor") or fallback_color

        ev_r = await client.get(
            f"{GOOGLE_CAL_BASE}/calendars/{urllib.parse.quote(cal_id, safe='')}/events",
            headers=headers,
            params={
                "timeMin": time_min,
                "timeMax": time_max,
                "singleEvents": "true",
                "orderBy": "startTime",
                "maxResults": "100",
            },
        )
        ev_r.raise_for_status()
        for item in ev_r.json().get("items", []):
            if item.get("status") == "cancelled":
                continue
            start_obj = item.get("start") or {}
            end_obj = item.get("end") or {}
            if not start_obj:
                continue
            s, all_day = _parse_google_dt(start_obj)
            if end_obj:
                e, _ = _parse_google_dt(end_obj)
            else:
                e = s + (86400 if all_day else 3600)
            if e <= s:
                e = s + (86400 if all_day else 3600)
            if e <= now.timestamp():
                continue

            cid = str(item.get("colorId") or "")
            color = event_colors.get(cid) or cal_bg

            events.append({
                "title": ascii_fold(str(item.get("summary") or "(no title)"), 78),
                "loc": ascii_fold(str(item.get("location") or ""), 62),
                "cal": ascii_fold(cal_name, 30),
                "start": s,
                "end": e,
                "all_day": all_day,
                "color": color,
                "url": str(item.get("htmlLink") or ""),
            })

    return events
