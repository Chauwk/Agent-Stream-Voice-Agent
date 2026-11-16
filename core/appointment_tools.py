"""Doctor-appointment tools shared by phone calls and Website Chat.

The three Gemini tools (find_doctors, get_available_slots, book_appointment)
call into AppointmentToolkit, which keeps the booking state for the whole
conversation instead of relying on Gemini's short message window:

  * doctors returned by find_doctors (real ids), the selected doctor, the
    selected date and the slots last offered;
  * today's date in the clinic timezone, so "today" / "tomorrow" / "Monday" /
    "20 November" are converted to YYYY-MM-DD by code, not guessed by Gemini;
  * doctor ids are checked against the real list — an invented id such as
    "GANESH001" is mapped to the doctor by name or rejected, never sent on;
  * a slot is checked against the slots the backend actually offered, and a
    time like "7:30 PM" is combined with the selected date;
  * duplicate / parallel book_appointment calls for the same slot are merged;
  * every tool call (inputs, what the code resolved, output) is saved to the
    existing `appointment_logs` collection for tracing.

`state_prompt()` renders that state into the system prompt on every turn.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
import time
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

DEFAULT_TZ = "Asia/Kolkata"
_IST = dt.timezone(dt.timedelta(hours=5, minutes=30), "IST")
_OBJECT_ID = re.compile(r"^[0-9a-fA-F]{24}$")

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_NAME_STOPWORDS = {"dr", "doctor", "doc", "the", "and", "mr", "mrs", "ms"}


# --------------------------------------------------------------------------- #
# Dates
# --------------------------------------------------------------------------- #
def clinic_tz(name: Optional[str] = None) -> dt.tzinfo:
    """tzinfo for the clinic. Asia/Kolkata has no DST, so a fixed +05:30 is exact."""
    name = name or DEFAULT_TZ
    if name == DEFAULT_TZ:
        return _IST
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return _IST


def today_in(tz_name: Optional[str] = None, now: Optional[dt.datetime] = None) -> dt.date:
    now = now or dt.datetime.now(dt.timezone.utc)
    return now.astimezone(clinic_tz(tz_name)).date()


def pretty(d: dt.date) -> str:
    """'Monday, 16 Nov 2026'"""
    return f"{d.strftime('%A')}, {d.day} {d.strftime('%b %Y')}"


def _safe_date(y: int, m: int, d: int) -> Optional[dt.date]:
    try:
        return dt.date(y, m, d)
    except ValueError:
        return None


def resolve_date(text: str, today: dt.date) -> tuple[Optional[str], Optional[str]]:
    """Caller's date words -> ("YYYY-MM-DD", None) or (None, reason to tell Gemini).

    Accepts YYYY-MM-DD, today / tomorrow / day after tomorrow, weekday names
    ("Monday", "next Friday"), "16", "16th", "16 Nov", "16th of November",
    "November 16", "16/11", "16-11-2026". A date with no year means the next
    time that date comes round. Past dates are refused (with today's date) so a
    wrongly guessed year can't slip through.
    """
    raw = (text or "").strip()
    s = raw.lower().strip().rstrip(".")
    s = re.sub(r"[,]", " ", s)
    s = re.sub(r"\s+", " ", s)
    if not s:
        return None, "I need the date the caller wants."

    explicit_year = False
    result: Optional[dt.date] = None

    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        result = _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        explicit_year = True
    elif s in ("today", "now", "aaj"):
        result = today
    elif s in ("tomorrow", "tmrw", "kal"):
        result = today + dt.timedelta(days=1)
    elif s in ("day after tomorrow", "the day after tomorrow", "parso"):
        result = today + dt.timedelta(days=2)
    else:
        wd = re.match(r"^(?:on |this |coming |next )?(" + "|".join(_WEEKDAYS) + r")$", s)
        if wd:
            target = _WEEKDAYS.index(wd.group(1))
            ahead = (target - today.weekday()) % 7
            if s.startswith("next ") and ahead == 0:
                ahead = 7
            result = today + dt.timedelta(days=ahead)
        else:
            day = month = year = None
            m1 = re.match(r"^(\d{1,2})(?:st|nd|rd|th)?(?: of)? ([a-z]+)(?: (\d{4}))?$", s)
            m2 = re.match(r"^([a-z]+) (\d{1,2})(?:st|nd|rd|th)?(?: (\d{4}))?$", s)
            m3 = re.match(r"^(\d{1,2})[/.\-](\d{1,2})(?:[/.\-](\d{2,4}))?$", s)
            m4 = re.match(r"^(?:the )?(\d{1,2})(?:st|nd|rd|th)?$", s)
            if m1 and m1.group(2) in _MONTHS:
                day, month, year = int(m1.group(1)), _MONTHS[m1.group(2)], m1.group(3)
            elif m2 and m2.group(1) in _MONTHS:
                day, month, year = int(m2.group(2)), _MONTHS[m2.group(1)], m2.group(3)
            elif m3:  # Indian order: day/month[/year]
                day, month, year = int(m3.group(1)), int(m3.group(2)), m3.group(3)
                if year and len(year) == 2:
                    year = "20" + year
            elif m4:
                day = int(m4.group(1))
                month = today.month
                if day < today.day:
                    month = today.month % 12 + 1
            if day and month:
                if year:
                    explicit_year = True
                    result = _safe_date(int(year), month, day)
                else:
                    y = today.year
                    # "16th" in December pointing to January rolls the year over
                    if month < today.month or (month == today.month and day < today.day):
                        y += 1
                    result = _safe_date(y, month, day)

    if not result:
        return None, (f"I couldn't understand the date '{raw}'. Today is {pretty(today)}. "
                      "Ask the caller for the date again (e.g. 'tomorrow' or '20 November').")
    if result < today:
        return None, (f"{pretty(result)} is in the past — today is {pretty(today)}. "
                      + ("Check the year with the caller. " if explicit_year else "")
                      + "Ask the caller which upcoming date they want.")
    if (result - today).days > 365:
        return None, (f"{pretty(result)} is more than a year away (today is {pretty(today)}). "
                      "Confirm the date with the caller.")
    return result.isoformat(), None


def _parse_time(text: str) -> Optional[tuple[int, int]]:
    """'7:30 PM' / '07:30 PM' / '19:30' / '7 pm' -> (19, 30)"""
    s = (text or "").strip().lower().replace(".", "")
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", s)
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    if h > 23 or mi > 59:
        return None
    return h, mi


def _parse_instant(text: str) -> Optional[dt.datetime]:
    """ISO timestamp (Z or offset) -> aware UTC datetime."""
    s = (text or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}T", s):
        return None
    try:
        v = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if v.tzinfo is None:
        v = v.replace(tzinfo=_IST)
    return v.astimezone(dt.timezone.utc)


def _place(loc) -> str:
    if not isinstance(loc, dict):
        return ""
    return ", ".join(x for x in [loc.get("area"), loc.get("city")] if x)


def _clock(iso: str, tz: dt.tzinfo) -> str:
    v = _parse_instant(iso)
    return v.astimezone(tz).strftime("%I:%M %p").lstrip("0") if v else iso


def _letters(s: str) -> str:
    return re.sub(r"[^a-z]", "", (s or "").lower())


# --------------------------------------------------------------------------- #
# Toolkit
# --------------------------------------------------------------------------- #
LogSink = Callable[[dict], Awaitable[None]]


async def mongo_log_sink(doc: dict) -> None:
    """Default sink: the existing appointment_logs collection."""
    from core.mongo_manager import mongo_db
    if mongo_db.client is None:
        return
    await mongo_db.client.get_default_database()["appointment_logs"].insert_one(doc)


class AppointmentToolkit:
    """Booking state + the logic behind the three appointment tools (one per conversation)."""

    def __init__(
        self,
        *,
        enterprise_id: str,
        healthcare_access: bool,
        state: Optional[dict] = None,
        call_id: str = "",
        channel: str = "phone",
        call_phone: str = "",
        agent_id: str = "",
        tz_name: str = DEFAULT_TZ,
        log_sink: Optional[LogSink] = mongo_log_sink,
        client=None,
        now_fn: Optional[Callable[[], dt.datetime]] = None,
    ):
        self.enterprise_id = enterprise_id or ""
        self.healthcare_access = bool(healthcare_access)
        self.state = state if state is not None else {}
        self.state.setdefault("doctors", [])  # [{id, name, specialization}]
        self.state.setdefault("slots", {})  # "doctorId|date" -> [{iso, label, place}]
        self.state.setdefault("bookings", {})  # "doctorId|iso" -> {status, message, ts}
        self.call_id = call_id
        self.channel = channel
        self.call_phone = call_phone
        self.agent_id = agent_id
        self.tz_name = tz_name
        self.tz = clinic_tz(tz_name)
        self.log_sink = log_sink
        self._now_fn = now_fn
        if client is None:
            from core.hospital_client import HospitalAppointmentClient
            client = HospitalAppointmentClient
        self.client = client

    # ---------------- helpers ----------------
    def _now(self) -> dt.datetime:
        return self._now_fn() if self._now_fn else dt.datetime.now(dt.timezone.utc)

    def today(self) -> dt.date:
        return today_in(self.tz_name, self._now())

    async def _log(self, tool: str, args: dict, result_text: str, api: Optional[dict] = None, **extra) -> None:
        if not self.log_sink:
            return
        doc = {
            "timestamp": dt.datetime.utcnow(),
            "tool": tool,
            "channel": self.channel,
            "call_id": self.call_id,
            "call_phone": self.call_phone,
            "agent_id": self.agent_id,
            "enterprise_id": self.enterprise_id,
            "args": args,
            "result": (result_text or "")[:4000],
            **extra,
        }
        if api is not None:
            doc.update({
                "success": api.get("success"),
                "code": api.get("code"),
                "api_called": api.get("called"),
                "http_status": api.get("status"),
                "api_response": (api.get("response") or "")[:4000],
            })
        try:
            await self.log_sink(doc)
        except Exception as e:  # logging must never break the conversation
            logger.error(f"⚠️ appointment_logs write failed ({tool}, call {self.call_id}): {e}")

    def _doctor(self, doctor_id: str) -> Optional[dict]:
        return next((d for d in self.state["doctors"] if d["id"] == doctor_id), None)

    async def _ensure_doctors(self) -> None:
        if self.state["doctors"]:
            return
        res = await self.client.find_doctors(self.enterprise_id, None)
        self._remember_doctors(res.get("data") or [])
        await self._log("find_doctors", {"specialization": None, "internal": True},
                        f"loaded {len(self.state['doctors'])} doctors", api=res)

    def _remember_doctors(self, doctors: list) -> None:
        known = {d["id"] for d in self.state["doctors"]}
        for d in doctors:
            did = str(d.get("doctorId") or d.get("_id") or "")
            if did and did not in known:
                self.state["doctors"].append({
                    "id": did, "name": d.get("name") or "", "specialization": d.get("specialization") or "",
                })
                known.add(did)

    async def resolve_doctor(self, value: str) -> tuple[Optional[dict], str]:
        """Real doctor for whatever Gemini passed: exact id, else a name match, else
        the doctor already selected in this conversation. ('', how) on failure."""
        value = (value or "").strip()
        await self._ensure_doctors()
        doc = self._doctor(value)
        if doc:
            return doc, "id"
        typed = _letters(value)
        if typed:
            matches = []
            for d in self.state["doctors"]:
                tokens = [t for t in re.split(r"[^a-z]+", d["name"].lower()) if len(t) >= 3 and t not in _NAME_STOPWORDS]
                if tokens and any(t in typed for t in tokens):
                    matches.append(d)
            if len(matches) == 1:
                return matches[0], "name"
        sel = self._doctor(self.state.get("selected_doctor_id") or "")
        if sel and not _OBJECT_ID.match(value):
            return sel, "selected"
        return None, "unknown"

    def _select(self, doctor: dict, date: Optional[str] = None) -> None:
        self.state["selected_doctor_id"] = doctor["id"]
        self.state["selected_doctor_name"] = doctor["name"]
        if date:
            self.state["selected_date"] = date

    # ---------------- tool: find_doctors ----------------
    async def find_doctors(self, specialization: Optional[str] = None) -> str:
        args = {"specialization": specialization}
        if not self.healthcare_access:
            msg = ("Appointment booking isn't set up for this account. Ask the caller whether they're "
                   "instead looking to schedule a demo meeting — if yes, collect their email and use the "
                   "schedule_meeting tool.")
            await self._log("find_doctors", args, msg)
            return msg
        res = await self.client.find_doctors(self.enterprise_id, specialization)
        doctors = res.get("data") or []
        if not res.get("success") or not doctors:
            msg = res.get("message") or "I couldn't find any doctors for that request right now."
        else:
            self._remember_doctors(doctors)
            from core.appointment_prompt import format_doctors_for_agent
            msg = format_doctors_for_agent(doctors)
        await self._log("find_doctors", args, msg, api=res,
                        doctors=[{"id": d.get("doctorId"), "name": d.get("name")} for d in doctors])
        return msg

    # ---------------- tool: get_available_slots ----------------
    async def _fetch_slots(self, doctor: dict, date: str) -> tuple[dict, list]:
        res = await self.client.available_slots(self.enterprise_id, doctor["id"], date)
        data = res.get("data") or {}
        day_place = _place(data.get("location"))
        slots = []
        for s in data.get("slots") or []:
            iso = s.get("startIso") or s.get("start") or ""
            if iso:
                slots.append({"iso": iso, "label": s.get("label") or _clock(iso, self.tz),
                              "place": _place(s.get("location")) or day_place})
        if res.get("success"):
            self.state["slots"][f"{doctor['id']}|{date}"] = slots
        return res, slots

    async def get_available_slots(self, doctor_id: str, date: str) -> str:
        args = {"doctor_id": doctor_id, "date": date}
        if not self.healthcare_access:
            msg = "Appointment booking isn't available for this account."
            await self._log("get_available_slots", args, msg)
            return msg
        doctor, how = await self.resolve_doctor(doctor_id)
        if not doctor:
            msg = ("That doctor_id is not one of this hospital's doctors. Call find_doctors and use the "
                   "exact doctor_id it returns — never make one up.")
            await self._log("get_available_slots", args, msg, resolved={"doctor": None})
            return msg
        resolved_date, err = resolve_date(date, self.today())
        if err:
            await self._log("get_available_slots", args, err,
                            resolved={"doctor_id": doctor["id"], "doctor_via": how, "date": None})
            return err
        assert resolved_date is not None
        self._select(doctor, resolved_date)
        day = dt.date.fromisoformat(resolved_date)
        res, slots = await self._fetch_slots(doctor, resolved_date)
        if not res.get("success"):
            msg = res.get("message") or "I couldn't check availability right now."
        elif not slots:
            msg = (f"Dr. {doctor['name']} has no open slots on {pretty(day)} ({resolved_date}). "
                   "Ask the caller if they'd like to try a different date.")
        else:
            msg = self._slots_text(doctor, day, slots)
        await self._log("get_available_slots", args, msg, api=res,
                        resolved={"doctor_id": doctor["id"], "doctor_name": doctor["name"],
                                  "doctor_via": how, "date": resolved_date},
                        slots=[{"iso": s["iso"], "label": s["label"], "place": s["place"]} for s in slots])
        return msg

    def _slots_text(self, doctor: dict, day: dt.date, slots: list) -> str:
        groups: dict = {}
        for s in slots:
            groups.setdefault(s["place"], []).append(f"- {s['label']} | slot_start: {s['iso']}")
        header = (f"Open slots for Dr. {doctor['name']} on {pretty(day)} ({day.isoformat()}). Speak only the "
                  "time labels and locations; pass slot_start (or just the time, e.g. '7:30 PM') to "
                  "book_appointment — never read slot_start aloud:")
        if len(groups) == 1:
            place, lines = next(iter(groups.items()))
            loc = (f"\nAll these times are at: {place}. Tell the caller the doctor is at this location "
                   "and ask whether they're willing to book there." if place else
                   "\nThe location for these times is not set — say so if asked.")
            return header + "\n" + "\n".join(lines) + loc + "\nAsk the caller which time they'd like."
        sections = [f"At {place or 'location not set'}:\n" + "\n".join(lines) for place, lines in groups.items()]
        return (header + "\n" + "\n".join(sections) +
                f"\nOn this date the doctor works at {len(groups)} different locations at different times. "
                "Tell the caller each location with its times, ask which location and time they prefer, and "
                "confirm the location of the chosen time before booking.")

    # ---------------- tool: book_appointment ----------------
    async def book_appointment(self, doctor_id: str, slot_start: str, patient_name: str, patient_phone: str) -> str:
        args = {"doctor_id": doctor_id, "slot_start": slot_start,
                "patient_name": patient_name, "patient_phone": patient_phone}
        if not self.healthcare_access:
            msg = ("Appointment booking isn't set up for this account. Ask the caller if they instead want "
                   "to schedule a demo meeting and use schedule_meeting.")
            await self._log("book_appointment", args, msg)
            return msg
        missing = [n for n, v in (("appointment time", slot_start), ("full name", patient_name),
                                  ("phone number", patient_phone)) if not (v or "").strip()]
        if missing:
            msg = "Before I can book, I still need the caller's " + ", ".join(missing) + "."
            await self._log("book_appointment", args, msg)
            return msg

        doctor, how = await self.resolve_doctor(doctor_id)
        if not doctor:
            msg = ("I can't book: that doctor_id is not one of this hospital's doctors. Call find_doctors and "
                   "use the exact doctor_id it returns — never make one up.")
            await self._log("book_appointment", args, msg, resolved={"doctor": None}, doctor_id=doctor_id)
            return msg

        slot, why = await self._resolve_slot(doctor, slot_start)
        if not slot:
            await self._log("book_appointment", args, why,
                            resolved={"doctor_id": doctor["id"], "doctor_via": how, "slot": None},
                            doctor_id=doctor["id"], slot_start=slot_start)
            return why
        self._select(doctor, slot["date"])

        key = f"{doctor['id']}|{slot['iso']}"
        prev = self.state["bookings"].get(key)
        if prev:
            if prev["status"] == "pending":
                # A parallel/re-emitted call for the same slot: wait for the first one.
                for _ in range(150):
                    await asyncio.sleep(0.1)
                    if self.state["bookings"][key]["status"] != "pending":
                        break
                prev = self.state["bookings"][key]
            if prev["status"] == "booked" or (time.time() - prev["ts"]) < 20:
                logger.info(f"🚫 Duplicate book_appointment for {key} on {self.call_id} — replaying result.")
                await self._log("book_appointment", args, prev["message"], duplicate=True,
                                resolved={"doctor_id": doctor["id"], "slot_start": slot["iso"]},
                                doctor_id=doctor["id"], slot_start=slot["iso"])
                return prev["message"]

        self.state["bookings"][key] = {"status": "pending", "message": "", "ts": time.time()}
        res = await self.client.book(
            enterprise_id=self.enterprise_id, doctor_id=doctor["id"], slot_start=slot["iso"],
            patient_name=patient_name.strip(), patient_phone=patient_phone.strip(),
            call_id=self.call_id or None,
            # Website Chat bookings are saved as source "web"; phone keeps the default.
            **({"source": "web"} if self.channel == "chat" else {}),
        )
        if res.get("success"):
            msg = res.get("message") or "Your appointment is confirmed."
            status = "booked"
        else:
            # Any failure (INVALID_DOCTOR_ID, SLOT_TAKEN, HTTP error, …) is spelled out as NOT
            # booked, so Gemini can never present it to the caller as a confirmation.
            msg = (f"BOOKING FAILED ({res.get('code') or res.get('status') or 'error'}) — the appointment "
                   f"was NOT booked. {res.get('message') or ''} Tell the caller it is not booked yet and "
                   "offer to choose another time.").replace("  ", " ")
            status = "failed"
            # the slot list we hold is stale now (e.g. SLOT_TAKEN)
            self.state["slots"].pop(f"{doctor['id']}|{slot['date']}", None)
        self.state["bookings"][key] = {"status": status, "message": msg, "ts": time.time()}
        await self._log(
            "book_appointment", args, msg, api=res,
            resolved={"doctor_id": doctor["id"], "doctor_name": doctor["name"], "doctor_via": how,
                      "slot_start": slot["iso"], "date": slot["date"], "place": slot["place"]},
            # same top-level fields as the earlier booking logs
            doctor_id=doctor["id"], slot_start=slot["iso"], patient_name=patient_name,
            patient_phone=patient_phone, appointment_id=(res.get("data") or {}).get("appointmentId"),
        )
        return msg

    async def _resolve_slot(self, doctor: dict, slot_start: str) -> tuple[Optional[dict], str]:
        """A slot the backend really offered, from an ISO slot_start or a spoken time."""
        text = (slot_start or "").strip()
        instant = _parse_instant(text)
        if instant:
            date = instant.astimezone(self.tz).date().isoformat()
        else:
            hm = _parse_time(text)
            date = self.state.get("selected_date") if self.state.get("selected_doctor_id") == doctor["id"] else None
            if not hm:
                return None, (f"I couldn't read the time '{text}'. Pass the exact slot_start from "
                              "get_available_slots, or a time like '7:30 PM'.")
            if not date:
                return None, ("Which date is this for? Call get_available_slots with the doctor and date first.")
            local = dt.datetime.combine(dt.date.fromisoformat(date), dt.time(hm[0], hm[1]), tzinfo=self.tz)
            instant = local.astimezone(dt.timezone.utc)

        slots = self.state["slots"].get(f"{doctor['id']}|{date}")
        if slots is None:
            _, slots = await self._fetch_slots(doctor, date)
        for s in slots:
            v = _parse_instant(s["iso"])
            if v and v == instant:
                return {**s, "date": date}, ""
        day = dt.date.fromisoformat(date)
        when = instant.astimezone(self.tz).strftime("%I:%M %p").lstrip("0")
        if not slots:
            return None, (f"Dr. {doctor['name']} has no open slots on {pretty(day)}. Offer another date.")
        options = ", ".join(f"{s['label']} ({s['place'] or 'location not set'})" for s in slots[:6])
        return None, (f"{when} on {pretty(day)} is not an open slot for Dr. {doctor['name']}. "
                      f"Open times include: {options}. Ask the caller to pick one of these.")

    # ---------------- prompt state ----------------
    def state_prompt(self) -> str:
        """Appointment context added to the system prompt on every turn."""
        if not self.healthcare_access:
            return ""
        today = self.today()
        lines = [
            "\n\n### Appointment context (kept by the system — trust this over older messages)",
            f"Today is {pretty(today)} ({today.isoformat()}), timezone {self.tz_name}. "
            f"Tomorrow is {pretty(today + dt.timedelta(days=1))} ({(today + dt.timedelta(days=1)).isoformat()}).",
            "For dates, pass YYYY-MM-DD or the caller's own words (e.g. 'today', 'tomorrow', 'Monday', "
            "'20 November') to get_available_slots — the tool converts them. Never guess the year.",
        ]
        if self.state["doctors"]:
            lines.append("Doctors (use these exact doctor_id values; NEVER invent or shorten an id):")
            for d in self.state["doctors"]:
                spec = f" ({d['specialization']})" if d["specialization"] else ""
                lines.append(f"- Dr. {d['name']}{spec}: doctor_id {d['id']}")
        else:
            lines.append("Doctors: not loaded yet — call find_doctors to get the doctor_id values.")
        sel_id = self.state.get("selected_doctor_id")
        if sel_id:
            lines.append(f"Selected doctor: Dr. {self.state.get('selected_doctor_name')} (doctor_id {sel_id}).")
        sel_date = self.state.get("selected_date")
        if sel_date:
            lines.append(f"Selected date: {pretty(dt.date.fromisoformat(sel_date))} ({sel_date}). "
                         "Keep this date unless the caller asks for another one.")
            slots = self.state["slots"].get(f"{sel_id}|{sel_date}") if sel_id else None
            if slots:
                by_place: dict = {}
                for s in slots:
                    by_place.setdefault(s["place"] or "location not set", []).append(s["label"])
                offered = "; ".join(f"at {p}: {', '.join(v)}" for p, v in by_place.items())
                lines.append(f"Open times offered for that date — {offered}. To book, pass the time "
                             "(e.g. '7:30 PM') or its slot_start to book_appointment.")
        booked = [v["message"] for v in self.state["bookings"].values() if v["status"] == "booked"]
        if booked:
            lines.append("Already booked in this conversation: " + " | ".join(booked) +
                         " Do not book the same appointment again.")
        return "\n".join(lines) + "\n"
