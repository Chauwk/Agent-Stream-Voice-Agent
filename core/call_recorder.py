"""
Call recording for phone (SIP) calls - incoming and outgoing - of the AI voice agents.

How it works
  - core/sip_server.py hands every 20 ms audio frame to the call's CallRecorder:
    the caller's frame (onFrameReceived) and the frame played back to the caller
    (onFrameRequested, the bot's voice or silence). Both are 16 kHz 16-bit mono and come
    from the same media clock, so frame N of each side happened at the same moment.
  - When the call ends (cleanup_call) both sides are mixed into one mono WAV file,
    uploaded to the private S3 bucket (the one already used for knowledge-base files)
    and recorded in the `call_recordings` collection:
        { call_id, outbound_call_sid, s3_key, duration_seconds, bytes, created_at }
  - The reports API (routes/crm_routes.py) looks up recordings for the rows it returns and
    adds short-lived links: recordingUrl (play) and recordingDownloadUrl (save as file).

Switch: env CALL_RECORDING (default true). The older CONVERSATION_RECORDING setting (2025, from an
earlier feature) is NOT used, so an old "false" on a server cannot silently turn recording off.
Status: recording_status() (GET /api/v1/calls/recording-status) shows whether recording is on, how
many recordings were saved, the latest one and the last events/errors - checkable without server access.
Calls longer than MAX_RECORDING_SECONDS keep only their first MAX_RECORDING_SECONDS.
"""
import asyncio
import io
import logging
import os
import wave
from collections import deque
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2  # 16-bit
MAX_RECORDING_SECONDS = 30 * 60
MIN_RECORDING_SECONDS = 1
LINK_SECONDS = 12 * 60 * 60  # play/download links stay valid for 12 hours
COLLECTION = "call_recordings"
_MAX_BYTES = MAX_RECORDING_SECONDS * SAMPLE_RATE * SAMPLE_WIDTH


# Last recording events (started / ending / saving / saved / skipped / failed), newest last
_events: deque = deque(maxlen=30)
# Save tasks in progress: asyncio keeps only a weak reference to a task, so without this a save can
# be garbage-collected mid-way and silently never finish.
_save_tasks: set = set()


def keep_task(task: "asyncio.Task") -> "asyncio.Task":
    _save_tasks.add(task)
    task.add_done_callback(_save_tasks.discard)
    return task


def note(event: str, call_id: Any = "", detail: str = "") -> None:
    _events.append({"at": datetime.now(timezone.utc).isoformat(), "event": event,
                    "call_id": call_key(call_id), "detail": str(detail)[:300]})


def recording_enabled() -> bool:
    return os.getenv("CALL_RECORDING", "true").strip().lower() not in ("false", "0", "no", "off")


class CallRecorder:
    """Collects both sides of one call. add_* are called from the PJSIP media thread."""

    def __init__(self) -> None:
        self.caller = bytearray()
        self.bot = bytearray()
        self.started_at = datetime.now(timezone.utc)

    def add_caller(self, pcm: bytes) -> None:
        if len(self.caller) < _MAX_BYTES:
            self.caller += pcm

    def add_bot(self, pcm: bytes) -> None:
        if len(self.bot) < _MAX_BYTES:
            self.bot += pcm

    def seconds(self) -> float:
        return max(len(self.caller), len(self.bot)) / (SAMPLE_RATE * SAMPLE_WIDTH)


