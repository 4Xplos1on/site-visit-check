"""Speech to text for the native app, through Gemini on the team's Google access.

A small separate service so the engine never has to restart for it:
    python -m reonic.stt_relay --port 8770 --engine-url http://127.0.0.1:8766
    POST /transcribe  {"session_id": "<visit>", "audio_base64": "<16 kHz mono WAV>", "context": "<last words, optional>", "consent": true}
    Header: X-Visit-Token: <visit token bound on the engine>
    ->   {"text": "...", "speaker": "installer"|"customer"|null, "voice_score": 0.71|null, "path": "live"|"request", "seconds": 1.2}
    POST /assist      {"session_id", "text": "<latest spoken line>", "context", "threads": [{"id", "title"}], "consent": true}
    ->   {"need": false} or {"need": true, "kind": "question"|"claim"|"info", "thread", "thread_title", "verdict", "answer", "sources"}
    POST /speak       {"session_id", "text"}  ->  raw 16 kHz 16-bit mono PCM, streamed while Gradium generates it
    POST /settled     {"session_id", "conflicts": [{"id", "text", "raised"}], "lines": [{"t", "speaker", "text"}], "consent": true}
    ->   {"results": [{"id", "settled": true|false, "how": "<the agreed version>"}]}
    POST /agent       {"session_id", "text": "<what the rep said after 'hey agent'>", "history": [{"role", "text", "ago"}],
                       "context": {"company", "client", "checklist", "said", "lookups"}, "consent": true}
    ->   {"say": "<spoken, short>", "text": "<for the screen>", "searched": "<web query or null>", "sources": [...]}
    POST /import      {"session_id", "source": "WhatsApp"|"Email", "text": "<the chat or the email thread>", "client_context_md"}
    ->   {"facts": [{"field": "House", "text": "..."}], "summary": "..."}   (customer info from messages before the visit)
    POST /suggest     {"session_id", "context": {"said", "photos", "client", "company", "checklist"}, "already": [...], "consent": true}
    ->   {"suggestions": [{"title": "Measure the cellar stairs", "why": "...", "from": "said"|"photo"|"info"}]}
    POST /sync        {"session_id", "client_context_md"}  ->  what the Gmail and WhatsApp Business connectors fetch for
                       this customer, as facts (reonic/connectors.py; {"configured": {"gmail": false, "whatsapp": false}} until
                       the company's credentials are set)
    GET|POST /whatsapp-webhook   Meta's webhook for the company's WhatsApp Business number (verify token, signed deliveries)
    POST /own         {"session_id", "lines": [{"id", "title"}], "data_url": "<JPEG>"}  (the rep's own checklist lines)
    ->   {"id": "<the line this photo fulfils, or empty>", "shows": "<what the photo shows>"}
    Every route needs the visit's token; /transcribe, /assist and /settled also need the recording consent.

Security (C9 / M-0506 / M-0520):
  - Recording consent (`consent: true`) is required on every call.
  - Deny-by-default visit token gate: unless SITEGATE_REQUIRE_TOKEN is explicitly disabled ("0"/"false"/"off"),
    every POST must supply a valid `session_id` + `X-Visit-Token` (or `Authorization: Bearer ...`) verified
    against the running engine (`GET {engine_url}/api/session?id=<session_id>`). Fail closed -> HTTP 403.
  - Audio is never stored on disk and never logged.

Order of every call: consent flag, visit token and stored consent, audio size, the silence gate, then the
words (Gemini) and who spoke (a speaker-recognition model) side by side. A piece with no speech in it never
reaches either model and comes back as empty text: tested 29 Nov, half a second of digital silence came back
from the model as invented sentences ("Hey.", "Can I get a taxi to the airport, please?"), and such text
would enter the visit's transcript as evidence.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import math
import os
import re
import sys
import threading
import time
import wave
from array import array
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

_CLIENT = None
_CLIENT_LOCK = threading.Lock()

DEFAULT_ENGINE_URL = os.environ.get("REONIC_ENGINE_URL", "http://127.0.0.1:8766").rstrip("/")
MAX_JSON_BYTES = 4 * 1024 * 1024  # 4 MB JSON cap around MAX_WAV_BYTES base64


def _require_token_enabled() -> bool:
    """Deny-by-default token gate matching reonic.demo_server (M-0415 / M-0520)."""
    raw = str(os.environ.get("SITEGATE_REQUIRE_TOKEN", "1") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _extract_request_token(headers: Any) -> str:
    tok = (headers.get("X-Visit-Token") or "").strip() if headers else ""
    if not tok and headers:
        auth = (headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
    return tok


def verify_visit_session_and_consent(engine_url: str, session_id: str, token: str, timeout: float = 3.0) -> tuple[bool, str]:
    """Verify (session_id, X-Visit-Token) AND active stored consent_audio against the engine.

    Fails closed on any non-200, invalid JSON, mismatched session_id, revoked consent_audio, or network error.
    Returns (ok, error_code) where error_code is '' on success or 'visit_token_required' / 'consent_required'.
    """
    sid = str(session_id or "").strip()
    tok = str(token or "").strip()
    if not sid or (_require_token_enabled() and not tok):
        return False, "visit_token_required"
    base = str(engine_url or "").rstrip("/")
    if not base:
        return False, "visit_token_required"
    url = f"{base}/api/session?id={urllib.parse.quote(sid)}"
    hdrs = {"X-Visit-Token": tok} if tok else {}
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if int(resp.status) != 200:
                return False, "visit_token_required"
            doc = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:
            pass
        return False, "visit_token_required"
    except Exception:
        return False, "visit_token_required"
    if not isinstance(doc, dict) or doc.get("session_id") != sid:
        return False, "visit_token_required"
    vm = doc.get("visit_meta")
    if not isinstance(vm, dict) or vm.get("consent_audio") is not True:
        return False, "consent_required"
    return True, ""


def verify_visit_token(engine_url: str, session_id: str, token: str, timeout: float = 3.0) -> bool:
    """Boolean wrapper around verify_visit_session_and_consent."""
    ok, _ = verify_visit_session_and_consent(engine_url, session_id, token, timeout=timeout)
    return ok


def _client():
    """Gemini client from GEMINI_API_KEY, or Vertex AI with the machine's own Google login.
    Self-contained on purpose: the relay runs without the rest of the engine package."""
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            from google import genai  # type: ignore

            key = os.environ.get("GEMINI_API_KEY") or ""
            if key:
                _CLIENT = genai.Client(api_key=key)
            else:
                project = (
                    os.environ.get("VERTEX_PROJECT")
                    or os.environ.get("GOOGLE_CLOUD_PROJECT")
                    or os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT")
                    or ""
                )
                location = os.environ.get("VERTEX_LOCATION") or os.environ.get("GOOGLE_CLOUD_LOCATION") or "global"
                _CLIENT = genai.Client(vertexai=True, project=project, location=location)
        return _CLIENT


MODEL = "gemini-4-hydrogen"
MAX_WAV_BYTES = 1_200_000  # about 37 s at 16 kHz mono 16-bit
PROMPT = (
    "Transcribe this audio verbatim in the language that is spoken. Do not translate and do not summarise. "
    "Output only the spoken words with normal punctuation. If there is no clear speech, output nothing at all. "
    "If the audio holds only silence, noise, music or sounds that are not words, output nothing at all. "
    "Never guess, complete or make up words that are not clearly spoken in this audio."
)

# ---- The silence gate: no speech, no model call -------------------------------------------------------
# The threshold comes from the phone, not from a test clip. The app starts a piece only when a buffer's RMS
# is above max(0.012, floor * 3) (ios/SiteVisit/OnSite/Listener.swift on samo/ios-ui), so every piece it
# sends has a moment at RMS 0.012 or louder. The gate asks for a third of that (0.004, about -48 dBFS, the
# phone's starting background level) in the loudest 30 ms of the piece: about 10 dB of margin below the
# quietest speech the phone can send, and 12 dB above low room noise at -60 dBFS (ffmpeg's default silence).
# Each window's mean is taken out first, so a constant offset is not mistaken for sound.
SPEECH_RMS = 0.004
SPEECH_WINDOW_S = 0.03


class BadAudio(ValueError):
    """The piece is not a readable 16-bit PCM WAV."""


def loudest_rms(wav: bytes, window_s: float = SPEECH_WINDOW_S) -> float:
    """RMS (0..1 of full scale) of the loudest window of the piece, each window's mean removed. Standard
    library only, so it works where the speaker packages are missing."""
    try:
        with wave.open(io.BytesIO(wav), "rb") as w:
            width, channels, rate, n = w.getsampwidth(), w.getnchannels(), w.getframerate(), w.getnframes()
            frames = w.readframes(n)
    except Exception as exc:  # noqa: BLE001
        raise BadAudio(str(exc)[:80]) from exc
    # The phone's contract (Listener.swift): 16-bit PCM, mono. Rates from 8 to 48 kHz are read as they are.
    if width != 2 or channels != 1 or not 8_000 <= rate <= 48_000:
        raise BadAudio("not 16-bit mono PCM")
    if len(frames) != n * 2:
        raise BadAudio("fewer samples than the header says")
    pcm = array("h")
    pcm.frombytes(frames)
    if sys.byteorder == "big":
        pcm.byteswap()
    # Sums over blocks of a third of a window, then windows of three blocks, sliding one block at a time.
    block = max(1, int(rate * window_s / 3))
    sums: list[float] = []
    squares: list[float] = []
    counts: list[int] = []
    for start in range(0, len(pcm), block):  # the last block may be shorter; it is kept
        chunk = pcm[start : start + block]
        sums.append(float(sum(chunk)))
        squares.append(float(sum(s * s for s in chunk)))
        counts.append(len(chunk))
    if not sums:
        return 0.0
    best = 0.0
    span = min(3, len(sums))
    for i in range(len(sums) - span + 1):
        count = sum(counts[i : i + span])
        mean = sum(sums[i : i + span]) / count
        energy = sum(squares[i : i + span]) / count - mean * mean
        best = max(best, energy)
    return math.sqrt(max(best, 0.0)) / 32768.0


def has_speech(wav: bytes) -> bool:
    return loudest_rms(wav) >= SPEECH_RMS


_NOT_WORDS = re.compile(r"^\s*[\[(<*].*[\])>*]\s*$|^\s*$", re.S)


def _clean(text: str) -> str:
    """A reply that is only a bracketed note ("[silence]", "(no speech)") is not words."""
    return "" if _NOT_WORDS.match(text or "") else (text or "").strip()


# ---- Fast path: one live transcription session per visit ---------------------------------------------
# Google's live transcription model (gemini-3.5-transcribe-live) is kept connected for the visit. Each
# piece is fed in as one "activity" and its words come back in about a second (measured 29 Nov: 1.0-1.4 s
# for 2-3 s of speech, against about 2.7 s for a fresh request to the normal model). The language is
# detected by the model. If the live session is busy or fails, the piece goes the normal way below.

import asyncio

LIVE_MODEL = "gemini-3.5-transcribe-live"
LIVE_MAX_AGE = 8 * 60       # reconnect before the service's own session limit
_LOOP = asyncio.new_event_loop()
threading.Thread(target=_LOOP.run_forever, daemon=True).start()
_LIVE: dict = {}            # visit id -> {"cm", "s", "lock", "opened"}


async def _live_close(entry: dict) -> None:
    try:
        await entry["cm"].__aexit__(None, None, None)
    except Exception:
        pass


async def _live_piece(visit: str, pcm: bytes) -> str:
    from google.genai import types  # type: ignore

    entry = _LIVE.get(visit)
    if entry is not None and time.time() - entry["opened"] > LIVE_MAX_AGE and not entry["lock"].locked():
        _LIVE.pop(visit, None)
        await _live_close(entry)
        entry = None
    if entry is None:
        cm = _client().aio.live.connect(
            model=LIVE_MODEL,
            config={
                "response_modalities": ["TEXT"],
                "input_audio_transcription": {},
                "realtime_input_config": {"automatic_activity_detection": {"disabled": True}},
            },
        )
        entry = {"cm": cm, "s": await cm.__aenter__(), "lock": asyncio.Lock(), "opened": time.time()}
        _LIVE[visit] = entry
    if entry["lock"].locked():
        raise RuntimeError("live session busy")
    async with entry["lock"]:
        session = entry["s"]
        await session.send_realtime_input(activity_start=types.ActivityStart())
        for i in range(0, len(pcm), 16000):
            await session.send_realtime_input(audio=types.Blob(data=pcm[i : i + 16000], mime_type="audio/pcm;rate=16000"))
        await session.send_realtime_input(activity_end=types.ActivityEnd())
        heard: list = []

        async def read() -> None:
            async for message in session.receive():
                content = message.server_content
                if content is None:
                    continue
                piece = getattr(content, "input_transcription", None)
                if piece and piece.text:
                    heard.append(piece.text)
                if getattr(content, "turn_complete", False) or getattr(content, "generation_complete", False):
                    return

        await asyncio.wait_for(read(), timeout=6)
        return "".join(heard).strip()


def transcribe_live(visit: str, wav: bytes) -> str:
    mark = wav.find(b"data")
    pcm = wav[mark + 8 :] if mark >= 0 else wav
    try:
        return asyncio.run_coroutine_threadsafe(_live_piece(visit or "default", pcm), _LOOP).result(timeout=9)
    except Exception:
        entry = _LIVE.get(visit or "default")
        if entry is not None and not entry["lock"].locked():
            _LIVE.pop(visit or "default", None)
            asyncio.run_coroutine_threadsafe(_live_close(entry), _LOOP)
        raise


def transcribe(wav: bytes, context: str = "") -> str:
    from google import genai  # type: ignore

    client = _client()
    prompt = PROMPT
    if context:
        prompt += " For spelling and names only, the conversation just before this piece was: " + context[-300:]
    response = client.models.generate_content(
        model=MODEL,
        contents=[genai.types.Part.from_bytes(data=wav, mime_type="audio/wav"), prompt],
        config=genai.types.GenerateContentConfig(
            temperature=0,
            thinking_config=genai.types.ThinkingConfig(thinking_level="LOW"),
        ),
    )
    return (response.text or "").strip()


# ---- Who is speaking: a speaker-recognition model, not the language model -----------------------------
# Samo's (origin/samo/engine-ios 72b7dc0), brought in behind the gates. Gemini labels speakers from what is
# said. This compares the voices themselves: each piece becomes a voice print (SpeechBrain ECAPA-TDNN, trained
# on VoxCeleb, CPU), and prints of one visit are grouped. The first voice heard after "Listen" is the installer
# (they hold the phone and start); a voice that does not match it is the customer. Voice prints live in memory
# only, never on disk, and are dropped when the visit's stored consent is withdrawn, after VISIT_TTL_S without
# a piece, or when more than MAX_VISITS visits are held. The print is worked out side by side with the words,
# but a visit's prints are only updated for a piece that passed the token, consent and silence gates and came
# back with words, so silence, noise or a stranger's request never becomes the installer's voice. The packages
# (speechbrain, torch, soundfile) are optional: without them the relay still writes the words down and
# `speaker` is null.

_VOICE_MODEL = None
_VOICE_LOCK = threading.Lock()
_VISITS: dict = {}          # session id -> {"installer": print, "customer": print, counts, "last": str, "seen": t}
MIN_SECONDS = 0.7           # shorter pieces carry too little voice to judge
VISIT_TTL_S = 3 * 3600      # a visit's voice prints are dropped after this long without a piece
MAX_VISITS = 64             # and the oldest go first when more visits than this are held


def _voice_model():
    global _VOICE_MODEL
    with _VOICE_LOCK:
        if _VOICE_MODEL is None:
            from speechbrain.inference.speaker import EncoderClassifier  # type: ignore

            _VOICE_MODEL = EncoderClassifier.from_hparams(
                source="speechbrain/spkrec-ecapa-voxceleb",
                savedir=os.path.expanduser("~/.cache/spk-ecapa"),
                run_opts={"device": "cpu"},
            )
        return _VOICE_MODEL


def _voice_print(wav: bytes):
    import soundfile as sf  # type: ignore
    import torch  # type: ignore

    data, rate = sf.read(io.BytesIO(wav), dtype="float32")
    if getattr(data, "ndim", 1) > 1:
        data = data.mean(axis=1)
    if len(data) < rate * MIN_SECONDS:
        return None
    with torch.no_grad():
        emb = _voice_model().encode_batch(torch.from_numpy(data).unsqueeze(0)).squeeze()
    return emb / emb.norm()


def voice_print(wav: bytes) -> dict:
    """{"print": unit voice print, or None when the piece is too short} or {"error": "<exception name>"}."""
    try:
        seconds = max(0.0, (len(wav) - 44) / 32000.0)   # 16 kHz, 16-bit, mono, as the app sends it
        return {"print": _voice_print(wav), "seconds": seconds}
    except Exception as exc:  # noqa: BLE001  (packages missing or the model failed: words still go back)
        return {"error": type(exc).__name__}


def forget_visit(session_id: str) -> None:
    with _VOICE_LOCK:
        _VISITS.pop(session_id or "default", None)


def _prune(now: float) -> None:  # caller holds _VOICE_LOCK
    for sid in [s for s, v in _VISITS.items() if now - v.get("seen", now) > VISIT_TTL_S]:
        _VISITS.pop(sid, None)
    while len(_VISITS) > MAX_VISITS:
        _VISITS.pop(min(_VISITS, key=lambda s: _VISITS[s].get("seen", 0.0)), None)


TWO_VOICES = 0.4            # two groups of voice prints whose centres are less alike than this are two people
GROUP_SECONDS = 1.2         # only pieces this long are used to form the groups; shorter ones are just assigned
MAX_PRINTS = 60


def _two_groups(prints: list) -> tuple[list, bool, Any]:
    """Splits the visit's voice prints into two groups (2-means, started from the two prints least alike) and
    says whether they are two people: both groups have at least two prints and their centres are less alike
    than TWO_VOICES. Returns (group of each print, two people?, the two centres)."""
    import torch  # type: ignore

    n = len(prints)
    if n < 4:
        return [0] * n, False, None
    m = torch.stack(prints)
    alike = m @ m.T
    i, j = divmod(int(torch.argmin(alike)), n)
    centres = torch.stack([m[i], m[j]])
    groups = torch.zeros(n, dtype=torch.long)
    for _ in range(8):
        groups = torch.argmax(m @ centres.T, dim=1)
        for k in (0, 1):
            members = m[groups == k]
            if len(members):
                mean = members.mean(0)
                centres[k] = mean / mean.norm()
    listed = groups.tolist()
    two = min(listed.count(0), listed.count(1)) >= 2 and float(centres[0] @ centres[1]) < TWO_VOICES
    return listed, two, centres


def assign_speaker(session_id: str, vp: Optional[dict]) -> dict:
    """{"speaker": "installer"|"customer"|None, "voice_score": similarity to the installer's voice, or None}.

    The visit's voice prints are grouped anew with every piece, so no single piece decides who is who.
    (Until 29 Nov 11:05 the first piece heard was "the installer" for the whole visit. The phone's log from four
    visits that morning: in three the first piece was a bad sample, every later piece scored 0.0 to 0.3 against
    it, and two people could not be told apart; in the one where it was a good sample they separated cleanly,
    0.50 to 0.87 against -0.06 to 0.25.) Until two groups stand apart everyone is one speaker. The installer is
    the group that holds the earliest print: he holds the phone and starts."""
    if not vp or "error" in vp:
        out: dict = {"speaker": None, "voice_score": None}
        if vp and vp.get("error"):
            out["voice_error"] = vp["error"]
        return out
    emb = vp.get("print")
    seconds = float(vp.get("seconds") or 0.0)
    now = time.time()
    with _VOICE_LOCK:
        visit = _VISITS.setdefault(session_id or "default", {"last": "installer"})
        visit["seen"] = now
        _prune(now)  # this visit is the newest, so it is never the one dropped
        if emb is None:
            return {"speaker": visit["last"], "voice_score": None}
        prints = visit.setdefault("prints", [])
        if seconds >= GROUP_SECONDS or not prints:
            prints.append(emb)
            if len(prints) > MAX_PRINTS:
                del prints[1]   # the earliest stays: it names the installer's group
        groups, two, centres = _two_groups(prints)
        if not two:
            visit["last"] = "installer"
            return {"speaker": "installer", "voice_score": None}
        mine = groups[0]                      # the group of the earliest print
        to_installer = float(emb @ centres[mine])
        to_customer = float(emb @ centres[1 - mine])
        speaker = "installer" if to_installer >= to_customer else "customer"
        visit["last"] = speaker
        return {"speaker": speaker, "voice_score": round(to_installer, 3)}


# ---- Looking things up while people talk ----------------------------------------------------------------
# After a spoken line the app asks POST /assist. Gemini decides whether the line holds (a) an open factual
# question or an "I don't know …" that the web can answer, or (b) a specific claim about products, rules,
# subsidies or specs worth checking. If so: one Tavily search, and an answer written ONLY from the results.

DECIDE_PROMPT = (
    "You listen to a home visit between an installer of solar and heating systems and a customer. "
    "Look at the LATEST line (the lines before it are context only). Decide whether a web search should run now. "
    "kind='question' when the speaker asks, or says they do not know or are not sure about, a concrete fact the web "
    "can answer: a product or its newest model, a specification, a price, a subsidy, a regulation, a date. "
    "kind='claim' when the speaker states a specific, checkable fact about products, regulations, subsidies or "
    "technical specifications that matters for the offer and could be wrong. "
    "kind='none' for everything else: small talk, facts about their own home, wishes, opinions, greetings, anything vague. "
    "kind='records' when the line contradicts, or is directly answered by, something written in the NOTES below "
    "(the company's own note and its note about this customer): a date in the records, what was installed and when, "
    "what the company sells or does not do, a price or discount rule. 'records' wins over 'question' and 'claim' "
    "whenever the notes cover the point; no web search is needed then. "
    "Also kind='records' when the speaker gives a corrected or freshly established fact about this customer or their "
    "house that belongs in the customer note: they say they just measured, counted, read, checked or confirmed it, "
    "or the customer corrects something about themselves, their household or what they want. "
    "kind='info' when the line needs no search but adds a new fact or detail about the subject of one of the open "
    "search threads listed below. "
    "When in doubt use 'none'. For 'question' or 'claim' write one precise web search query in the language of the line, "
    "and restate the question or claim in at most 12 words as 'topic'. "
    "Threads: if the line is about the same subject as an open search thread, set 'thread' to that thread's id; "
    "otherwise set it to 'new'. For 'info' the thread must be an existing id and 'topic' is the new fact in at most 16 words."
)
DECIDE_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["none", "question", "claim", "info", "records"]},
        "query": {"type": "string"},
        "topic": {"type": "string"},
        "thread": {"type": "string"},
        "thread_title": {"type": "string"},
    },
    "required": ["kind"],
}
ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["answered", "supported", "contradicted", "unclear"]},
        "answer": {"type": "string"},
    },
    "required": ["verdict", "answer"],
}


def _json_call(contents: list, schema: dict, model: str | None = None) -> dict:
    from google import genai  # type: ignore

    response = _client().models.generate_content(
        model=model or MODEL,
        contents=contents,
        config=genai.types.GenerateContentConfig(
            temperature=0,
            thinking_config=genai.types.ThinkingConfig(thinking_level="LOW"),
            response_mime_type="application/json",
            response_schema=schema,
        ),
    )
    try:
        return json.loads(response.text or "{}")
    except Exception:
        return {}


def _tavily(query: str, max_results: int = 4, quick: bool = False) -> list:
    """One Tavily search. Uses TAVILY_API_KEY when set, Tavily's keyless mode otherwise (as reonic/partners.py does)."""
    import urllib.request

    headers = {"Content-Type": "application/json"}
    key = os.environ.get("TAVILY_API_KEY")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    else:
        headers["X-Tavily-Access-Mode"] = "keyless"
    # With a key: the deeper search (2 credits) and more pages, so "the newest model of …" is settled more often
    # (29 Nov: the basic search left that question unsettled). Keyless stays on the cheap search.
    # `quick`: the plain search, for the agent in the rep's ear, where seconds count more than depth.
    body = {"query": query, "search_depth": "advanced" if key and not quick else "basic",
            "max_results": 6 if key and not quick else max(max_results, 5), "include_answer": False}
    req = urllib.request.Request("https://api.tavily.com/search", data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return list(data.get("results") or [])


RECORDS_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["answered", "supported", "contradicted", "update", "unclear"]},
        "answer": {"type": "string"},
        "source": {"type": "string", "enum": ["company.md", "context.md", "both"]},
        "update_old": {"type": "string"},
        "update_new": {"type": "string"},
    },
    "required": ["verdict", "answer", "source"],
}

