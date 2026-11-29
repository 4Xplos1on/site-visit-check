"""Customer conversations from Gmail and WhatsApp Business, for the customer info.

Before the house call the company and the customer have already written to each other. These two connectors
fetch those conversations so `stt_relay.import_facts` can file what matters for the visit.

STATUS (29 Nov 2026): written against the documented APIs and NOT yet run against a live account: the team
had no Google Workspace or WhatsApp Business credentials at the hackathon. What is tested
(reonic/tests/test_connectors.py) is everything that does not need the network: reading a Gmail message of
the documented shape, taking a WhatsApp webhook delivery, the webhook's signature check and handshake, and
finding the customer's address and number in the customer info. The first run with real credentials is still
to do, and may need fixes.

Gmail (https://developers.google.com/gmail/api/reference/rest): read-only.
    GMAIL_SERVICE_ACCOUNT_FILE  a service account key with domain-wide delegation for the scope
                                https://www.googleapis.com/auth/gmail.readonly (the company's Workspace admin grants it)
    GMAIL_USER                  the mailbox to read, e.g. office@company.example
    or GMAIL_ACCESS_TOKEN       an OAuth access token for that mailbox (for a first test)

WhatsApp Business Platform, Cloud API (https://developers.facebook.com/docs/whatsapp/cloud-api/webhooks):
messages arrive on a webhook from the moment the company's business number is connected; nothing older.
    WHATSAPP_VERIFY_TOKEN       the string entered in Meta's webhook setup (the GET handshake)
    WHATSAPP_APP_SECRET         the Meta app's secret; every delivery is checked against X-Hub-Signature-256
    WHATSAPP_STORE              optional path of a JSON file to keep received messages across restarts
A personal WhatsApp account has no official interface; for those the app's paste-in stays.

No key, token or message is logged.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# A phone number is written with a leading + or 0 (so a year or an invoice number such as 2023-0312 is not one).
_PHONE = re.compile(r"(?<![\w.+])(?:\+|0)\d[\d ()/.-]{6,}\d")


def contacts(note: str) -> tuple[list[str], list[str]]:
    """The customer's email addresses and phone numbers (digits only) written in the customer info."""
    text = str(note or "")
    emails = sorted({m.group(0).lower() for m in _EMAIL.finditer(text)})
    phones = sorted({digits for m in _PHONE.finditer(text) if 8 <= len(digits := re.sub(r"\D", "", m.group(0))) <= 15})
    return emails, phones


# ---- Gmail ---------------------------------------------------------------------------------------------

def gmail_configured() -> bool:
    return bool(os.environ.get("GMAIL_ACCESS_TOKEN") or (os.environ.get("GMAIL_SERVICE_ACCOUNT_FILE") and os.environ.get("GMAIL_USER")))


def _gmail_token() -> str:
    direct = os.environ.get("GMAIL_ACCESS_TOKEN")
    if direct:
        return direct
    from google.auth.transport.requests import Request  # type: ignore
    from google.oauth2 import service_account  # type: ignore

    creds = service_account.Credentials.from_service_account_file(
        os.environ["GMAIL_SERVICE_ACCOUNT_FILE"], scopes=[GMAIL_SCOPE], subject=os.environ["GMAIL_USER"]
    )
    creds.refresh(Request())
    return str(creds.token)


