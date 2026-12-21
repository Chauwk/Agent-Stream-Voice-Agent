"""
Auto-dialer for outbound campaigns started with "Auto-redial" switched on.
Every other campaign works exactly as before.

1. Contacts       One record per (campaign, person). The person is found by a cleaned phone key,
                  so "+91 98765 43210" and "9876543210" are the same person. Every call and its
                  result is appended to that record.
2. Auto-redial    Not answered (no-answer / busy / failed / canceled) -> call again after the
                  campaign's interval. Max MAX_ATTEMPTS calls, the first call included.
                  Answered ("completed") -> stop.
3. Calling hours  Set per campaign in the portal (default 10:00-19:00 India time), always inside
                  10:00-21:00. Calls only START inside the hours; a time outside moves to the
                  next allowed time (6 PM + 3 h -> next day start). A campaign started outside
                  its hours waits (queued) until the start time.
                  The gap between calls and the number of calls are also set per campaign.
4. Callbacks      In an auto-redial call, if the person says "call me later", the AI asks for a
                  time and calls the schedule_callback tool. The callback is kept separately
                  (auto_dialer_callbacks), is called FIRST when due, does not use up one of the
                  4 calls, and replaces any pending retry. A missed callback continues with
                  the normal retry rules.
Safety            Each due call is claimed with one atomic update (no double calls, even after a
                  restart or with several workers); calls are paced; calls whose result never
                  arrived are re-checked with the provider; a long call in progress is never
                  treated as failed.

Collections
  auto_dialer_campaigns  { campaign_id, enterprise_id, agent_id, campaign_name, retry_interval_minutes,
                           max_attempts, window_start_minute, window_end_minute, paused }
  auto_dialer_contacts   { campaign_id, enterprise_id, agent_id, campaign_name, phone, phone_key,
                           customer_name, context, attempts[], earlier_attempts[], attempt_count,
                           status, next_attempt_at, callback_at, callback_note, last_outcome }
  auto_dialer_callbacks  { contact_id, campaign_id, enterprise_id, agent_id, phone, phone_key,
                           customer_name, scheduled_at, note, from_call_sid, call_sid, status }
"""
import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

logger = logging.getLogger(__name__)

# ---- rules ------------------------------------------------------------------
IST = timezone(timedelta(hours=5, minutes=30))  # India has no daylight saving
# Calling hours are chosen per campaign, always inside these hard limits (minutes from midnight).
# TEMP (testing): calls allowed at any time of day. Normal limits: 10 * 60 (10:00 AM) and 21 * 60 (9:00 PM).
EARLIEST_MINUTE = 0  # 12:00 AM
LATEST_MINUTE = 23 * 60 + 59  # 11:59 PM
MIN_WINDOW_MINUTES = 30
DEFAULT_WINDOW = (10 * 60, 19 * 60)  # 10 AM - 7 PM
MAX_ATTEMPTS = 4  # default
MAX_ATTEMPTS_LIMIT = 10
DEFAULT_INTERVAL_MINUTES = 180
MIN_INTERVAL_MINUTES = 2
MAX_INTERVAL_MINUTES = 24 * 60
CALLBACK_MAX_DAYS = 14

ANSWERED = {"completed"}
VOICEMAIL = "voicemail"  # the line was "answered" by voicemail / a network recording -> not answered
NO_REPLY = "no-reply"  # the line connected but the customer never said anything -> not answered
NOT_ANSWERED = {"no-answer", "busy", "failed", "canceled", "cancelled", VOICEMAIL, NO_REPLY}

# A connected call is only a real answer when the customer spoke. The saved conversation
# (written when the AI session ends) is checked; until it exists the call counts as answered.
REPLY_CHECK_MINUTES = 30  # look for the conversation this long after the call was marked answered
CALL_LOGS = "Agent_Stream_CallsLogs"

# Voicemail and operator recordings heard at the start of an auto-redial call. The phone network
# reports these calls as "completed" (connected), so they are recognised from what is said.
VOICEMAIL_LISTEN_SECONDS = 45
VOICEMAIL_PHRASES = (
    "record your message", "recording your message", "please record", "after the tone", "after the beep",
    "at the tone", "leave a message", "leave your message", "voicemail", "voice mail", "mailbox",
    "finished recording", "when you have finished", "you may hang up", "is not answering", "please try again later",
    "try after some time",
    "switched off", "not reachable", "out of coverage", "out of network", "currently unavailable",
    "you are calling is busy", "you have called is busy", "you are calling is not available",
    "you have called is not available", "you have dialled", "you have dialed", "does not exist",
    "number is busy",
    # Hindi (spoken / Devanagari) operator messages
    "pahunch se bahar", "jis number", "switch off hai", "uplabdh nahi", "पहुंच से बाहर", "जिस नंबर",
    "स्विच ऑफ", "संदेश रिकॉर्ड",
) 


def looks_like_voicemail(text: Any) -> bool:
    t = re.sub(r"\s+", " ", str(text or "").lower())
    return any(p in t for p in VOICEMAIL_PHRASES)

TICK_SECONDS = 60
MAX_CALLS_PER_TICK = 20
SECONDS_BETWEEN_CALLS = 3
# Exotel's status callback does not always reach this server, so the result of every
# auto-redial call still "calling" is fetched from Exotel about once a minute.
STATUS_CHECK_EVERY_SECONDS = 60
GIVE_UP_AFTER_MINUTES = 120  # still nothing -> treat the call as failed

# contact statuses
QUEUED = "queued"  # waiting for its first call (campaign started outside calling hours)
CALLING = "calling"
ANSWERED_S = "answered"
RETRY = "retry_scheduled"
CALLBACK_S = "callback_scheduled"
PAUSED = "paused"
EXHAUSTED = "exhausted"
CANCELLED = "cancelled"
FINISHED = (ANSWERED_S, EXHAUSTED, CANCELLED)
WAITING = (RETRY, QUEUED, PAUSED, CALLBACK_S)

# callback statuses
CB_SCHEDULED, CB_CALLING, CB_DONE, CB_MISSED, CB_CANCELLED, CB_REPLACED = (
    "scheduled", "calling", "done", "missed", "cancelled", "replaced",
)


def _db():
    from core.mongo_manager import mongo_db

    if mongo_db.client is None:
        return None
    return mongo_db.client.get_default_database()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(v: Any) -> Any:
    """Mongo returns naive UTC datetimes."""
    if isinstance(v, datetime) and v.tzinfo is None:
        return v.replace(tzinfo=timezone.utc)
    return v