# The customer note is a living record: a fact someone establishes on site replaces what the note said.
# The company note is the company's rules and is never changed by what is said in a visit.
RECORDS_TASK = (
    "Using ONLY the notes below, say what they state about the point, in at most two short sentences, in the "
    "language of the line. Write as the company's own record ('we', 'our records'), and do not name the files. "
    "verdict: 'contradicted' when the notes disagree with what was said, 'supported' when they agree, 'answered' "
    "when the line was a question the notes answer, else 'unclear'. "
    "verdict 'update' ONLY for context.md (the note about this customer), and only when the line itself establishes "
    "a fact that should now stand in that note: the speaker says they just measured, counted, read, checked or "
    "confirmed it, or corrects it on purpose ('actually', 'I remeasured', 'it turns out', 'we changed our mind'), "
    "or the customer corrects a fact about themselves, their household or what they want. A different number or "
    "date said in passing, with no sign that it was newly established, is 'contradicted', never 'update'. "
    "company.md holds the company's fixed rules, offers and prices: nothing said in a visit changes it, so a line "
    "that disagrees with company.md is 'contradicted'. "
    "For 'update': update_old = the words in context.md that are no longer right, copied character for character, "
    "as short as possible while still holding the old fact (for example '180 m2'); leave it empty when the fact is "
    "new and replaces nothing. update_new = the words that take their place, or the new fact as one short note "
    "line, with how it was established in brackets (for example '185 m2 (remeasured on site)'). answer = one short "
    "sentence saying what was changed, old value and new value. "
    "Name which note it comes from. Never add anything the notes or the line do not say."
)