def _http_json(url: str, token: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _b64url(data: str) -> str:
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return ""


def gmail_message_text(message: dict) -> dict:
    """{"date", "from", "subject", "body"} of one message as `users.messages.get?format=full` returns it.
    The body is the first text/plain part; an HTML-only message has its tags stripped."""
    payload = message.get("payload") or {}
    headers = {str(h.get("name") or "").lower(): str(h.get("value") or "") for h in payload.get("headers") or []}

    def parts(node: dict):
        yield node
        for child in node.get("parts") or []:
            yield from parts(child)

    plain, html = "", ""
    for part in parts(payload):
        data = (part.get("body") or {}).get("data")
        if not data:
            continue
        if part.get("mimeType") == "text/plain" and not plain:
            plain = _b64url(data)
        elif part.get("mimeType") == "text/html" and not html:
            html = re.sub(r"<[^>]+>", " ", _b64url(data))
    body = " ".join((plain or html or str(message.get("snippet") or "")).split())
    return {"date": headers.get("date", ""), "from": headers.get("from", ""), "subject": headers.get("subject", ""), "body": body[:4000]}


def gmail_conversation(customer_email: str, max_messages: int = 30, fetch: Optional[Callable[[str, str], dict]] = None) -> str:
    """Every message to or from the customer's address, oldest first, as one text. `fetch` is the HTTP GET
    (replaced in tests)."""
    fetch = fetch or _http_json
    token = _gmail_token() if fetch is _http_json else "test"
    user = urllib.parse.quote(os.environ.get("GMAIL_USER") or "me")
    query = urllib.parse.urlencode({"q": f"from:{customer_email} OR to:{customer_email}", "maxResults": max_messages})
    listed = fetch(f"{GMAIL_API}{user}/messages?{query}", token)
    out = []
    for ref in reversed(listed.get("messages") or []):
        got = gmail_message_text(fetch(f"{GMAIL_API}{user}/messages/{ref.get('id')}?format=full", token))
        out.append(f"From: {got['from']}\nDate: {got['date']}\nSubject: {got['subject']}\n{got['body']}")
    return "\n\n".join(out)


# ---- WhatsApp Business Platform (Cloud API webhook) -------------------------------------------------------

_WA_LOCK = threading.Lock()
_WA: dict[str, list[dict]] = {}     # the customer's number (digits) -> [{"t": unix seconds, "from": "customer"|"company", "text"}]


def whatsapp_configured() -> bool:
    return bool(os.environ.get("WHATSAPP_VERIFY_TOKEN") and os.environ.get("WHATSAPP_APP_SECRET"))


def whatsapp_handshake(params: dict) -> Optional[str]:
    """Meta's webhook verification: returns the challenge to send back, or None to refuse."""
    token = os.environ.get("WHATSAPP_VERIFY_TOKEN") or ""
    if token and params.get("hub.mode") == "subscribe" and hmac.compare_digest(str(params.get("hub.verify_token") or ""), token):
        return str(params.get("hub.challenge") or "")
    return None


def whatsapp_signature_ok(body: bytes, header: str) -> bool:
    """Every delivery is signed: X-Hub-Signature-256: sha256=<HMAC of the raw body with the app secret>."""
    secret = os.environ.get("WHATSAPP_APP_SECRET") or ""
    if not secret or not header.startswith("sha256="):
        return False
    wanted = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header[7:], wanted)


def whatsapp_take(payload: dict) -> int:
    """Keeps the text messages of one webhook delivery; returns how many. Messages the customer sent are
    under `messages`; the company's own, when the number is used with the Business app as well, under
    `message_echoes`."""
    taken = 0
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            for key, who in (("messages", "customer"), ("message_echoes", "company")):
                for message in value.get(key) or []:
                    text = ((message.get("text") or {}).get("body") or "").strip()
                    number = re.sub(r"\D", "", str(message.get("from" if who == "customer" else "to") or ""))
                    if not text or not number:
                        continue
                    with _WA_LOCK:
                        _WA.setdefault(number, []).append({"t": int(message.get("timestamp") or time.time()), "from": who, "text": text[:2000]})
                    taken += 1
    if taken:
        _whatsapp_save()
    return taken


def whatsapp_conversation(phone: str) -> str:
    """The stored messages with one number, oldest first, as one text. Numbers match on their last 9 digits,
    so +49 170 1234567 and 0170 1234567 are the same customer."""
    tail = re.sub(r"\D", "", phone)[-9:]
    with _WA_LOCK:
        rows = [m for number, messages in _WA.items() if tail and number.endswith(tail) for m in messages]
    rows.sort(key=lambda m: m["t"])
    return "\n".join(f"[{time.strftime('%d/%m/%Y, %H:%M', time.gmtime(m['t']))}] {'Customer' if m['from'] == 'customer' else 'Office'}: {m['text']}" for m in rows)


def _whatsapp_save() -> None:
    path = os.environ.get("WHATSAPP_STORE")
    if not path:
        return
    with _WA_LOCK:
        data = json.dumps(_WA)
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(data)
    except OSError:
        pass


def whatsapp_load() -> None:
    path = os.environ.get("WHATSAPP_STORE")
    if not path or not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as handle:
            stored = json.load(handle)
        with _WA_LOCK:
            _WA.update({str(k): list(v) for k, v in stored.items()})
    except (OSError, ValueError):
        pass


# ---- Both, for one customer ----------------------------------------------------------------------------

def conversations(note: str) -> dict[str, Any]:
    """What can be fetched for the customer in this customer info:
    {"configured": {"gmail", "whatsapp"}, "contacts": {"emails", "phones"}, "texts": {"Email": ..., "WhatsApp": ...}, "errors": {...}}"""
    emails, phones = contacts(note)
    out: dict[str, Any] = {
        "configured": {"gmail": gmail_configured(), "whatsapp": whatsapp_configured()},
        "contacts": {"emails": emails, "phones": phones},
        "texts": {},
        "errors": {},
    }
    if out["configured"]["gmail"] and emails:
        try:
            text = "\n\n".join(filter(None, (gmail_conversation(address) for address in emails[:3])))
            if text:
                out["texts"]["Email"] = text
        except Exception as exc:  # noqa: BLE001
            out["errors"]["gmail"] = type(exc).__name__
    if out["configured"]["whatsapp"] and phones:
        text = "\n".join(filter(None, (whatsapp_conversation(number) for number in phones[:3])))
        if text:
            out["texts"]["WhatsApp"] = text
    return out
