"""
Re-created audio of a call from its transcript (for calls made before call recording existed).

Only for calls made BEFORE call recording went live (RECORDING_STARTED); newer calls have
their own recording and are never re-created.

This is NOT the original call: every transcript line is spoken again with text-to-speech
(the bot's lines in the agent's voice, the customer's lines in a different voice) and joined
into one WAV file. The portal labels it as re-created.

  - Made only when someone asks for it (button in Reports), then kept in S3
    (transcript-audio/<conversation_id>.wav) and the `transcript_audio` collection, so each
    call is converted once.
  - System notes in the transcript ("System: The customer has been silent ...") are skipped.
  - Limits keep the cost down: at most MAX_LINES lines and MAX_CHARS characters per call.
"""
import asyncio
import base64
import io
import logging
import re
import wave
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Tuple

from core.call_recorder import LINK_SECONDS, SAMPLE_RATE, _db, _s3

logger = logging.getLogger(__name__)

COLLECTION = "transcript_audio"
IST = timezone(timedelta(hours=5, minutes=30))
# Call recording (core/call_recorder.py) went live on 3 Dec 2026 ~10:35 IST. Only earlier calls
# can be re-created from their transcript.
RECORDING_STARTED = datetime(2026, 12, 3, 10, 40, tzinfo=IST)
MAX_LINES = 80
MAX_CHARS = 8000
CHUNK_CHARS = 450  # text sent to the voice service per request
GAP_BETWEEN_LINES = 0.45  # seconds of silence between two lines
PARALLEL_REQUESTS = 3

LANGUAGE_CODES = {
    "en": "en-IN", "hi": "hi-IN", "te": "te-IN", "ta": "ta-IN", "kn": "kn-IN", "ml": "ml-IN",
    "mr": "mr-IN", "bn": "bn-IN", "gu": "gu-IN", "pa": "pa-IN", "od": "od-IN", "or": "od-IN",
}

_locks: Dict[str, asyncio.Lock] = {}


def _lock(cid: str) -> asyncio.Lock:
    if cid not in _locks:
        _locks[cid] = asyncio.Lock()
    return _locks[cid]


def call_time(value: Any):
    """A call's timestamp (ISO text, epoch seconds or datetime) as an aware datetime, or None."""
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=IST)
        if isinstance(value, str) and value.strip():
            v = value.strip()
            if re.fullmatch(r"\d+(\.\d+)?", v):
                return datetime.fromtimestamp(float(v), tz=timezone.utc)
            d = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return d if d.tzinfo else d.replace(tzinfo=IST)
    except Exception:
        return None
    return None


def before_recording(details: Dict[str, Any]) -> bool:
    """True when the call was made before call recording went live (unknown time counts as old)."""
    t = call_time(details.get("timestamp") or details.get("created_at") or details.get("createdAt"))
    return t is None or t < RECORDING_STARTED