# ---- phone numbers ----------------------------------------------------------
def clean_phone_cell(value: Any) -> str:
    """A phone number from a CSV/Excel cell as plain text.
    Excel stores numbers as floats: 919876543210 -> "919876543210.0" or "9.19876543210E11"."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    s = str(value).strip()
    if re.fullmatch(r"\d+\.0+", s):
        return s.split(".")[0]
    if re.fullmatch(r"\d+(\.\d+)?[eE]\+?\d+", s):
        try:
            d = Decimal(s)
            if d == d.to_integral_value():
                return str(int(d))
        except InvalidOperation:
            pass
    return s


def phone_key(phone: Any) -> str:
    """The same person across formats: '+91 98765 43210', '09876543210', '9876543210' -> '9876543210'."""
    digits = re.sub(r"\D", "", clean_phone_cell(phone))
    if len(digits) == 12 and digits.startswith("91"):
        return digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        return digits[1:]
    return digits


# ---- calling hours ----------------------------------------------------------
Window = Tuple[int, int]  # (start, end) in minutes from midnight, India time


def clamp_interval(minutes: Optional[int]) -> int:
    try:
        m = int(minutes or DEFAULT_INTERVAL_MINUTES)
    except (TypeError, ValueError):
        m = DEFAULT_INTERVAL_MINUTES
    return max(MIN_INTERVAL_MINUTES, min(MAX_INTERVAL_MINUTES, m))


def clamp_attempts(n: Any) -> int:
    try:
        v = int(n or MAX_ATTEMPTS)
    except (TypeError, ValueError):
        v = MAX_ATTEMPTS
    return max(1, min(MAX_ATTEMPTS_LIMIT, v))


def parse_hhmm(value: Any) -> Optional[int]:
    """'09:30' / '9:30' -> 570 minutes from midnight."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value or ""))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return None
    return h * 60 + mi


def fmt_minute(m: int) -> str:
    """570 -> '9:30 AM'."""
    h, mi = divmod(int(m), 60)
    return f"{(h % 12) or 12}:{mi:02d} {'AM' if h < 12 else 'PM'}"


def window_text(win: Window) -> str:
    return f"{fmt_minute(win[0])} - {fmt_minute(win[1])}"


def make_settings(retry_interval_minutes: Any = None, max_attempts: Any = None,
                  window_start: Any = None, window_end: Any = None) -> Dict[str, Any]:
    """Validates the portal's auto-redial settings. Raises ValueError with a readable message."""
    if retry_interval_minutes not in (None, ""):
        try:
            iv = int(retry_interval_minutes)
        except (TypeError, ValueError):
            raise ValueError("The gap between calls must be a number of minutes.")
        if not MIN_INTERVAL_MINUTES <= iv <= MAX_INTERVAL_MINUTES:
            raise ValueError(f"The gap between calls must be between {MIN_INTERVAL_MINUTES} minutes and 24 hours.")
    else:
        iv = DEFAULT_INTERVAL_MINUTES
    if max_attempts not in (None, ""):
        try:
            att = int(max_attempts)
        except (TypeError, ValueError):
            raise ValueError("The number of calls must be a number.")
        if not 1 <= att <= MAX_ATTEMPTS_LIMIT:
            raise ValueError(f"The number of calls per number must be between 1 and {MAX_ATTEMPTS_LIMIT}.")
    else:
        att = MAX_ATTEMPTS
    start = DEFAULT_WINDOW[0] if window_start in (None, "") else parse_hhmm(window_start)
    end = DEFAULT_WINDOW[1] if window_end in (None, "") else parse_hhmm(window_end)
    if start is None or end is None:
        raise ValueError("Calling hours must be times like 09:30.")
    if start < EARLIEST_MINUTE or end > LATEST_MINUTE:
        raise ValueError(f"Calling hours must be between {fmt_minute(EARLIEST_MINUTE)} and {fmt_minute(LATEST_MINUTE)}.")
    if end - start < MIN_WINDOW_MINUTES:
        raise ValueError("The calling end time must be at least 30 minutes after the start time.")
    return {"retry_interval_minutes": iv, "max_attempts": att, "window": (start, end)}


def window_of(cmp: Optional[Dict[str, Any]]) -> Window:
    """A campaign's calling hours (old campaigns: 10 AM - 7 PM), always inside 10 AM - 9 PM."""
    cmp = cmp or {}
    start, end = cmp.get("window_start_minute"), cmp.get("window_end_minute")
    if not isinstance(start, int) or not isinstance(end, int):
        return DEFAULT_WINDOW
    start, end = max(EARLIEST_MINUTE, start), min(LATEST_MINUTE, end)
    return (start, end) if end - start >= MIN_WINDOW_MINUTES else DEFAULT_WINDOW


def _minute_of(dt: datetime) -> int:
    local = dt.astimezone(IST)
    return local.hour * 60 + local.minute


def in_window(dt: datetime, win: Window = DEFAULT_WINDOW) -> bool:
    return win[0] <= _minute_of(dt) < win[1]


def into_window(dt: datetime, win: Window = DEFAULT_WINDOW) -> datetime:
    """The first allowed calling time at or after `dt` (returned in UTC)."""
    local = dt.astimezone(IST)
    m = local.hour * 60 + local.minute
    sh, sm = divmod(win[0], 60)
    if m < win[0]:
        local = local.replace(hour=sh, minute=sm, second=0, microsecond=0)
    elif m >= win[1]:
        local = (local + timedelta(days=1)).replace(hour=sh, minute=sm, second=0, microsecond=0)
    return local.astimezone(timezone.utc)


def next_attempt_time(after: datetime, interval_minutes: int, win: Window = DEFAULT_WINDOW) -> datetime:
    return into_window(after + timedelta(minutes=interval_minutes), win)


def speak_time(dt: datetime) -> str:
    """'Tuesday, 1 December at 5:00 PM' in India time."""
    local = dt.astimezone(IST)
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local.strftime('%A')}, {local.day} {local.strftime('%B')} at {hour}:{local.strftime('%M %p')}"


def outcome_from_payload(payload: Dict[str, Any], fallback: Optional[str]) -> str:
    """Telephony callbacks carry the result in Status / CallStatus; EventType is only the event name."""
    raw = payload.get("Status") or payload.get("CallStatus") or payload.get("DialCallStatus") or fallback or ""
    return str(raw).strip().lower()


