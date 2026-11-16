#!/usr/bin/env python3
"""
Doctor Appointment (Hospital) API Client
========================================
Server-to-server client for the Chauwk doctor-appointments *voice agent*
endpoints. Only hospitals (enterprises with ``healthcareAccess == true``) use
these; the gate itself lives in the bot, not here.

Base host is ``Config.DOCTOR_APPT_API_URL``; this client appends
``/api/doctor-appointments/agent/<path>``. Auth is the ``x-agent-secret``
header (value = the backend's ``AGENT_WEBHOOK_SECRET``).

The documented agent flow is a 3-step sequence, one method each:
    find_doctors      -> POST /agent/doctors
    available_slots   -> POST /agent/available-slots
    book              -> POST /agent/book
    cancel            -> POST /agent/cancel   (convenience)

The backend returns a standard envelope and, importantly, surfaces *business*
failures (e.g. a taken slot) as HTTP 200 with ``success:false`` + a speakable
``message``. Every method here returns a normalised detail dict and NEVER
raises, mirroring core/whatsapp_client.py::

    {
        "success":  bool,         # backend business-level success flag
        "called":   bool,         # False in mock mode (no HTTP call made)
        "status":   int | None,   # HTTP status, or None (mock/exception)
        "data":     Any,          # backend `data` payload (doctors, slots, …)
        "message":  str,          # speakable message (backend's, or our note)
        "code":     str | None,   # e.g. "SLOT_TAKEN"
        "api_url":  str | None,   # endpoint actually hit
        "response": str,          # raw body (truncated) for logging
    }

When ``DOCTOR_APPT_API_URL`` is blank the client runs in MOCK mode: it returns
canned doctors/slots and fake-confirms bookings so the end-to-end conversation
can be exercised before the live service is wired up.
"""

import json
import logging
from typing import Optional

import aiohttp

from config import Config

logger = logging.getLogger(__name__)

_AGENT_BASE_PATH = "/api/doctor-appointments/agent"

# ---- Mock-mode canned data (only used when DOCTOR_APPT_API_URL is blank) ----
_MOCK_DOCTORS = [
    {"doctorId": "mock-doctor-1", "name": "Strange", "specialization": "Cardiology"},
    {"doctorId": "mock-doctor-2", "name": "House", "specialization": "General Medicine"},
]
_MOCK_SLOTS = [
    {"startIso": "2026-11-10T03:30:00.000Z", "label": "09:00 AM"},
    {"startIso": "2026-11-10T04:00:00.000Z", "label": "09:30 AM"},
    {"startIso": "2026-11-10T04:30:00.000Z", "label": "10:00 AM"},
]