def assist(text: str, context: str = "", threads: list | None = None, notes: dict | None = None) -> dict:
    """{"need": False} or {"need": True, "kind", "thread", "thread_title", "topic", "query", "verdict", "answer", "sources"}.
    `threads` are the visit's open search threads, [{"id", "title"}]: a line about the same subject joins its thread
    ("thread": that id) instead of starting a new one ("thread": "new")."""
    known = {str(t.get("id")): str(t.get("title") or "") for t in (threads or []) if t.get("id")}
    listing = "; ".join(f"{i}: {title}" for i, title in known.items()) or "(none)"
    company = str((notes or {}).get("company") or "").strip()[:4000]
    client = str((notes or {}).get("client") or "").strip()[:4000]
    notes_text = f" NOTES. company.md: {company or '(empty)'} ||| context.md (this customer): {client or '(empty)'} ||| END OF NOTES."
    decided = _json_call(
        [DECIDE_PROMPT + notes_text + " Open search threads: " + listing + ". For a new thread also give 'thread_title': its subject in at most 6 words."
         + " Earlier lines: " + (context[-600:] or "(none)") + " LATEST line: " + text],
        DECIDE_SCHEMA,
    )
    kind = decided.get("kind") or "none"
    query = str(decided.get("query") or "").strip()
    thread = str(decided.get("thread") or "new")
    if thread not in known:
        thread = "new"
    title = known.get(thread) or str(decided.get("thread_title") or decided.get("topic") or query)[:60]
    if kind == "records":
        if not (company or client):
            return {"need": False}
        judged = _json_call(
            [RECORDS_TASK + " POINT: " + str(decided.get("topic") or text) + " LINE: " + text + notes_text],
            RECORDS_SCHEMA,
        )
        verdict = judged.get("verdict") or "unclear"
        if verdict == "unclear":
            return {"need": False}
        source = judged.get("source") or "context.md"
        update: dict = {}
        if verdict == "update":
            old, new = str(judged.get("update_old") or "").strip(), str(judged.get("update_new") or "").strip()
            # Only the customer note changes, only with new words, and only words that really stand in it.
            if not new or (old and old not in client):
                return {"need": False}
            source = "context.md"
            update = {"update_old": old, "update_new": new[:300]}
        return {
            **update,
            "need": True,
            "kind": "records",
            "thread": thread,
            "thread_title": title,
            "topic": decided.get("topic") or text[:80],
            "verdict": judged.get("verdict"),
            "answer": str(judged.get("answer") or "").strip(),
            "sources": [{"title": n, "url": None} for n in (["company.md", "context.md"] if source == "both" else [source])],
        }
    if kind == "info":
        if thread == "new":
            return {"need": False}
        return {"need": True, "kind": "info", "thread": thread, "thread_title": title, "topic": str(decided.get("topic") or text)[:160]}
    if kind == "none" or not query:
        return {"need": False}
    try:
        results = _tavily(query)
    except Exception as exc:  # noqa: BLE001
        return {"need": True, "kind": kind, "thread": thread, "thread_title": title, "topic": decided.get("topic") or query,
                "query": query, "verdict": "unclear", "sources": [], "search_error": str(exc)[:120],
                "answer": ("The search service's free daily limit is used up. It needs a Tavily key to search again."
                           if "429" in str(exc) else "The web search did not answer.")}
    pages = "\n\n".join(
        f"[{i + 1}] {r.get('title') or ''} ({r.get('url') or ''})\n{str(r.get('content') or '')[:1400]}" for i, r in enumerate(results)
    )
    if kind == "question":
        task = ("Answer the question using ONLY the search results below. At most two short sentences, in the language of the "
                "question, no web addresses. Set verdict 'answered' when the results answer it, else 'unclear' and say plainly "
                "that the search did not settle it. Never add anything the results do not say.")
    else:
        task = ("Check the claim using ONLY the search results below. Set verdict 'supported' when they clearly agree, "
                "'contradicted' when they clearly disagree, else 'unclear'. Then one or two short sentences, in the language "
                "of the claim, saying what the results say. Never add anything the results do not say.")
    judged = _json_call([task + f" {kind.upper()}: {decided.get('topic') or text}\nSEARCH RESULTS:\n{pages or '(no results)'}"], ANSWER_SCHEMA)
    return {
        "need": True,
        "kind": kind,
        "thread": thread,
        "thread_title": title,
        "topic": decided.get("topic") or query,
        "query": query,
        "verdict": judged.get("verdict") or "unclear",
        "answer": str(judged.get("answer") or "The search did not settle it.").strip(),
        "sources": [{"title": r.get("title") or r.get("url"), "url": r.get("url")} for r in results[:3] if r.get("url")],
    }