# ---- setup ---------------------------------------------------------------------
async def ensure_indexes() -> None:
    db = _db()
    if db is None:
        return
    try:
        c = db["auto_dialer_contacts"]
        await c.create_index([("campaign_id", 1), ("phone_key", 1)], unique=True, name="campaign_person")
        await c.create_index([("status", 1), ("next_attempt_at", 1)])
        await c.create_index("attempts.call_sid")
        await c.create_index([("enterprise_id", 1), ("phone_key", 1)])
        await db["auto_dialer_campaigns"].create_index("campaign_id", unique=True)
        cb = db["auto_dialer_callbacks"]
        await cb.create_index([("status", 1), ("scheduled_at", 1)])
        await cb.create_index("call_sid")
        await cb.create_index("contact_id")
    except Exception as e:  # never block startup
        logger.warning(f"⚠️ [AutoDialer] index setup: {e}")


async def register_campaign(
    campaign_id: str,
    enterprise_id: str,
    agent_id: str,
    campaign_name: Optional[str],
    settings: Optional[Dict[str, Any]] = None,
) -> None:
    """Saves the campaign's auto-redial settings (from make_settings)."""
    db = _db()
    if db is None or not campaign_id:
        return
    settings = settings or make_settings()
    win = settings.get("window") or DEFAULT_WINDOW
    now = _now()
    await db["auto_dialer_campaigns"].update_one(
        {"campaign_id": campaign_id},
        {
            "$setOnInsert": {"created_at": now, "paused": False},
            "$set": {
                "enterprise_id": enterprise_id,
                "agent_id": agent_id,
                "campaign_name": campaign_name,
                "retry_interval_minutes": clamp_interval(settings.get("retry_interval_minutes")),
                "max_attempts": clamp_attempts(settings.get("max_attempts")),
                "window_start_minute": int(win[0]),
                "window_end_minute": int(win[1]),
                "updated_at": now,
            },
        },
        upsert=True,
    )


async def _campaign(campaign_id: str) -> Dict[str, Any]:
    db = _db()
    doc = await db["auto_dialer_campaigns"].find_one({"campaign_id": campaign_id}) if db is not None else None
    return doc or {"retry_interval_minutes": DEFAULT_INTERVAL_MINUTES, "max_attempts": MAX_ATTEMPTS, "paused": False}