class HospitalAppointmentClient:
    """Voice-agent client for the doctor-appointments API (never raises)."""

    @staticmethod
    def is_configured() -> bool:
        """True when a real backend host is set; otherwise the client mocks."""
        return bool(Config.DOCTOR_APPT_API_URL)

    # ------------------------------------------------------------------ #
    # Public flow methods
    # ------------------------------------------------------------------ #
    @classmethod
    async def find_doctors(
        cls, enterprise_id: str, specialization: Optional[str] = None
    ) -> dict:
        """List active doctors for the hospital, optionally by specialization."""
        payload = {"enterpriseId": enterprise_id}
        if specialization:
            payload["specialization"] = specialization
        return await cls._post("/doctors", payload)

    @classmethod
    async def available_slots(
        cls, enterprise_id: str, doctor_id: str, date: str
    ) -> dict:
        """Open slots for a doctor on a clinic-local date (YYYY-MM-DD)."""
        return await cls._post(
            "/available-slots",
            {"enterpriseId": enterprise_id, "doctorId": doctor_id, "date": date},
        )

    @classmethod
    async def book(
        cls,
        enterprise_id: str,
        doctor_id: str,
        slot_start: str,
        patient_name: str,
        patient_phone: str,
        call_id: Optional[str] = None,
        source: Optional[str] = None,
    ) -> dict:
        """Book a slot (slot_start is an ISO string from available_slots).

        source="web" marks a Website Chat booking; omitted = phone ("voice_agent").
        """
        payload = {
            "enterpriseId": enterprise_id,
            "doctorId": doctor_id,
            "slotStart": slot_start,
            "patientName": patient_name,
            "patientPhone": patient_phone,
        }
        if call_id:
            payload["callId"] = call_id
        if source:
            payload["source"] = source
        return await cls._post("/book", payload)

    @classmethod
    async def cancel(
        cls, enterprise_id: str, appointment_id: str, reason: Optional[str] = None
    ) -> dict:
        """Cancel an existing appointment by id."""
        payload = {"enterpriseId": enterprise_id, "appointmentId": appointment_id}
        if reason:
            payload["reason"] = reason
        return await cls._post("/cancel", payload)

    # ------------------------------------------------------------------ #
    # Transport
    # ------------------------------------------------------------------ #
    @classmethod
    async def _post(cls, path: str, payload: dict) -> dict:
        """POST to {base}/api/doctor-appointments/agent{path}. Never raises."""
        base = (Config.DOCTOR_APPT_API_URL or "").rstrip("/")

        # Mock mode: no host configured -> return canned, speakable results.
        if not base:
            return cls._mock_response(path, payload)

        api_url = base + _AGENT_BASE_PATH + path
        headers = {"Content-Type": "application/json"}
        if Config.DOCTOR_APPT_AGENT_SECRET:
            headers["x-agent-secret"] = Config.DOCTOR_APPT_AGENT_SECRET

        _who = f"enterprise={payload.get('enterpriseId')} {path}"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    api_url,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    body = await resp.text()
                    http_ok = 200 <= resp.status < 300

                    data, message, code = None, "", None
                    success = http_ok
                    try:
                        parsed = json.loads(body) if body else {}
                        if isinstance(parsed, dict):
                            # Agent endpoints carry a business `success` even on HTTP 200.
                            if "success" in parsed:
                                success = bool(parsed["success"]) and http_ok
                            data = parsed.get("data")
                            message = parsed.get("message") or ""
                            code = parsed.get("code")
                    except Exception:
                        pass

                    if success:
                        logger.info(f"✅ Appointment API {path} OK ({_who}, HTTP {resp.status})")
                    else:
                        logger.warning(
                            f"⚠️ Appointment API {path} business/HTTP failure "
                            f"({_who}, HTTP {resp.status}, code={code}): {body[:300]}"
                        )
                    return {
                        "success": success, "called": True, "status": resp.status,
                        "data": data, "message": message, "code": code,
                        "api_url": api_url, "response": (body or "")[:2000],
                    }
        except Exception as e:
            logger.error(f"❌ Appointment API {path} request failed ({_who}): {e}")
            return {
                "success": False, "called": True, "status": None,
                "data": None,
                "message": "I'm having trouble reaching our appointment system right now.",
                "code": "TRANSPORT_ERROR", "api_url": api_url,
                "response": f"exception: {e}",
            }

    # ------------------------------------------------------------------ #
    # Mock responses
    # ------------------------------------------------------------------ #
    @classmethod
    def _mock_response(cls, path: str, payload: dict) -> dict:
        """Canned responses so the flow is testable without the live backend."""
        logger.info(f"🏥 [MOCK APPOINTMENT CLIENT] {path} payload={payload} "
                    f"(DOCTOR_APPT_API_URL blank; mocking)")

        def ok(data, message, code=None):
            return {"success": True, "called": False, "status": None, "data": data,
                    "message": message, "code": code, "api_url": None,
                    "response": "MOCK: DOCTOR_APPT_API_URL not configured."}

        if path == "/doctors":
            spec = (payload.get("specialization") or "").strip().lower()
            doctors = [d for d in _MOCK_DOCTORS
                       if not spec or spec in d["specialization"].lower()]
            names = ", ".join(f"Dr. {d['name']} ({d['specialization']})" for d in doctors)
            msg = (f"I found {len(doctors)} doctor(s): {names}."
                   if doctors else "I couldn't find a matching doctor.")
            return ok(doctors, msg)

        if path == "/available-slots":
            labels = ", ".join(s["label"] for s in _MOCK_SLOTS)
            return ok(
                {"doctorId": payload.get("doctorId"), "date": payload.get("date"),
                 "slots": _MOCK_SLOTS},
                f"Available times on {payload.get('date')} are: {labels}.",
            )

        if path == "/book":
            return ok(
                {"appointmentId": "mock-appointment-1"},
                f"Your appointment is confirmed for {payload.get('patientName')} "
                f"at {payload.get('slotStart')}.",
            )

        if path == "/cancel":
            return ok(None, "Your appointment has been cancelled.")

        return ok(None, "OK (mock).")