def build_wav(caller: bytes, bot: bytes) -> bytes:
    """Mixes the two sides (same clock, frame by frame) into one mono 16 kHz WAV."""
    import numpy as np

    a = np.frombuffer(bytes(caller[: len(caller) - len(caller) % 2]), dtype=np.int16).astype(np.int32)
    b = np.frombuffer(bytes(bot[: len(bot) - len(bot) % 2]), dtype=np.int16).astype(np.int32)
    n = max(len(a), len(b))
    if len(a) < n:
        a = np.pad(a, (0, n - len(a)))
    if len(b) < n:
        b = np.pad(b, (0, n - len(b)))
    mixed = np.clip(a + b, -32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(SAMPLE_WIDTH)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(mixed.tobytes())
    return buf.getvalue()


def call_key(call_id: Any) -> str:
    """Same key the reports use for a call (routes/crm_routes.py)."""
    return str(call_id or "").split("@")[0].strip()


def _s3():
    """(client, bucket) of the private bucket already used for knowledge-base files."""
    try:
        from routes.agent_routes import rag_manager
        if rag_manager.s3_client and rag_manager.bucket_name:
            return rag_manager.s3_client, rag_manager.bucket_name
    except Exception as e:
        logger.warning(f"⚠️ [Recording] S3 not available: {e}")
    return None, None


def _db():
    from core.mongo_manager import mongo_db
    if mongo_db.client is None:
        return None
    return mongo_db.client.get_default_database()


async def save_recording(call_id: str, recorder: Optional[CallRecorder], outbound_call_sid: Optional[str] = None,
                         meta: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Builds the WAV, uploads it and records it. Never raises. Returns the S3 key."""
    key_id = call_key(call_id)
    if recorder is None or not key_id:
        return None
    seconds = recorder.seconds()
    caller_s = len(recorder.caller) / (SAMPLE_RATE * SAMPLE_WIDTH)
    bot_s = len(recorder.bot) / (SAMPLE_RATE * SAMPLE_WIDTH)
    if seconds < MIN_RECORDING_SECONDS:
        logger.warning(f"⚠️ [Recording] not saved for {key_id}: only {seconds:.1f}s of audio "
                       f"(caller {caller_s:.1f}s, agent {bot_s:.1f}s)")
        note("skipped", key_id, f"too short: caller {caller_s:.1f}s, agent {bot_s:.1f}s")
        return None
    note("saving", key_id, f"{seconds:.0f}s")
    s3, bucket = _s3()
    db = _db()
    if s3 is None or db is None:
        logger.warning(f"⚠️ [Recording] not saved for {key_id}: storage or database not configured")
        note("failed", key_id, f"storage configured: {s3 is not None}, database: {db is not None}")
        return None
    try:
        loop = asyncio.get_running_loop()
        caller, bot = bytes(recorder.caller), bytes(recorder.bot)
        wav = await loop.run_in_executor(None, build_wav, caller, bot)
        day = recorder.started_at
        s3_key = f"call-recordings/{day:%Y/%m/%d}/{key_id}.wav"
        await loop.run_in_executor(
            None, lambda: s3.put_object(Bucket=bucket, Key=s3_key, Body=wav, ContentType="audio/wav"))
        await db[COLLECTION].update_one(
            {"call_id": key_id},
            {"$set": {
                "call_id": key_id,
                "outbound_call_sid": outbound_call_sid or None,
                "s3_key": s3_key,
                "duration_seconds": round(seconds, 1),
                "bytes": len(wav),
                "created_at": datetime.now(timezone.utc),
                **{k: v for k, v in (meta or {}).items() if v},
            }},
            upsert=True,
        )
        logger.info(f"🎙️ [Recording] saved {key_id} ({seconds:.0f}s, {len(wav) // 1024} KB) -> {s3_key}")
        note("saved", key_id, f"{seconds:.0f}s (caller {caller_s:.0f}s, agent {bot_s:.0f}s), {len(wav) // 1024} KB")
        return s3_key
    except Exception as e:
        logger.error(f"❌ [Recording] save failed for {key_id}: {e}")
        note("failed", key_id, f"{type(e).__name__}: {e}")
        return None


def _links(s3, bucket: str, s3_key: str, name: str) -> Dict[str, str]:
    play = s3.generate_presigned_url(
        "get_object", Params={"Bucket": bucket, "Key": s3_key, "ResponseContentType": "audio/wav"},
        ExpiresIn=LINK_SECONDS)
    download = s3.generate_presigned_url(
        "get_object", Params={"Bucket": bucket, "Key": s3_key, "ResponseContentType": "audio/wav",
                              "ResponseContentDisposition": f'attachment; filename="{name}.wav"'},
        ExpiresIn=LINK_SECONDS)
    return {"recordingUrl": play, "recordingDownloadUrl": download}


async def attach_recording_links(leads: Iterable[Dict[str, Any]]) -> None:
    """Adds recordingUrl / recordingDownloadUrl to report rows that have a saved recording.
    Rows that already carry a recordingUrl are left as they are."""
    rows: List[Dict[str, Any]] = [l for l in leads if not l.get("recordingUrl") and l.get("conversationId")]
    if not rows:
        return
    s3, bucket = _s3()
    db = _db()
    if s3 is None or db is None or not bucket:
        return
    ids = list({str(r["conversationId"]) for r in rows})
    try:
        found: Dict[str, str] = {}
        async for doc in db[COLLECTION].find(
                {"$or": [{"call_id": {"$in": ids}}, {"outbound_call_sid": {"$in": ids}}]},
                {"call_id": 1, "outbound_call_sid": 1, "s3_key": 1}):
            for k in (doc.get("call_id"), doc.get("outbound_call_sid")):
                if k and doc.get("s3_key"):
                    found[str(k)] = doc["s3_key"]
        for r in rows:
            key = found.get(str(r["conversationId"]))
            if key:
                r.update(_links(s3, bucket, key, f"call-{r['conversationId']}"))
    except Exception as e:
        logger.warning(f"⚠️ [Recording] could not attach links: {e}")


async def attach_call_recordings(calls: Iterable[Dict[str, Any]]) -> None:
    """Campaign results: adds recordingUrl / recordingDownloadUrl to calls (matched by call_sid)
    that have a saved recording. Calls without one are left as they are."""
    rows: List[Dict[str, Any]] = [c for c in calls if c.get("call_sid")]
    if not rows:
        return
    s3, bucket = _s3()
    db = _db()
    if s3 is None or db is None or not bucket:
        return
    sids = list({str(r["call_sid"]) for r in rows})
    found: Dict[str, str] = {}
    async for doc in db[COLLECTION].find(
            {"$or": [{"outbound_call_sid": {"$in": sids}}, {"call_id": {"$in": sids}}]},
            {"call_id": 1, "outbound_call_sid": 1, "s3_key": 1}):
        for k in (doc.get("outbound_call_sid"), doc.get("call_id")):
            if k and doc.get("s3_key"):
                found[str(k)] = doc["s3_key"]
    for r in rows:
        key = found.get(str(r["call_sid"]))
        if key:
            r.update(_links(s3, bucket, key, f"call-{r['call_sid']}"))


async def recording_status() -> Dict[str, Any]:
    """Is recording working? (no audio, no links - just facts)"""
    s3, bucket = _s3()
    db = _db()
    out: Dict[str, Any] = {
        "recording_enabled": recording_enabled(),
        "CALL_RECORDING": os.getenv("CALL_RECORDING", "(not set: on)"),
        "old_CONVERSATION_RECORDING_ignored": os.getenv("CONVERSATION_RECORDING", "(not set)"),
        "storage_configured": bool(s3 is not None and bucket),
        "database_connected": db is not None,
        "recordings_saved_total": None,
        "latest_saved": None,
        "recent_events_since_restart": list(_events)[-15:],
    }
    if db is not None:
        try:
            out["recordings_saved_total"] = await db[COLLECTION].count_documents({})
            latest = await db[COLLECTION].find_one({}, sort=[("created_at", -1)])
            if latest:
                out["latest_saved"] = {"call_id": latest.get("call_id"),
                                       "duration_seconds": latest.get("duration_seconds"),
                                       "created_at": str(latest.get("created_at"))}
        except Exception as e:
            out["database_error"] = str(e)[:200]
    return out