# ---- contacts -------------------------------------------------------------------
async def _upsert_contact(
    campaign_id: str,
    enterprise_id: str,
    agent_id: str,
    campaign_name: Optional[str],
    phone: str,
    customer_name: str,
    context: Optional[Dict[str, Any]],
    attempt: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Adds a call (attempt) - or, with attempt=None, a queued first call - to the person's record.
    Returns the record after the change."""
    db = _db()
    key = phone_key(phone)
    if db is None or not campaign_id or not key:
        return None
    coll = db["auto_dialer_contacts"]
    now = _now()
    queued = attempt is None
    win = window_of(await _campaign(campaign_id))
    first = [] if queued else [{**attempt, "number": 1}]
    existing = await coll.find_one({"campaign_id": campaign_id, "phone_key": key})
    if existing is None:
        doc = {
            "campaign_id": campaign_id,
            "phone": phone,
            "phone_key": key,
            "enterprise_id": enterprise_id,
            "agent_id": agent_id,
            "campaign_name": campaign_name,
            "customer_name": customer_name,
            "context": {k: v for k, v in (context or {}).items() if k in ("language", "source_file_name")},
            "created_at": now,
            "updated_at": now,
            "attempts": first,
            "earlier_attempts": [],
            "attempt_count": 0 if queued else 1,
            "status": QUEUED if queued else CALLING,
            "next_attempt_at": into_window(now, win) if queued else None,
            "callback_at": None,
            "last_outcome": None,
        }
        try:
            await coll.insert_one(doc)
            return doc
        except DuplicateKeyError:
            existing = await coll.find_one({"campaign_id": campaign_id, "phone_key": key})
            if existing is None:
                return None

    if existing.get("status") in FINISHED:
        # the person was added to the campaign again after finishing: start a fresh round,
        # keeping the earlier calls as history
        await _cancel_callbacks(existing["_id"], CB_CANCELLED)
        update = {
            "$push": {"earlier_attempts": {"$each": existing.get("attempts", [])}},
            "$set": {
                "attempts": first,
                "attempt_count": 0 if queued else 1,
                "status": QUEUED if queued else CALLING,
                "next_attempt_at": into_window(now, win) if queued else None,
                "callback_at": None,
                "last_outcome": None,
                "customer_name": customer_name,
                "updated_at": now,
            },
        }
    elif queued:
        return existing  # already in progress: nothing to add
    else:
        # still in progress: this call counts as the person's next call (no double calling)
        await _cancel_callbacks(existing["_id"], CB_REPLACED)
        number = int(existing.get("attempt_count", 0)) + 1
        update = {
            "$push": {"attempts": {**attempt, "number": number}},
            "$set": {"attempt_count": number, "status": CALLING, "next_attempt_at": None,
                     "callback_at": None, "updated_at": now},
        }
    await coll.update_one({"_id": existing["_id"]}, update)
    return await coll.find_one({"_id": existing["_id"]})


async def register_first_call(
    campaign_id: str,
    enterprise_id: str,
    agent_id: str,
    campaign_name: Optional[str],
    phone: str,
    customer_name: str,
    context: Optional[Dict[str, Any]],
    call_sid: Optional[str],
    error: Optional[str] = None,
) -> None:
    """Records the first call of a person in an auto-redial campaign (the call was just placed)."""
    attempt = {"kind": "call", "call_sid": call_sid, "at": _now(), "outcome": None if call_sid else "failed",
               "duration": None, "error": error}
    try:
        contact = await _upsert_contact(campaign_id, enterprise_id, agent_id, campaign_name, phone,
                                        customer_name, context, attempt)
    except Exception as e:
        logger.error(f"❌ [AutoDialer] register_first_call {campaign_id}/{phone}: {e}")
        return
    if not contact:
        return
    if not call_sid:
        await _decide(contact["_id"], "failed")  # the call could not even start
    else:
        await _catch_up(call_sid)


async def queue_first_call(
    campaign_id: str,
    enterprise_id: str,
    agent_id: str,
    campaign_name: Optional[str],
    phone: str,
    customer_name: str,
    context: Optional[Dict[str, Any]],
) -> Optional[str]:
    """Campaign started outside calling hours: the person waits for the next allowed time.
    Returns the person's status."""
    try:
        contact = await _upsert_contact(campaign_id, enterprise_id, agent_id, campaign_name, phone,
                                        customer_name, context, None)
        return contact.get("status") if contact else None
    except Exception as e:
        logger.error(f"❌ [AutoDialer] queue_first_call {campaign_id}/{phone}: {e}")
        return None


# ---- results -----------------------------------------------------------------------
async def _decide(contact_id: Any, outcome: str) -> None:
    """After a call ends: answered -> stop; not answered -> retry or give up."""
    db = _db()
    if db is None:
        return
    contact = await db["auto_dialer_contacts"].find_one({"_id": contact_id})
    if not contact or contact.get("status") in FINISHED:
        return
    now = _now()
    if contact.get("status") == CALLBACK_S:
        # the person asked for a callback during this call: the callback decides what happens next
        await db["auto_dialer_contacts"].update_one(
            {"_id": contact_id}, {"$set": {"last_outcome": outcome, "updated_at": now}})
        return
    cmp = await _campaign(contact["campaign_id"])
    update: Dict[str, Any] = {"last_outcome": outcome, "updated_at": now}
    if outcome in ANSWERED:
        update.update({"status": ANSWERED_S, "next_attempt_at": None})
    elif contact.get("attempt_count", 1) >= clamp_attempts(cmp.get("max_attempts")):
        update.update({"status": EXHAUSTED, "next_attempt_at": None})
    else:
        update.update({
            "status": PAUSED if cmp.get("paused") else RETRY,
            "next_attempt_at": next_attempt_time(now, clamp_interval(cmp.get("retry_interval_minutes")),
                                                 window_of(cmp)),
        })
    await db["auto_dialer_contacts"].update_one({"_id": contact_id}, {"$set": update})
    logger.info(f"📞 [AutoDialer] {contact['campaign_id']}/{contact.get('phone')}: call "
                f"{contact.get('attempt_count')} -> {outcome} -> {update['status']}")


async def _mark_callback_result(call_sid: Optional[str], outcome: str) -> None:
    db = _db()
    if db is None or not call_sid:
        return
    await db["auto_dialer_callbacks"].update_one(
        {"call_sid": call_sid, "status": CB_CALLING},
        {"$set": {"status": CB_DONE if outcome in ANSWERED else CB_MISSED, "outcome": outcome,
                  "updated_at": _now()}},
    )


async def on_call_outcome(call_sid: Optional[str], outcome: Optional[str], duration: Any = None) -> None:
    """Called by the telephony webhook / status check for EVERY call; ignores calls
    that are not part of an auto-redial campaign."""
    if not call_sid:
        return
    status = str(outcome or "").strip().lower()
    db = _db()
    if db is None:
        return
    try:
        contact = await db["auto_dialer_contacts"].find_one({"attempts.call_sid": call_sid})
        if not contact:
            return  # not an auto-redial call
        attempt = next((a for a in contact.get("attempts", []) if a.get("call_sid") == call_sid), None)
        if attempt is None or attempt.get("outcome") in ANSWERED | NOT_ANSWERED:
            return  # already decided (webhook + status check can both report)
        if status in ANSWERED and attempt.get("voicemail"):
            status = VOICEMAIL
        if status not in ANSWERED | NOT_ANSWERED:
            # ringing / in-progress: just remember the latest state
            await db["auto_dialer_contacts"].update_one(
                {"_id": contact["_id"], "attempts.call_sid": call_sid},
                {"$set": {"attempts.$.state": status, "updated_at": _now()}},
            )
            return
        await db["auto_dialer_contacts"].update_one(
            {"_id": contact["_id"], "attempts.call_sid": call_sid},
            {"$set": {"attempts.$.outcome": status, "attempts.$.duration": duration, "attempts.$.ended_at": _now()}},
        )
        await _mark_callback_result(call_sid, status)
        latest = (contact.get("attempts") or [{}])[-1]
        if latest.get("call_sid") != call_sid and status not in ANSWERED:
            return  # an older call ended while a newer one is running: the newer one decides
        await _decide(contact["_id"], status)
    except Exception as e:
        logger.error(f"❌ [AutoDialer] on_call_outcome {call_sid}: {e}")


async def mark_voicemail(call_sid: Optional[str]) -> bool:
    """The AI heard voicemail / a network recording on this outbound call.
    Every outbound call: the call record gets voicemail=True (shown as "Not Responded - Voicemail";
    its Exotel status is left as it is). Auto-redial calls: also counted as not answered.
    Returns True when the call belongs to an auto-redial campaign."""
    db = _db()
    if db is None or not call_sid:
        return False
    try:
        await db["outbound_calls"].update_one(
            {"call_sid": call_sid}, {"$set": {"voicemail": True, "voicemail_detected_at": _now()}})
    except Exception as e:
        logger.error(f"⚠️ [AutoDialer] could not flag voicemail on call {call_sid}: {e}")
    contact = await db["auto_dialer_contacts"].find_one({"attempts.call_sid": call_sid})
    if not contact:
        return False
    await db["auto_dialer_contacts"].update_one(
        {"_id": contact["_id"], "attempts.call_sid": call_sid},
        {"$set": {"attempts.$.voicemail": True, "updated_at": _now()}},
    )
    attempt = next((a for a in contact.get("attempts", []) if a.get("call_sid") == call_sid), {})
    latest = (contact.get("attempts") or [{}])[-1]
    if attempt.get("outcome") in ANSWERED and latest.get("call_sid") == call_sid:
        # the "completed" result arrived first and stopped the redials: correct it
        await db["auto_dialer_contacts"].update_one(
            {"_id": contact["_id"], "attempts.call_sid": call_sid},
            {"$set": {"attempts.$.outcome": VOICEMAIL, "status": CALLING, "updated_at": _now()}},
        )
        await db["auto_dialer_callbacks"].update_one(
            {"call_sid": call_sid, "status": CB_DONE}, {"$set": {"status": CB_MISSED, "outcome": VOICEMAIL}})
        await _decide(contact["_id"], VOICEMAIL)
    logger.info(f"📞 [AutoDialer] voicemail detected on {call_sid} ({contact['campaign_id']}/{contact.get('phone')})")
    return True


def _customer_spoke(transcript: Any) -> bool:
    return any(isinstance(t, dict) and t.get("role") == "user" and str(t.get("msg") or "").strip()
               for t in (transcript or []))


async def check_silent_answers() -> None:
    """Connected calls where the customer never said a word (phone voicemail without the usual
    words, a silent pick-up): counted as not answered, so the next call is scheduled.
    Reads only the saved conversation; the call itself is not touched."""
    db = _db()
    if db is None:
        return
    since = _now() - timedelta(minutes=REPLY_CHECK_MINUTES)
    async for contact in db["auto_dialer_contacts"].find(
            {"status": ANSWERED_S, "updated_at": {"$gte": since}}, {"attempts": 1, "campaign_id": 1, "phone": 1}):
        latest = (contact.get("attempts") or [{}])[-1]
        sid = latest.get("call_sid")
        if not sid or latest.get("outcome") not in ANSWERED or latest.get("reply_checked"):
            continue
        log = await db[CALL_LOGS].find_one({"outbound_call_sid": sid}, {"transcript": 1})
        if not log:
            continue  # conversation not saved yet: check again next minute
        spoke = _customer_spoke(log.get("transcript"))
        await db["auto_dialer_contacts"].update_one(
            {"_id": contact["_id"], "attempts.call_sid": sid},
            {"$set": {"attempts.$.reply_checked": True, "attempts.$.customer_spoke": spoke}})
        if spoke:
            continue
        # same correction as a late voicemail result: undo "answered" and let _decide retry / give up
        res = await db["auto_dialer_contacts"].update_one(
            {"_id": contact["_id"], "status": ANSWERED_S, "attempts.call_sid": sid},
            {"$set": {"attempts.$.outcome": NO_REPLY, "status": CALLING, "updated_at": _now()}})
        if not res.modified_count:
            continue
        await db["auto_dialer_callbacks"].update_one(
            {"call_sid": sid, "status": CB_DONE}, {"$set": {"status": CB_MISSED, "outcome": NO_REPLY}})
        logger.info(f"📞 [AutoDialer] no reply from the customer on {sid} "
                    f"({contact.get('campaign_id')}/{contact.get('phone')}): counted as not answered")
        await _decide(contact["_id"], NO_REPLY)


async def _catch_up(call_sid: Optional[str]) -> None:
    """If the call's result arrived before the call was saved here, apply it now."""
    db = _db()
    if db is None or not call_sid:
        return
    rec = await db["outbound_calls"].find_one({"call_sid": call_sid}, {"status": 1, "duration": 1})
    if rec and str(rec.get("status") or "").lower() in ANSWERED | NOT_ANSWERED:
        await on_call_outcome(call_sid, rec.get("status"), rec.get("duration"))


# ---- callbacks ("call me later") -------------------------------------------------------
async def is_auto_dialer_call(call_sid: Optional[str]) -> bool:
    db = _db()
    if db is None or not call_sid:
        return False
    return bool(await db["auto_dialer_contacts"].find_one({"attempts.call_sid": call_sid}, {"_id": 1}))


def _parse_callback_time(date_str: str, time_str: str) -> Optional[datetime]:
    """'2026-12-01' + '17:00' / '5:00 PM' / '5 pm' -> aware datetime (India time)."""
    try:
        day = datetime.strptime(str(date_str).strip()[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    t = str(time_str or "").strip().lower().replace(".", "")
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", t)
    if not m:
        return None
    hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)


def callback_guidance(now: Optional[datetime] = None, win: Window = DEFAULT_WINDOW) -> str:
    """Added to the AI instructions only for calls of auto-redial campaigns."""
    local = (now or _now()).astimezone(IST)
    hour = local.strftime("%I").lstrip("0") or "12"
    return (
        "\n\n### Call-back requests\n"
        f"Today is {local.strftime('%A')}, {local.strftime('%Y-%m-%d')}; the time now is "
        f"{hour}:{local.strftime('%M %p')} (India time).\n"
        "- If the customer is busy or asks to be called later, politely ask which day and time suits them.\n"
        f"- Calls can only be made between {fmt_minute(win[0])} and {fmt_minute(win[1])} (India time), "
        "within the next 14 days.\n"
        "- Vague times: morning = 11:00, afternoon = 15:00, after lunch = 14:00, evening = 17:00, "
        "tomorrow without a time = tomorrow 11:00.\n"
        "- Then call schedule_callback with callback_date as YYYY-MM-DD and callback_time as HH:MM (24-hour).\n"
        "- Only tell the customer the callback is booked after the tool says it is saved; repeat the "
        "day and time it returns. If the tool says the time is not allowed, offer the time it suggests "
        "and call the tool again once the customer agrees.\n"
        "- After a callback is saved, thank the customer and end the call politely.\n"
    )


NO_CALLBACK_HERE = "A callback cannot be scheduled on this call. Tell the customer the team will reach out again."


async def callback_guidance_for_call(call_sid: Optional[str]) -> Optional[str]:
    """The callback instructions for this call, or None when it is not an auto-redial call."""
    db = _db()
    if db is None or not call_sid:
        return None
    contact = await db["auto_dialer_contacts"].find_one({"attempts.call_sid": call_sid}, {"campaign_id": 1})
    if not contact:
        return None
    return callback_guidance(win=window_of(await _campaign(contact["campaign_id"])))


async def request_callback(call_sid: Optional[str], date_str: str, time_str: str, note: str = "",
                           now: Optional[datetime] = None) -> str:
    """The schedule_callback AI tool. Returns the sentence the AI should act on."""
    db = _db()
    if db is None or not call_sid:
        return NO_CALLBACK_HERE
    now = now or _now()
    contact = await db["auto_dialer_contacts"].find_one({"attempts.call_sid": call_sid})
    if not contact or contact.get("status") == CANCELLED:
        return NO_CALLBACK_HERE
    when = _parse_callback_time(date_str, time_str)
    if when is None:
        return "The date or time was not clear. Ask the customer for the day and time again."
    if when <= now:
        return f"That time has already passed (it is now {speak_time(now)}). Ask the customer for a later time."
    if when > now + timedelta(days=CALLBACK_MAX_DAYS):
        return f"Callbacks can only be booked within the next {CALLBACK_MAX_DAYS} days. Ask for an earlier day."
    win = window_of(await _campaign(contact["campaign_id"]))
    if not in_window(when, win):
        local = when.astimezone(IST)
        hours = f"Calls are only made between {fmt_minute(win[0])} and {fmt_minute(win[1])}. Not saved."
        sh, sm = divmod(win[0], 60)
        if _minute_of(when) < win[0]:
            suggestion = local.replace(hour=sh, minute=sm)
            return f"{hours} Offer the customer {speak_time(suggestion)} instead."
        next_day = (local + timedelta(days=1)).replace(hour=sh, minute=sm)
        lh, lm = divmod(win[1] - 30, 60)
        same_day_last = local.replace(hour=lh, minute=lm)
        if same_day_last > now:
            return f"{hours} Offer the customer {speak_time(same_day_last)} or {speak_time(next_day)} instead."
        return f"{hours} Offer the customer {speak_time(next_day)} instead."

    when_utc = when.astimezone(timezone.utc)
    clean_note = (note or "").strip()[:300] or None
    await _cancel_callbacks(contact["_id"], CB_REPLACED)  # one active callback per person
    await db["auto_dialer_callbacks"].insert_one({
        "contact_id": contact["_id"],
        "campaign_id": contact["campaign_id"],
        "enterprise_id": contact.get("enterprise_id"),
        "agent_id": contact.get("agent_id"),
        "campaign_name": contact.get("campaign_name"),
        "phone": contact.get("phone"),
        "phone_key": contact.get("phone_key"),
        "customer_name": contact.get("customer_name"),
        "scheduled_at": when_utc,
        "note": clean_note,
        "from_call_sid": call_sid,
        "call_sid": None,
        "status": CB_SCHEDULED,
        "created_at": now,
        "updated_at": now,
    })
    await db["auto_dialer_contacts"].update_one(
        {"_id": contact["_id"]},
        {"$set": {"status": CALLBACK_S, "callback_at": when_utc, "callback_note": clean_note,
                  "next_attempt_at": None, "updated_at": now}},
    )
    logger.info(f"📞 [AutoDialer] callback saved {contact['campaign_id']}/{contact.get('phone')} at {when.isoformat()}")
    return f"Callback saved for {speak_time(when)}. Confirm this day and time to the customer."


async def _cancel_callbacks(contact_id: Any, new_status: str) -> None:
    db = _db()
    if db is None:
        return
    await db["auto_dialer_callbacks"].update_many(
        {"contact_id": contact_id, "status": CB_SCHEDULED},
        {"$set": {"status": new_status, "updated_at": _now()}},
    )


# ---- scheduler ---------------------------------------------------------------------------
async def _place_call(contact: Dict[str, Any], callback: Optional[Dict[str, Any]] = None) -> None:
    """Places the next call for a claimed person. A callback does not use up one of the calls."""
    from controllers import call_controller

    db = _db()
    if db is None:
        return
    is_callback = callback is not None
    number = int(contact.get("attempt_count", 0)) + (0 if is_callback else 1)
    ctx = {**(contact.get("context") or {}), "auto_dialer_attempt": number}
    if is_callback:
        ctx["auto_dialer_callback"] = True
    result = await call_controller.initiate_outbound_call(
        phone_number=contact["phone"],
        customer_name=contact.get("customer_name") or "Customer",
        enterprise_id=contact.get("enterprise_id"),
        agent_id=contact.get("agent_id"),
        campaign_id=contact["campaign_id"],
        campaign_name=contact.get("campaign_name"),
        context=ctx,
    )
    sid = result.get("call_sid") if result.get("success") else None
    now = _now()
    attempt = {"kind": "callback" if is_callback else "call", "number": number, "call_sid": sid, "at": now,
               "outcome": None if sid else "failed", "duration": None,
               "error": None if sid else result.get("error")}
    sets: Dict[str, Any] = {"updated_at": now}
    if not is_callback:
        sets["attempt_count"] = number
    await db["auto_dialer_contacts"].update_one({"_id": contact["_id"]}, {"$push": {"attempts": attempt}, "$set": sets})
    if callback is not None:
        await db["auto_dialer_callbacks"].update_one(
            {"_id": callback["_id"]},
            {"$set": {"call_sid": sid, "called_at": now, "updated_at": now,
                      **({} if sid else {"status": CB_MISSED, "outcome": "failed"})}},
        )
    if not sid:
        await _decide(contact["_id"], "failed")
    else:
        await _catch_up(sid)


async def _recheck_stuck_calls() -> None:
    """Calls whose result has not arrived: ask Exotel (about once a minute), or give up after a while."""
    from controllers import call_controller

    db = _db()
    if db is None:
        return
    now = _now()
    cursor = db["auto_dialer_contacts"].find(
        {"status": CALLING, "updated_at": {"$lte": now - timedelta(seconds=STATUS_CHECK_EVERY_SECONDS)}}
    ).limit(50)
    async for contact in cursor:
        last = (contact.get("attempts") or [{}])[-1]
        sid = last.get("call_sid")
        if sid and last.get("outcome") is None:
            try:
                await call_controller.fetch_call_status(sid)  # reports back via on_call_outcome
            except Exception as e:
                logger.warning(f"⚠️ [AutoDialer] status check {sid}: {e}")
        fresh = await db["auto_dialer_contacts"].find_one({"_id": contact["_id"]})
        if not fresh or fresh.get("status") != CALLING:
            continue
        fresh_last = (fresh.get("attempts") or [{}])[-1]
        started = _aware(fresh_last.get("at"))
        if fresh_last.get("state") in ("in-progress", "answered"):
            pass  # a long conversation is still going: never give up on it
        elif started and started <= now - timedelta(minutes=GIVE_UP_AFTER_MINUTES):
            await db["auto_dialer_contacts"].update_one(
                {"_id": contact["_id"], "attempts.call_sid": sid},
                {"$set": {"attempts.$.outcome": "failed", "attempts.$.error": "no result from provider"}},
            )
            await _mark_callback_result(sid, "failed")
            await _decide(contact["_id"], "failed")
            continue
        # look again in about a minute
        await db["auto_dialer_contacts"].update_one({"_id": contact["_id"]}, {"$set": {"updated_at": now}})


async def _campaigns_open_now(now: datetime) -> List[str]:
    """Campaigns with calls due now that are not paused and are inside their own calling hours."""
    db = _db()
    if db is None:
        return []
    due = set(await db["auto_dialer_contacts"].distinct(
        "campaign_id", {"status": {"$in": [RETRY, QUEUED]}, "next_attempt_at": {"$lte": now}}))
    due |= set(await db["auto_dialer_callbacks"].distinct(
        "campaign_id", {"status": CB_SCHEDULED, "scheduled_at": {"$lte": now}}))
    if not due:
        return []
    out = []
    async for cmp in db["auto_dialer_campaigns"].find({"campaign_id": {"$in": list(due)}}):
        if not cmp.get("paused") and in_window(now, window_of(cmp)):
            out.append(cmp["campaign_id"])
    return out


async def tick() -> None:
    db = _db()
    if db is None:
        return
    await _recheck_stuck_calls()
    try:
        await check_silent_answers()
    except Exception as e:
        logger.error(f"❌ [AutoDialer] check_silent_answers: {e}")
    now = _now()
    if not in_window(now, (EARLIEST_MINUTE, LATEST_MINUTE)):
        return  # outside 10 AM - 9 PM nobody is ever called
    placed = 0
    open_ids = await _campaigns_open_now(now)
    if not open_ids:
        return

    # 1) callbacks first
    while placed < MAX_CALLS_PER_TICK:
        cb = await db["auto_dialer_callbacks"].find_one_and_update(
            {"status": CB_SCHEDULED, "scheduled_at": {"$lte": now}, "campaign_id": {"$in": open_ids}},
            {"$set": {"status": CB_CALLING, "updated_at": now}},
            sort=[("scheduled_at", 1)],
        )
        if not cb:
            break
        contact = await db["auto_dialer_contacts"].find_one_and_update(
            {"_id": cb["contact_id"], "status": CALLBACK_S},
            {"$set": {"status": CALLING, "callback_at": None, "updated_at": now}},
        )
        if not contact:  # the person was stopped / finished meanwhile
            await db["auto_dialer_callbacks"].update_one({"_id": cb["_id"]}, {"$set": {"status": CB_CANCELLED}})
            continue
        try:
            await _place_call(contact, callback=cb)
        except Exception as e:
            logger.error(f"❌ [AutoDialer] callback {cb.get('campaign_id')}/{cb.get('phone')}: {e}")
            await _decide(contact["_id"], "failed")
        placed += 1
        await asyncio.sleep(SECONDS_BETWEEN_CALLS)

    # 2) retries and queued first calls
    while placed < MAX_CALLS_PER_TICK:
        contact = await db["auto_dialer_contacts"].find_one_and_update(
            {"status": {"$in": [RETRY, QUEUED]}, "next_attempt_at": {"$lte": now}, "campaign_id": {"$in": open_ids}},
            {"$set": {"status": CALLING, "updated_at": now}},
            sort=[("next_attempt_at", 1)],
        )
        if not contact:
            break
        try:
            await _place_call(contact)
        except Exception as e:
            logger.error(f"❌ [AutoDialer] retry {contact.get('campaign_id')}/{contact.get('phone')}: {e}")
            await _decide(contact["_id"], "failed")
        placed += 1
        await asyncio.sleep(SECONDS_BETWEEN_CALLS)


async def run_forever() -> None:
    await ensure_indexes()
    logger.info("📞 [AutoDialer] scheduler started (every %ss; calling hours per campaign, within %s)",
                TICK_SECONDS, window_text((EARLIEST_MINUTE, LATEST_MINUTE)))
    while True:
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"❌ [AutoDialer] tick: {e}")
        await asyncio.sleep(TICK_SECONDS)


# ---- campaign controls ----------------------------------------------------------------------
async def set_paused(campaign_id: str, enterprise_id: str, paused: bool) -> bool:
    db = _db()
    if db is None:
        return False
    res = await db["auto_dialer_campaigns"].update_one(
        {"campaign_id": campaign_id, "enterprise_id": enterprise_id},
        {"$set": {"paused": paused, "updated_at": _now()}},
    )
    if not res.matched_count:
        return False
    if paused:
        await db["auto_dialer_contacts"].update_many(
            {"campaign_id": campaign_id, "status": {"$in": [RETRY, QUEUED]}},
            {"$set": {"status": PAUSED, "updated_at": _now()}},
        )
    else:
        # resume: due calls happen at the next allowed time, not all at once
        win = window_of(await _campaign(campaign_id))
        async for c in db["auto_dialer_contacts"].find({"campaign_id": campaign_id, "status": PAUSED}):
            nxt = _aware(c.get("next_attempt_at")) or _now()
            await db["auto_dialer_contacts"].update_one(
                {"_id": c["_id"]},
                {"$set": {"status": RETRY, "next_attempt_at": into_window(max(nxt, _now()), win), "updated_at": _now()}},
            )
    return True


async def _own_contact(contact_id: str, enterprise_id: str) -> Optional[Dict[str, Any]]:
    db = _db()
    if db is None or not ObjectId.is_valid(contact_id):
        return None
    return await db["auto_dialer_contacts"].find_one({"_id": ObjectId(contact_id), "enterprise_id": enterprise_id})


async def cancel_contact(contact_id: str, enterprise_id: str) -> bool:
    """Stop calling one person (pending retry, queued call or callback)."""
    db = _db()
    contact = await _own_contact(contact_id, enterprise_id)
    if db is None or not contact:
        return False
    res = await db["auto_dialer_contacts"].update_one(
        {"_id": contact["_id"], "status": {"$in": list(WAITING)}},
        {"$set": {"status": CANCELLED, "next_attempt_at": None, "callback_at": None, "updated_at": _now()}},
    )
    if res.modified_count:
        await _cancel_callbacks(contact["_id"], CB_CANCELLED)
    return bool(res.modified_count)


async def call_now(contact_id: str, enterprise_id: str) -> Tuple[bool, str]:
    """Bring a waiting person's next call forward to now (only inside calling hours)."""
    db = _db()
    contact = await _own_contact(contact_id, enterprise_id)
    if db is None or not contact:
        return False, "Number not found."
    now = _now()
    win = window_of(await _campaign(contact["campaign_id"]))
    if not in_window(now, win):
        return False, f"Calls can only be made between {fmt_minute(win[0])} and {fmt_minute(win[1])}."
    status = contact.get("status")
    if status == CALLBACK_S:
        res = await db["auto_dialer_callbacks"].update_one(
            {"contact_id": contact["_id"], "status": CB_SCHEDULED}, {"$set": {"scheduled_at": now, "updated_at": now}})
        if not res.modified_count:
            return False, "No callback pending for this number."
    elif status in (RETRY, QUEUED, PAUSED):
        await db["auto_dialer_contacts"].update_one(
            {"_id": contact["_id"], "status": status},
            {"$set": {"status": RETRY if status == PAUSED else status, "next_attempt_at": now, "updated_at": now}},
        )
    else:
        return False, "This number has no call waiting."
    return True, "The call will start within a minute."


# ---- views -----------------------------------------------------------------------------------
def _iso(v: Any) -> Any:
    return _aware(v).isoformat() if isinstance(v, datetime) else v


def _attempt_view(a: Dict[str, Any]) -> Dict[str, Any]:
    return {"kind": a.get("kind") or "call", "number": a.get("number"), "call_sid": a.get("call_sid"),
            "at": _iso(a.get("at")), "outcome": a.get("outcome") or a.get("state"), "duration": a.get("duration")}


def _contact_view(c: Dict[str, Any], max_attempts: int = MAX_ATTEMPTS) -> Dict[str, Any]:
    return {
        "id": str(c["_id"]),
        "campaign_id": c.get("campaign_id"),
        "campaign_name": c.get("campaign_name"),
        "phone": c.get("phone"),
        "phone_key": c.get("phone_key"),
        "customer_name": c.get("customer_name"),
        "status": c.get("status"),
        "attempt_count": c.get("attempt_count", 0),
        "max_attempts": max_attempts,
        "last_outcome": c.get("last_outcome"),
        "next_attempt_at": _iso(c.get("next_attempt_at")),
        "callback_at": _iso(c.get("callback_at")),
        "callback_note": c.get("callback_note"),
        "updated_at": _iso(c.get("updated_at")),
        "attempts": [_attempt_view(a) for a in c.get("attempts", [])],
        "earlier_attempts": [_attempt_view(a) for a in c.get("earlier_attempts") or []],
        "earlier_calls": len(c.get("earlier_attempts") or []),
    }


async def list_campaigns(enterprise_id: str, agent_id: Optional[str] = None) -> List[Dict[str, Any]]:
    db = _db()
    if db is None:
        return []
    q: Dict[str, Any] = {"enterprise_id": enterprise_id}
    if agent_id:
        q["agent_id"] = agent_id
    out = []
    async for cmp in db["auto_dialer_campaigns"].find(q).sort("created_at", -1):
        counts: Dict[str, int] = {}
        async for row in db["auto_dialer_contacts"].aggregate([
            {"$match": {"campaign_id": cmp["campaign_id"]}},
            {"$group": {"_id": "$status", "n": {"$sum": 1}}},
        ]):
            counts[row["_id"]] = row["n"]
        # next call of the campaign: earliest waiting call or scheduled callback
        nxt = None
        w = await db["auto_dialer_contacts"].find_one(
            {"campaign_id": cmp["campaign_id"], "status": {"$in": [RETRY, QUEUED]}, "next_attempt_at": {"$ne": None}},
            sort=[("next_attempt_at", 1)])
        if w:
            nxt = _aware(w.get("next_attempt_at"))
        cb = await db["auto_dialer_callbacks"].find_one(
            {"campaign_id": cmp["campaign_id"], "status": CB_SCHEDULED}, sort=[("scheduled_at", 1)])
        if cb and cb.get("scheduled_at") and (nxt is None or _aware(cb["scheduled_at"]) < nxt):
            nxt = _aware(cb["scheduled_at"])
        out.append({
            "campaign_id": cmp["campaign_id"],
            "campaign_name": cmp.get("campaign_name"),
            "next_call_at": _iso(nxt) if nxt else None,
            "retry_interval_minutes": cmp.get("retry_interval_minutes"),
            "max_attempts": clamp_attempts(cmp.get("max_attempts")),
            "calling_window": window_text(window_of(cmp)),
            "paused": bool(cmp.get("paused")),
            "counts": counts,
            "contacts_total": sum(counts.values()),
        })
    return out


def _callback_view(cb: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": str(cb["_id"]), "contact_id": str(cb.get("contact_id")), "campaign_id": cb.get("campaign_id"),
            "campaign_name": cb.get("campaign_name"), "phone": cb.get("phone"),
            "customer_name": cb.get("customer_name"), "scheduled_at": _iso(cb.get("scheduled_at")),
            "note": cb.get("note"), "status": cb.get("status"), "outcome": cb.get("outcome"),
            "from_call_sid": cb.get("from_call_sid"), "call_sid": cb.get("call_sid"),
            "created_at": _iso(cb.get("created_at"))}


async def campaign_detail(campaign_id: str, enterprise_id: str) -> Optional[Dict[str, Any]]:
    db = _db()
    if db is None:
        return None
    cmp = await db["auto_dialer_campaigns"].find_one({"campaign_id": campaign_id, "enterprise_id": enterprise_id})
    if not cmp:
        return None
    att = clamp_attempts(cmp.get("max_attempts"))
    win = window_of(cmp)
    contacts = [_contact_view(c, att) async for c in db["auto_dialer_contacts"].find({"campaign_id": campaign_id}).sort("created_at", 1)]
    callbacks = [_callback_view(cb) async for cb in
                 db["auto_dialer_callbacks"].find({"campaign_id": campaign_id}).sort("scheduled_at", 1)]
    return {
        "campaign_id": campaign_id,
        "campaign_name": cmp.get("campaign_name"),
        "retry_interval_minutes": cmp.get("retry_interval_minutes"),
        "max_attempts": att,
        "paused": bool(cmp.get("paused")),
        "calling_window": window_text(win),
        "window_start": f"{win[0] // 60:02d}:{win[0] % 60:02d}",
        "window_end": f"{win[1] // 60:02d}:{win[1] % 60:02d}",
        "in_calling_hours": in_window(_now(), win),
        "contacts": contacts,
        "callbacks": callbacks,
    }


async def person_history(enterprise_id: str, phone: str) -> Dict[str, Any]:
    """One person across all auto-redial campaigns of the enterprise: every call and callback."""
    db = _db()
    key = phone_key(phone)
    if db is None or not key:
        return {"phone_key": key, "campaigns": [], "callbacks": [], "total_calls": 0}
    rows = []
    async for c in db["auto_dialer_contacts"].find({"enterprise_id": enterprise_id, "phone_key": key}).sort("created_at", 1):
        rows.append(_contact_view(c, clamp_attempts((await _campaign(c["campaign_id"])).get("max_attempts"))))
    callbacks = [_callback_view(cb) async for cb in db["auto_dialer_callbacks"].find(
        {"enterprise_id": enterprise_id, "phone_key": key}).sort("scheduled_at", 1)]
    total = sum(len(r["attempts"]) + len(r["earlier_attempts"]) for r in rows)
    return {"phone_key": key, "campaigns": rows, "callbacks": callbacks, "total_calls": total}