def who_spoke(session_id: str, wav: bytes) -> dict:
    """Both steps at once (Samo's original call)."""
    return assign_speaker(session_id, voice_print(wav))


# ---- Has a conflict been settled by what was said later? ------------------------------------------------
# The engine re-reads the whole conversation and repeats a conflict ("customer says gas, the note says oil")
# even after the people in the room have agreed. POST /settled gets the open conflicts and the conversation and
# says which of them the later lines settle, so the app can take them off the checklist.

SETTLED_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "settled": {"type": "boolean"}, "how": {"type": "string"}},
                "required": ["id", "settled"],
            },
        }
    },
    "required": ["results"],
}


def settled(conflicts: list, lines: list) -> dict:
    """{"results": [{"id", "settled", "how"}]} for conflicts [{"id", "text", "raised": seconds or None}] and the
    conversation [{"t": seconds, "speaker", "text"}]."""
    open_ones = [c for c in (conflicts or []) if isinstance(c, dict) and c.get("id") and c.get("text")][:12]
    said = [l for l in (lines or []) if isinstance(l, dict) and l.get("text")][-80:]
    if not open_ones or not said:
        return {"results": []}
    listing = "\n".join(f"- id {c['id']} (arose at {c.get('raised') if c.get('raised') is not None else '?'} s): {str(c['text'])[:400]}" for c in open_ones)
    talk = "\n".join(f"[{l.get('t', '?')} s] {l.get('speaker') or 'Speaker'}: {str(l['text'])[:400]}" for l in said)
    judged = _json_call(
        ["Below are conflicts that were found during a home visit of an installer of solar and heating systems, and "
         "the conversation in order, with the second each line was said. For each conflict decide whether what was "
         "said AFTER it arose settles it: the people agree on one version, one of them takes back or corrects what "
         "they said, or they choose an option that is possible. settled = true only when later lines clearly settle "
         "it; when nothing later speaks to it, or they still disagree, settled = false. For a settled one give "
         "'how': the agreed version in one short sentence, in the language of the conversation, using only what "
         "was said. Return every conflict id exactly as given.\nCONFLICTS:\n" + listing + "\nCONVERSATION:\n" + talk],
        SETTLED_SCHEMA,
    )
    known = {str(c["id"]) for c in open_ones}
    return {"results": [
        {"id": str(r.get("id")), "settled": bool(r.get("settled")), "how": str(r.get("how") or "").strip()[:240]}
        for r in (judged.get("results") or []) if str(r.get("id")) in known
    ]}