def spoken_lines(transcript: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """(role, text) pairs to speak: 'bot' or 'customer'; system notes and empty lines dropped."""
    out: List[Tuple[str, str]] = []
    total = 0
    for m in transcript or []:
        text = str(m.get("msg") or m.get("text") or m.get("content") or "").strip()
        if not text or text.lower().startswith("system:"):
            continue
        role = "bot" if str(m.get("role") or "").lower() in ("bot", "assistant", "agent", "model") else "customer"
        if total + len(text) > MAX_CHARS or len(out) >= MAX_LINES:
            break
        total += len(text)
        out.append((role, text))
    return out


def chunks(text: str, size: int = CHUNK_CHARS) -> List[str]:
    """Splits long text at sentence ends so each request stays small."""
    if len(text) <= size:
        return [text]
    parts, cur = [], ""
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        while len(sentence) > size:
            parts.append(sentence[:size])
            sentence = sentence[size:]
        if len(cur) + len(sentence) + 1 > size and cur:
            parts.append(cur)
            cur = sentence
        else:
            cur = f"{cur} {sentence}".strip()
    if cur:
        parts.append(cur)
    return parts


def to_pcm(audio: bytes) -> bytes:
    """The voice service returns 16 kHz 16-bit mono, either raw or as a WAV file."""
    if audio[:4] == b"RIFF":
        with wave.open(io.BytesIO(audio)) as w:
            return w.readframes(w.getnframes())
    return audio


def build_wav(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return buf.getvalue()


MALE_CUSTOMER_VOICES = ("rahul", "rohan")
FEMALE_CUSTOMER_VOICES = ("priya", "neha")


def voices(agent: Dict[str, Any], customer_gender: str = "") -> Tuple[str, str, str]:
    """(bot speaker, customer speaker, language code) for the agent. customer_gender: male | female."""
    try:
        from core.modular_sales_bot import sanitize_sarvam_speaker
        bot = sanitize_sarvam_speaker(agent.get("voiceId") or (agent.get("voiceConfiguration") or {}).get("voiceId"))
    except Exception:
        bot = "anushka"
    pool = MALE_CUSTOMER_VOICES if str(customer_gender).lower() == "male" else FEMALE_CUSTOMER_VOICES
    if not customer_gender:
        customer = "rahul" if bot == "priya" else "priya"
    else:
        customer = pool[1] if pool[0] == bot else pool[0]  # always different from the agent's voice
    lang = agent.get("language") or ((agent.get("languages") or ["en"])[0])
    lang = str(lang or "en").strip()
    code = lang if "-" in lang else LANGUAGE_CODES.get(lang.lower()[:2], "en-IN")
    return bot, customer, code


async def _agent_config(details: Dict[str, Any]) -> Dict[str, Any]:
    db = _db()
    ids = [details.get(k) for k in ("agent_mongo_id", "agentId", "agent_id") if details.get(k)]
    if db is None or not ids:
        return {}
    from bson import ObjectId
    conds: List[Dict[str, Any]] = [{"agentId": {"$in": ids}}, {"_id": {"$in": ids}}]
    oids = [ObjectId(i) for i in ids if ObjectId.is_valid(str(i))]
    if oids:
        conds.append({"_id": {"$in": oids}})
    for coll in ("exotel_agents", "modernexotelaiagents"):
        try:
            doc = await db[coll].find_one({"$or": conds})
            if doc:
                return doc
        except Exception:
            continue
    return {}


async def _speak(client, text: str, speaker: str, code: str) -> bytes:
    from config import Config
    kwargs: Dict[str, Any] = {
        "text": text, "language_code": code, "speaker": speaker, "model": Config.SARVAM_MODEL,
        "output_audio_codec": "linear16", "speech_sample_rate": SAMPLE_RATE,
    }
    pace = getattr(Config, "SARVAM_PACE", None)
    if pace:
        kwargs["pace"] = pace
    response = await client.text_to_speech.convert(**kwargs)
    if not response or not response.audios:
        return b""
    return to_pcm(base64.b64decode(response.audios[0]))


def _links(s3, bucket: str, key: str, name: str) -> Dict[str, str]:
    play = s3.generate_presigned_url(
        "get_object", Params={"Bucket": bucket, "Key": key, "ResponseContentType": "audio/wav"},
        ExpiresIn=LINK_SECONDS)
    download = s3.generate_presigned_url(
        "get_object", Params={"Bucket": bucket, "Key": key, "ResponseContentType": "audio/wav",
                              "ResponseContentDisposition": f'attachment; filename="{name}.wav"'},
        ExpiresIn=LINK_SECONDS)
    return {"audioUrl": play, "downloadUrl": download}


async def recreated_audio(conversation_id: str, transcript: List[Dict[str, Any]],
                          details: Dict[str, Any], client=None, customer_gender: str = "",
                          remake: bool = False) -> Dict[str, Any]:
    """Returns {audioUrl, downloadUrl, lines, seconds, recreated: True}; makes the file the first time."""
    cid = str(conversation_id).strip()
    s3, bucket = _s3()
    db = _db()
    if s3 is None or db is None or not bucket:
        raise RuntimeError("Storage is not configured.")
    name = f"call-{cid}"  # same file name as a real recording
    async with _lock(cid):
        done = await db[COLLECTION].find_one({"conversation_id": cid})
        if done and done.get("s3_key") and not remake:
            return {**_links(s3, bucket, done["s3_key"], name), "lines": done.get("lines"),
                    "seconds": done.get("seconds"), "recreated": True}

        if not before_recording(details):
            raise ValueError("This call was made after call recording started, so it has its own recording.")
        lines = spoken_lines(transcript)
        if not lines:
            raise ValueError("This call has no transcript to convert.")
        bot_voice, customer_voice, code = voices(await _agent_config(details), customer_gender)
        if client is None:
            from config import Config
            from sarvamai import AsyncSarvamAI
            client = AsyncSarvamAI(api_subscription_key=Config.SARVAM_API_KEY)

        sem = asyncio.Semaphore(PARALLEL_REQUESTS)

        async def one(role: str, text: str) -> bytes:
            voice = bot_voice if role == "bot" else customer_voice
            out = b""
            for part in chunks(text):
                async with sem:
                    try:
                        out += await _speak(client, part, voice, code)
                    except Exception as e:
                        logger.warning(f"⚠️ [TranscriptAudio] {cid}: a line could not be spoken: {e}")
            return out

        pieces = await asyncio.gather(*(one(r, t) for r, t in lines))
        gap = b"\x00\x00" * int(SAMPLE_RATE * GAP_BETWEEN_LINES)
        pcm = gap.join(p for p in pieces if p)
        if not pcm:
            raise RuntimeError("The voice service did not return audio.")
        wav = build_wav(pcm)
        seconds = round(len(pcm) / (SAMPLE_RATE * 2), 1)
        key = f"transcript-audio/{cid}.wav"
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: s3.put_object(Bucket=bucket, Key=key, Body=wav, ContentType="audio/wav"))
        await db[COLLECTION].update_one(
            {"conversation_id": cid},
            {"$set": {"conversation_id": cid, "s3_key": key, "lines": len(lines), "seconds": seconds,
                      "bot_voice": bot_voice, "customer_voice": customer_voice, "language": code,
                      "created_at": datetime.now(timezone.utc)}},
            upsert=True,
        )
        logger.info(f"🔁 [TranscriptAudio] made {key} ({len(lines)} lines, {seconds}s)")
        return {**_links(s3, bucket, key, name), "lines": len(lines), "seconds": seconds, "recreated": True}