# ---- "Hey agent": the rep's own assistant ----------------------------------------------------------------
# The rep says "hey agent" and asks something: a briefing on this customer, a product fact, what is still open.
# POST /agent gets his words, the chat so far and the visit's context, and answers with a stronger model than
# the one that writes speech down (AGENT_MODEL, used only here). When the answer needs a fact that is not in
# the context, the model asks for one web search and answers from its results.

# The quick model by default (Samo, 29 Nov 09:10: "a LOT faster"): the stronger gemini-4-carbon took 5 to 15 s an
# answer and its shared quota ran out twice that morning. AGENT_MODEL=gemini-4-carbon in the environment brings it back.
AGENT_MODEL = os.environ.get("AGENT_MODEL", "gemini-4-hydrogen")
AGENT_PROMPT = (
    "You are the installer's own assistant before and during a home visit (solar, heat pumps, wallboxes). He "
    "reaches you through an earphone by saying 'hey agent'. You answer HIM, never the customer. "
    "You have: CONTEXT (company.md = the company's fixed rules, offers and prices; context.md = what is known "
    "about this customer; the visit's checklist with what is answered and what is still open; what was said in "
    "the visit so far; what was looked up) and CHAT (your earlier turns with him, each with how long ago it was, "
    "so 'what did we talk about three minutes ago' can be answered from it). "
    "If the answer needs a fact that is in neither, such as a product, a model, a year, a specification, a price "
    "or a rule, set 'search' to ONE precise web search query and leave 'say' and 'text' empty: you will get the "
    "results and answer then. Otherwise leave 'search' empty and answer: "
    "'say' is spoken into his ear while he may be standing next to the customer: direct, no greeting, no filler, "
    "at most two short sentences; for a briefing he asks for, at most four short sentences, the most important "
    "first. Give only 'say' and leave 'text' out: the fewer words, the sooner he hears it. "
    "Never invent a fact; say plainly what you do not know. Answer in the language he speaks."
)
AGENT_SCHEMA = {
    "type": "object",
    "properties": {"search": {"type": "string"}, "say": {"type": "string"}, "text": {"type": "string"}},
    "required": ["say"],
}


AGENT_CAP_S = 8.0    # a model call that has not answered by then is given up and the quick model answers


def _capped(contents: list, schema: dict) -> tuple[dict, str]:
    """The stronger model's answer, or the quick model's when the stronger one has not answered within AGENT_CAP_S."""
    out: dict = {}
    worker = threading.Thread(target=lambda: out.update(_json_call(contents, schema, model=AGENT_MODEL)), daemon=True)
    worker.start()
    worker.join(timeout=AGENT_CAP_S)
    if out:
        return dict(out), AGENT_MODEL
    return _json_call(contents, schema), MODEL


def agent(text: str, history: list | None = None, context: dict | None = None, on_stage: Any = None) -> dict:
    """One turn of the rep's assistant: {"say", "text", "searched", "sources", "model"}. `on_stage` is called with
    {"stage": "searching", "query": ...} the moment a web search starts, so the app can say so while it waits."""
    ctx = context or {}
    chat = "\n".join(
        f"[{int(h.get('ago') or 0)} s ago] {'HE' if h.get('role') == 'user' else 'YOU'}: {str(h.get('text') or '')[:600]}"
        for h in (history or [])[-24:] if isinstance(h, dict) and h.get("text")
    ) or "(none yet)"
    parts = [
        "company.md:\n" + (str(ctx.get("company") or "").strip()[:4000] or "(empty)"),
        "context.md (this customer):\n" + (str(ctx.get("client") or "").strip()[:4000] or "(empty)"),
        "CHECKLIST:\n" + (str(ctx.get("checklist") or "").strip()[:5000] or "(nothing yet)"),
        "SAID IN THE VISIT:\n" + (str(ctx.get("said") or "").strip()[-3000:] or "(nothing yet)"),
        "LOOKED UP:\n" + (str(ctx.get("lookups") or "").strip()[:2000] or "(nothing)"),
    ]
    base = AGENT_PROMPT + "\nCONTEXT\n" + "\n\n".join(parts) + "\n\nCHAT\n" + chat + "\n\nHE NOW SAYS: " + text
    # Two things at once, so the rep waits for one model answer, not two: the quick model only decides whether a
    # web search is needed (about 2 s), while the stronger one already writes the answer from the context
    # (measured 29 Nov: 5 to 8 s). No search needed: that answer is used. Search needed: the results are fetched
    # and the stronger model answers once more with them.
    drafted: dict = {}
    draft = threading.Thread(target=lambda: drafted.update(_json_call([base], AGENT_SCHEMA, model=AGENT_MODEL)), daemon=True)
    draft.start()
    need = _json_call(
        ["An installer asks his assistant something during a home visit. Does answering need a fact that is in "
         "neither the CONTEXT nor the CHAT below, such as a product, a model, a year, a specification, a price or a "
         "rule, so that a web search is needed? If yes give ONE precise web search query as 'search'; if the context "
         "or the chat can answer it, or it is about this customer, this visit or the earlier chat, give an empty "
         "'search'.\nCONTEXT\n" + "\n\n".join(parts) + "\n\nCHAT\n" + chat + "\n\nHE NOW SAYS: " + text],
        {"type": "object", "properties": {"search": {"type": "string"}}, "required": ["search"]},
    )
    query = str(need.get("search") or "").strip()
    sources: list = []
    used = AGENT_MODEL
    if query:
        if on_stage:
            try:
                on_stage({"stage": "searching", "query": query})
            except Exception:  # noqa: BLE001
                pass
        try:
            results = _tavily(query, quick=True)
        except Exception as exc:  # noqa: BLE001
            results = []
            base += f"\n(The web search failed: {str(exc)[:80]}. Say that you could not look it up.)"
        pages = "\n\n".join(
            f"[{i + 1}] {r.get('title') or ''} ({r.get('url') or ''})\n{str(r.get('content') or '')[:1400]}" for i, r in enumerate(results)
        )
        sources = [{"title": r.get("title") or r.get("url"), "url": r.get("url")} for r in results[:3] if r.get("url")]
        first, used = _capped(
            [base + f"\n\nWEB SEARCH RESULTS for '{query}' (answer now from these and the context; leave 'search' empty; "
             "if they do not settle it, say so):\n" + (pages or "(no results)")],
            AGENT_SCHEMA,
        )
    else:
        draft.join(timeout=AGENT_CAP_S)
        first = dict(drafted)
        if not first:
            # The stronger model is taking too long: the quick one answers now.
            first, used = _json_call([base], AGENT_SCHEMA), MODEL
        # The stronger model may still ask for a search the quick one did not see the need for.
        late = str(first.get("search") or "").strip()
        if late and not str(first.get("say") or "").strip():
            query = late
            try:
                results = _tavily(query, quick=True)
            except Exception:  # noqa: BLE001
                results = []
            pages = "\n\n".join(
                f"[{i + 1}] {r.get('title') or ''} ({r.get('url') or ''})\n{str(r.get('content') or '')[:1400]}" for i, r in enumerate(results)
            )
            sources = [{"title": r.get("title") or r.get("url"), "url": r.get("url")} for r in results[:3] if r.get("url")]
            first, used = _capped(
                [base + f"\n\nWEB SEARCH RESULTS for '{query}' (answer now from these and the context; leave 'search' empty; "
                 "if they do not settle it, say so):\n" + (pages or "(no results)")],
                AGENT_SCHEMA,
            )
    say = str(first.get("say") or "").strip() or "I don't have an answer to that."
    return {"say": say[:700], "text": str(first.get("text") or "").strip()[:1600] or say, "searched": query or None,
            "sources": sources, "model": used}


# ---- Customer info from the chats and emails before the visit ---------------------------------------------
# Before the house call the company and the customer have already written to each other (WhatsApp, email).
# POST /import gets such a conversation as text and the customer info as it stands, and returns the facts that
# matter for the visit, each for one field of the info, so the rep walks in knowing them.

IMPORT_FIELDS = ["Household", "House", "History with us", "What they want", "Watch out for"]
IMPORT_SCHEMA = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"field": {"type": "string", "enum": IMPORT_FIELDS}, "text": {"type": "string"}},
                "required": ["field", "text"],
            },
        },
        "summary": {"type": "string"},
    },
    "required": ["facts", "summary"],
}


def import_facts(text: str, source: str = "", known: str = "") -> dict:
    """{"facts": [{"field", "text"}], "summary"} from a chat or an email thread with the customer."""
    body = str(text or "").strip()[-24000:]
    if len(body) < 20:
        return {"facts": [], "summary": ""}
    label = (str(source or "message").strip() or "message")[:20]
    judged = _json_call(
        ["Below is a conversation between an installer of solar and heating systems (or its office) and a customer, "
         f"written before a home visit (source: {label}). Pick out the facts the person who goes to the house should "
         "know: who lives there, the house and its equipment, what the customer wants, dates and appointments, what "
         "was promised or quoted, worries, access and parking, pets, anything to watch out for. One fact per entry, at "
         "most 22 words, plain, with the date when the conversation gives one. Put each under the field it belongs to. "
         "Leave out greetings, small talk and anything already in WHAT IS KNOWN. Never add a fact the conversation "
         "does not state. 'summary': one sentence on what the conversation was about.\n"
         "WHAT IS KNOWN:\n" + (str(known or "").strip()[:4000] or "(nothing)") + "\nCONVERSATION:\n" + body],
        IMPORT_SCHEMA,
    )
    facts = []
    for fact in (judged.get("facts") or [])[:30]:
        field, line = str(fact.get("field") or ""), " ".join(str(fact.get("text") or "").split())
        if field in IMPORT_FIELDS and line:
            facts.append({"field": field, "text": line[:240]})
    return {"facts": facts, "summary": str(judged.get("summary") or "").strip()[:240]}


# ---- Suggested checks: what this visit makes worth looking at, beyond the checklist --------------------
# The checklist is the same for every house. POST /suggest gets how this visit is going (what was said, the
# photos taken, the customer and company info, the checklist as it stands) and returns a few further things to
# check, photograph or measure here, each with what prompted it. The app shows them as suggestions; nothing is
# added to the checklist unless the rep takes it, and nothing is ever taken off.

SUGGEST_SCHEMA = {
    "type": "object",
    "properties": {
        "suggestions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "why": {"type": "string"},
                    "from": {"type": "string", "enum": ["said", "photo", "info"]},
                },
                "required": ["title", "why", "from"],
            },
        }
    },
    "required": ["suggestions"],
}


def suggest(context: dict | None = None, already: list | None = None) -> dict:
    """{"suggestions": [{"title", "why", "from"}]}: at most four, none when nothing specific came up."""
    ctx = context or {}
    said = str(ctx.get("said") or "").strip()[-3000:]
    photos = str(ctx.get("photos") or "").strip()[:1500]
    client = str(ctx.get("client") or "").strip()[:4000]
    if not (said or photos or client):
        return {"suggestions": []}
    have = "\n".join(f"- {str(t)[:120]}" for t in (already or [])[:40]) or "(none)"
    judged = _json_call(
        ["An installer of solar and heating systems is on a home visit with a checklist that is the same for every "
         "house. From how THIS visit is going, suggest at most four FURTHER things worth checking, photographing or "
         "measuring here that the checklist does not already ask for. Each must be prompted by something specific: "
         "a thing that was said, a photo that was taken, or a fact in the customer or company info (for example: the "
         "customer says the cellar stairs are narrow -> 'Measure the cellar stairs'; a wallbox is wanted in the garage "
         "-> 'Photograph the cable route to the garage'). Only things the installer does on site himself: never a "
         "question to ask the homeowner, never advice on what to sell, nothing about the age of the heating. "
         "'title': what to do, at most eight words, starting with a verb. 'why': what prompted it, at most eighteen "
         "words. 'from': said, photo or info. Nothing that is in THE CHECKLIST or in ALREADY SUGGESTED, also not in "
         "other words. If nothing specific has come up, return no suggestions.\n"
         "THE CHECKLIST:\n" + (str(ctx.get("checklist") or "").strip()[:5000] or "(not loaded)")
         + "\nALREADY SUGGESTED OR ADDED:\n" + have
         + "\nCUSTOMER INFO:\n" + (client or "(empty)")
         + "\nCOMPANY INFO:\n" + (str(ctx.get("company") or "").strip()[:2500] or "(empty)")
         + "\nPHOTOS TAKEN:\n" + (photos or "(none)")
         + "\nSAID IN THE VISIT:\n" + (said or "(nothing yet)")],
        SUGGEST_SCHEMA,
    )
    out = []
    for item in (judged.get("suggestions") or [])[:4]:
        title, why = " ".join(str(item.get("title") or "").split()), " ".join(str(item.get("why") or "").split())
        if title and "?" not in title:
            out.append({"title": title[:90], "why": why[:200], "from": item.get("from") if item.get("from") in ("said", "photo", "info") else "info"})
    return {"suggestions": out}


# ---- A photo against the rep's own checklist lines ------------------------------------------------------
# The app lets the rep add his own lines ("Photo of the power outlets in the garage"). The engine's checklist
# does not know them, so its photo check calls such a photo "not needed". POST /own gets the open own lines and
# the photo and says which line, if any, the photo fulfils.

OWN_SCHEMA = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "shows": {"type": "string"}},
    "required": ["id", "shows"],
}


def own_line(lines: list, image: bytes, mime: str = "image/jpeg") -> dict:
    """{"id": the id of the one line this photo fulfils, or "", "shows": what the photo shows in a few words}."""
    from google import genai  # type: ignore

    wanted = [l for l in (lines or []) if isinstance(l, dict) and l.get("id") and str(l.get("title") or "").strip()][:20]
    if not wanted or not image:
        return {"id": "", "shows": ""}
    listing = "\n".join(f"- id {l['id']}: {str(l['title'])[:200]}" for l in wanted)
    judged = _json_call(
        [genai.types.Part.from_bytes(data=image, mime_type=mime),
         "An installer on a home visit added his own lines to his checklist. Each names something to photograph or "
         "to check. Look at the photo. Return the id of the ONE line this photo fulfils: the photo must clearly show "
         "the thing that line names (a line about power outlets needs a power outlet in the photo). If the photo "
         "fulfils none of the lines, or is too dark or blurred to tell, return an empty id. 'shows': what the photo "
         "shows, in at most six plain words. LINES:\n" + listing],
        OWN_SCHEMA,
    )
    known = {str(l["id"]) for l in wanted}
    found = str(judged.get("id") or "").strip()
    return {"id": found if found in known else "", "shows": str(judged.get("shows") or "").strip()[:80]}


def make_handler(
    engine_url: str = DEFAULT_ENGINE_URL,
    *,
    token_verifier: Optional[Callable[[str, str], Any]] = None,
    transcribe_fn: Optional[Callable[[bytes, str], str]] = None,
    voice_print_fn: Optional[Callable[[bytes], dict]] = None,
    assign_fn: Optional[Callable[[str, Optional[dict]], dict]] = None,
    forget_fn: Optional[Callable[[str], None]] = None,
) -> type[BaseHTTPRequestHandler]:
    """Create a token-gated STT relay HTTP handler."""
    _verify = token_verifier or (lambda sid, tok: verify_visit_session_and_consent(engine_url, sid, tok))
    _transcribe = transcribe_fn or transcribe
    _print = voice_print_fn or voice_print
    _assign = assign_fn or assign_speaker
    _forget = forget_fn or forget_visit

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # keep audio and text out of the log
            return

        def _send(self, obj: dict[str, Any], code: int = 200) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _speak(self, text: str) -> None:
            """The agent's voice, streamed: Gradium text to speech as raw 16 kHz 16-bit mono PCM, passed on piece by
            piece as it is generated, so the phone can start playing after a fraction of a second instead of waiting
            for the whole sentence (measured 29 Nov: first byte 0.13 s, whole 4 s sentence 1.9 s)."""
            import urllib.request

            key = os.environ.get("GRADIUM_API_KEY") or ""
            if not text or not key:
                self._send({"error": "Missing text" if not text else "GRADIUM_API_KEY not set for the relay"}, 400 if not text else 503)
                return
            payload = {
                "text": text[:700],
                "voice_id": os.environ.get("GRADIUM_TTS_VOICE_ID") or "Bla6SbVMczYnOhfK",
                "output_format": "pcm_16000",
                "only_audio": True,
            }
            request = urllib.request.Request(
                "https://api.gradium.ai/api/speech/tts",
                data=json.dumps(payload).encode("utf-8"),
                headers={"x-api-key": key, "Content-Type": "application/json"},
                method="POST",
            )
            try:
                upstream = urllib.request.urlopen(request, timeout=30)
            except Exception as exc:  # noqa: BLE001
                self._send({"error": f"Speech unavailable: {str(exc)[:120]}"}, 503)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("X-Sample-Rate", "16000")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                while True:
                    chunk = upstream.read(3200)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except Exception:
                pass

        def do_GET(self) -> None:
            if self._whatsapp_webhook(urllib.parse.urlparse(self.path)):
                return
            self._send(
                {
                    "ok": True,
                    "model": MODEL,
                    "require_token": _require_token_enabled(),
                    "token_contract": "client_or_server_bound_v1",
                }
            )

        def _whatsapp_webhook(self, parsed: Any) -> bool:
            """Meta's webhook for the WhatsApp Business Platform. True when the request was for it (and answered).
            Refused with 503 until the company's verify token and app secret are set; a delivery without the
            right signature is refused with 403."""
            if not parsed.path.rstrip("/").endswith("whatsapp-webhook"):
                return False
            from reonic import connectors

            if not connectors.whatsapp_configured():
                self._send({"error": "WhatsApp Business is not connected"}, 503)
                return True
            if self.command == "GET":
                params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                challenge = connectors.whatsapp_handshake(params)
                if challenge is None:
                    self._send({"error": "Wrong verify token"}, 403)
                    return True
                raw = challenge.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return True
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_JSON_BYTES:
                self._send({"error": "Request payload too large"}, 413)
                return True
            raw = self.rfile.read(length)
            if not connectors.whatsapp_signature_ok(raw, self.headers.get("X-Hub-Signature-256") or ""):
                self._send({"error": "Bad signature"}, 403)
                return True
            try:
                taken = connectors.whatsapp_take(json.loads(raw or b"{}"))
            except Exception:  # noqa: BLE001
                taken = 0
            self._send({"ok": True, "taken": taken})
            return True

        def do_POST(self) -> None:
            if self._whatsapp_webhook(urllib.parse.urlparse(self.path)):
                return
            parsed_path = urllib.parse.urlparse(self.path).path.rstrip("/")
            route = next((r for r in ("transcribe", "assist", "speak", "settled", "own", "agent", "import", "sync", "suggest") if parsed_path.endswith(r)), "")
            if not route:
                self._send({"error": "Unknown path"}, 404)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_JSON_BYTES:
                    self._send({"error": "Request payload too large"}, 413)
                    return
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("JSON body must be an object")
            except Exception:
                self._send({"error": "Body must be JSON"}, 400)
                return
            # Speaking a hint records nobody, so it needs the visit's token but not the recording consent.
            # A photo against the rep's own lines records nobody either.
            # Nor does reading a chat or an email the company already has.
            needs_consent = route not in ("speak", "own", "import", "sync")
            if needs_consent and body.get("consent") is not True:
                self._send({"error": "Recording consent required before listening.", "code": "consent_required"}, 403)
                return
            sid = str(body.get("session_id") or "").strip()
            tok = _extract_request_token(self.headers)
            if _require_token_enabled():
                if not sid or not tok:
                    self._send(
                        {"error": "Invalid or missing visit access token", "code": "visit_token_required"},
                        403,
                    )
                    return
                vres = _verify(sid, tok)
                if isinstance(vres, tuple):
                    ok_v, err_code = bool(vres[0]), str(vres[1] or "visit_token_required")
                else:
                    ok_v, err_code = bool(vres), "visit_token_required"
                if not ok_v and not (err_code == "consent_required" and not needs_consent):
                    if err_code == "consent_required":
                        _forget(sid)  # the engine knows this visit and its consent is withdrawn: drop its voice prints
                    msg = (
                        "Recording consent required before listening."
                        if err_code == "consent_required"
                        else "Invalid or missing visit access token"
                    )
                    self._send({"error": msg, "code": err_code}, 403)
                    return
            elif sid and needs_consent:
                # Even if token enforcement is explicitly disabled, never bypass stored consent_audio revocation
                vres = _verify(sid, tok)
                ok_v = bool(vres[0]) if isinstance(vres, tuple) else bool(vres)
                err_code = str(vres[1] or "consent_required") if isinstance(vres, tuple) else "consent_required"
                if not ok_v and err_code == "consent_required":
                    _forget(sid)
                    self._send(
                        {"error": "Recording consent required before listening.", "code": "consent_required"},
                        403,
                    )
                    return
            if route == "speak":
                self._speak(str(body.get("text") or "").strip())
                return
            if route == "suggest":
                started = time.time()
                try:
                    out = suggest(body.get("context") if isinstance(body.get("context"), dict) else None,
                                  body.get("already") if isinstance(body.get("already"), list) else None)
                except Exception as exc:  # noqa: BLE001
                    self._send({"suggestions": [], "error": str(exc)[:160]})
                    return
                out["seconds"] = round(time.time() - started, 2)
                self._send(out)
                return
            if route == "sync":
                # The customer's emails (Gmail) and chats (WhatsApp Business) fetched by the connectors, when the
                # company has connected them (reonic/connectors.py), and filed like a pasted conversation.
                from reonic import connectors

                started = time.time()
                note = str(body.get("client_context_md") or "")
                try:
                    got = connectors.conversations(note)
                    facts: list = []
                    for source, text in got["texts"].items():
                        for fact in import_facts(text, source, note)["facts"]:
                            facts.append(dict(fact, source=source))
                    self._send({"configured": got["configured"], "contacts": got["contacts"], "errors": got["errors"],
                                "fetched": {k: len(v) for k, v in got["texts"].items()}, "facts": facts,
                                "seconds": round(time.time() - started, 2)})
                except Exception as exc:  # noqa: BLE001
                    self._send({"configured": {"gmail": False, "whatsapp": False}, "facts": [], "error": str(exc)[:160]})
                return
            if route == "import":
                started = time.time()
                try:
                    out = import_facts(str(body.get("text") or ""), str(body.get("source") or ""), str(body.get("client_context_md") or ""))
                except Exception as exc:  # noqa: BLE001
                    self._send({"facts": [], "summary": "", "error": str(exc)[:160]})
                    return
                out["seconds"] = round(time.time() - started, 2)
                self._send(out)
                return
            if route == "agent":
                started = time.time()
                said = str(body.get("text") or "").strip()
                if not said:
                    self._send({"error": "Missing text"}, 400)
                    return
                history = body.get("history") if isinstance(body.get("history"), list) else None
                context = body.get("context") if isinstance(body.get("context"), dict) else None
                if body.get("stream") is True:
                    # One JSON object per line: a stage line as soon as a web search starts, then the answer.
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()

                    def emit(obj: dict) -> None:
                        self.wfile.write(json.dumps(obj).encode("utf-8") + b"\n")
                        self.wfile.flush()

                    try:
                        out = agent(said, history, context, on_stage=emit)
                    except Exception as exc:  # noqa: BLE001
                        out = {"say": "I couldn't answer that just now.", "text": "", "error": str(exc)[:160]}
                    out["seconds"] = round(time.time() - started, 2)
                    try:
                        emit(out)
                    except Exception:  # noqa: BLE001
                        pass
                    return
                try:
                    out = agent(said, history, context)
                except Exception as exc:  # noqa: BLE001
                    self._send({"say": "I couldn't answer that just now.", "text": "", "error": str(exc)[:160]})
                    return
                out["seconds"] = round(time.time() - started, 2)
                self._send(out)
                return
            if route == "own":
                started = time.time()
                raw = str(body.get("data_url") or "")
                try:
                    image = base64.b64decode(raw.split(",", 1)[1] if raw.startswith("data:") else raw)
                except Exception:
                    image = b""
                if not image or len(image) > 3 * 1024 * 1024:
                    self._send({"error": "Missing or too large data_url (JPEG, at most 3 MB)"}, 400)
                    return
                try:
                    out = own_line(body.get("lines") or [], image)
                except Exception as exc:  # noqa: BLE001
                    self._send({"id": "", "shows": "", "error": str(exc)[:160]})
                    return
                out["seconds"] = round(time.time() - started, 2)
                self._send(out)
                return
            if route == "settled":
                try:
                    self._send(settled(body.get("conflicts") or [], body.get("lines") or []))
                except Exception as exc:  # noqa: BLE001
                    self._send({"results": [], "error": str(exc)[:160]})
                return
            if route == "assist":
                text = str(body.get("text") or "").strip()
                if len(text.split()) < 4:
                    self._send({"need": False})
                    return
                started = time.time()
                try:
                    out = assist(
                        text,
                        str(body.get("context") or ""),
                        body.get("threads") if isinstance(body.get("threads"), list) else None,
                        {"company": body.get("company_context_md"), "client": body.get("client_context_md")},
                    )
                except Exception as exc:  # noqa: BLE001
                    self._send({"need": False, "error": str(exc)[:160]})
                    return
                out["seconds"] = round(time.time() - started, 2)
                self._send(out)
                return
            try:
                wav = base64.b64decode(str(body.get("audio_base64") or ""))
            except Exception:
                wav = b""
            if len(wav) < 2_000:
                self._send({"error": "Missing audio_base64 (16 kHz mono WAV)"}, 400)
                return
            if len(wav) > MAX_WAV_BYTES:
                self._send({"error": "Audio piece too long"}, 413)
                return
            started = time.time()
            try:
                speech = has_speech(wav)
            except BadAudio:
                self._send({"error": "Audio must be a 16-bit PCM WAV (16 kHz mono)", "code": "bad_audio"}, 400)
                return
            if not speech:
                # No speech in the piece: neither model is called, nothing can be invented.
                self._send({"text": "", "seconds": round(time.time() - started, 2), "speaker": None,
                            "voice_score": None, "model": None, "no_speech": True})
                return
            # The words (the visit's live session, else a normal request) and the voice print (speaker model) are worked out side by side; the visit's
            # voice prints change only here, on this thread, and only when the piece came back with words.
            printed: dict = {}
            worker = threading.Thread(target=lambda: printed.update(vp=_print(wav)), daemon=True)
            worker.start()
            path_taken = "request"
            try:
                if transcribe_fn is None:
                    try:
                        text = transcribe_live(sid, wav)
                        path_taken = "live"
                    except Exception:
                        text = _transcribe(wav, str(body.get("context") or ""))
                else:
                    text = _transcribe(wav, str(body.get("context") or ""))
                text = _clean(text)
            except Exception as exc:  # noqa: BLE001
                self._send({"error": f"Speech to text unavailable: {str(exc)[:160]}"}, 503)
                return
            out = {"text": text, "seconds": 0.0, "speaker": None, "voice_score": None, "model": LIVE_MODEL if path_taken == "live" else MODEL, "path": path_taken}
            if text:
                worker.join(timeout=20)
                # A piece recorded while the app's own voice was playing is written down, but its voice is not
                # used: it is the agent's, not a person's.
                voice = {} if body.get("own_voice") is True else (_assign(sid, printed.get("vp")) if "vp" in printed else {})
                out.update({k: v for k, v in voice.items() if k in ("speaker", "voice_score", "voice_error")})
            out["seconds"] = round(time.time() - started, 2)
            self._send(out)

    return Handler


Handler = make_handler()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--engine-url", default=DEFAULT_ENGINE_URL)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(engine_url=args.engine_url))
    print(
        f"Speech-to-text relay ({MODEL}, token_gate={_require_token_enabled()}, engine={args.engine_url}) "
        f"listening on http://{args.host}:{args.port}",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
