#!/usr/bin/env python3
"""
LOCAL chat test page for the HOSPITAL doctor-appointment booking flow.

Mirrors what the modular voice agent does for a hospital (enterprise
healthcareAccess == true), but over text chat and WITHOUT the full backend
stack (no Mongo/Deepgram/Sarvam). Gemini drives the conversation and calls the
three appointment tools, which hit the REAL doctor-appointments agent API:

    find_doctors        -> POST {DOCTOR_APPT_API_URL}/api/doctor-appointments/agent/doctors
    get_available_slots -> POST .../agent/available-slots
    book_appointment    -> POST .../agent/book

Every tool call (endpoint, request, response) is shown in the page so you can
see exactly what the live API returned.

Setup:
    # In local_chat_harness/.env set:
    #   GEMINI_API_KEY=...            (already set for the other harness)
    #   DOCTOR_APPT_API_URL=https://web-api.chauwk.com
    #   DOCTOR_APPT_AGENT_SECRET=...  (same as backend AGENT_WEBHOOK_SECRET)
    #   APPT_ENTERPRISE_ID=6a8edccc18dfae74c2c2173b   (a hospital enterprise _id)
    #   HEALTHCARE_ACCESS=true        (set false to test the demo-meeting redirect)
    python local_chat_harness/appointment_chat.py
    # open http://localhost:8901

Leave DOCTOR_APPT_API_URL blank to run against nothing (the tools will report
they are not configured). Point it at the real host to test live.
"""

import os
import json
import asyncio
import logging
import datetime
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

load_dotenv(Path(__file__).parent / ".env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("appointment_chat")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.6-flash")
PORT = int(os.getenv("APPT_PORT", "8901"))

DOCTOR_APPT_API_URL = os.getenv("DOCTOR_APPT_API_URL", "").rstrip("/")
DOCTOR_APPT_AGENT_SECRET = os.getenv("DOCTOR_APPT_AGENT_SECRET", "")
APPT_ENTERPRISE_ID = os.getenv("APPT_ENTERPRISE_ID", "6a8edccc18dfae74c2c2173b")
HEALTHCARE_ACCESS = os.getenv("HEALTHCARE_ACCESS", "true").strip().lower() in ("1", "true", "yes", "on")
# Force canned responses even when a host is set (useful while the live backend
# isn't configured yet). Mock is also used automatically if no host is set.
APPT_MOCK = os.getenv("APPT_MOCK", "").strip().lower() in ("1", "true", "yes", "on")
_MOCK_ACTIVE = APPT_MOCK or not DOCTOR_APPT_API_URL

_AGENT_BASE_PATH = "/api/doctor-appointments/agent"

# Canned data for mock mode (mirrors core/hospital_client.py).
_MOCK_DOCTORS = [
    {"doctorId": "mock-doctor-1", "name": "Strange", "specialization": "Cardiology"},
    {"doctorId": "mock-doctor-2", "name": "House", "specialization": "General Medicine"},
]
_MOCK_SLOTS = [
    {"startIso": "2026-11-10T03:30:00.000Z", "label": "09:00 AM"},
    {"startIso": "2026-11-10T04:00:00.000Z", "label": "09:30 AM"},
    {"startIso": "2026-11-10T04:30:00.000Z", "label": "10:00 AM"},
]
_TODAY = datetime.date.today().isoformat()

SYSTEM_INSTRUCTION = (
    "You are Asha, the friendly AI receptionist for a hospital, helping callers book doctor "
    "appointments over chat. Booking a doctor's appointment is a PERMITTED action handled entirely "
    "through your tools.\n"
    f"Today's date is {_TODAY}. Resolve relative dates (e.g. 'tomorrow') yourself before calling a tool.\n"
    "Booking flow:\n"
    "1. When the caller wants to see a doctor, call find_doctors (optionally with a specialization). "
    "Tell them the doctor names and specializations and ask which one they'd like.\n"
    "2. After they choose, ask their preferred date, then call get_available_slots with that doctor's "
    "id and the date in YYYY-MM-DD format.\n"
    "3. Read out the available time slots, AND tell the caller where the doctor will be that day (the "
    "location from get_available_slots) — e.g. 'the doctor is available at Indiranagar, Bangalore that "
    "day; would you like to book the slot?' Get their confirmation on the location. If none are open, "
    "say so and offer another date.\n"
    "4. Once they pick a time and confirm the location, collect their full name and phone number, then "
    "call book_appointment to confirm.\n"
    "Never read doctor ids or raw timestamps aloud — speak only names, specializations, dates and time "
    "labels. Keep replies short and warm. If you are missing a required detail (date, name, phone), ask "
    "for it and WAIT — do not guess."
)

_client = None
_client_err = None
try:
    from google import genai
    from google.genai import types
    if GEMINI_API_KEY:
        _client = genai.Client(api_key=GEMINI_API_KEY)
    else:
        _client_err = "GEMINI_API_KEY not set in local_chat_harness/.env"
except Exception as e:  # pragma: no cover
    _client_err = f"google-genai not importable: {e}"


# --------------------------------------------------------------------------- #
# Live appointment API client (self-contained; mirrors core/hospital_client.py)
# --------------------------------------------------------------------------- #
def _mock_appt(path: str, payload: dict) -> dict:
    """Canned responses so the chat flow is testable without the live backend."""
    def ok(data, message):
        return {"success": True, "called": False, "status": None, "data": data,
                "message": message, "code": None, "url": "(mock)", "raw": {"mock": True}}
    if path == "/doctors":
        spec = (payload.get("specialization") or "").strip().lower()
        docs = [d for d in _MOCK_DOCTORS if not spec or spec in d["specialization"].lower()]
        return ok(docs, f"Found {len(docs)} doctor(s).")
    if path == "/available-slots":
        return ok({"doctorId": payload.get("doctorId"), "date": payload.get("date"), "slots": _MOCK_SLOTS,
                   "location": {"area": "Indiranagar", "city": "Bangalore",
                                "state": "Karnataka", "country": "India"}},
                  "Here are the open slots.")
    if path == "/book":
        return ok({"appointmentId": "mock-appointment-1"},
                  f"Your appointment is confirmed for {payload.get('patientName')}.")
    return ok(None, "OK (mock).")


async def _appt_post(path: str, payload: dict) -> dict:
    """POST to the doctor-appointments agent API. Returns a normalised dict."""
    if _MOCK_ACTIVE:
        return _mock_appt(path, payload)
    url = DOCTOR_APPT_API_URL + _AGENT_BASE_PATH + path
    headers = {"Content-Type": "application/json"}
    if DOCTOR_APPT_AGENT_SECRET:
        headers["x-agent-secret"] = DOCTOR_APPT_AGENT_SECRET
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            r = await http.post(url, headers=headers, json=payload)
        try:
            body = r.json()
        except Exception:
            body = {"_raw": r.text}
        http_ok = 200 <= r.status_code < 300
        success = http_ok
        if isinstance(body, dict) and "success" in body:
            success = bool(body["success"]) and http_ok
        return {
            "success": success, "called": True, "status": r.status_code,
            "data": (body.get("data") if isinstance(body, dict) else None),
            "message": (body.get("message") if isinstance(body, dict) else "") or "",
            "code": (body.get("code") if isinstance(body, dict) else None),
            "url": url, "raw": body,
        }
    except Exception as e:
        logger.error(f"Appointment API {path} failed: {e}")
        return {"success": False, "called": True, "status": None, "data": None,
                "message": "I couldn't reach the appointment system.",
                "code": "TRANSPORT_ERROR", "url": url, "raw": f"exception: {e}"}


app = FastAPI(title="Hospital Appointment Test")


@app.get("/health")
async def health():
    return {
        "gemini_ready": _client is not None,
        "gemini_error": _client_err,
        "model": GEMINI_MODEL,
        "appt_api": DOCTOR_APPT_API_URL or "(not set)",
        "appt_mode": "mock" if _MOCK_ACTIVE else "live",
        "secret_set": bool(DOCTOR_APPT_AGENT_SECRET),
        "enterprise_id": APPT_ENTERPRISE_ID,
        "healthcare_access": HEALTHCARE_ACCESS,
    }


@app.post("/chat")
async def chat(request: Request):
    if _client is None:
        return JSONResponse({"ok": False, "error": _client_err or "Gemini not ready."}, status_code=503)
    body = await request.json()
    message = (body.get("message") or "").strip()
    history_in = body.get("history") or []
    if not message:
        return JSONResponse({"ok": False, "error": "message is required"}, status_code=400)

    tool_calls = []

    def _record(tool, args, result):
        tool_calls.append({
            "tool": tool, "args": args,
            "endpoint": result.get("url"),
            "status": result.get("status"),
            "success": result.get("success"),
            "message": result.get("message"),
            "data": result.get("data"),
            "code": result.get("code"),
        })

    async def find_doctors(specialization: str | None = None) -> str:
        """List the doctors at this hospital so the caller can choose one.

        Use this FIRST when a caller wants to book or ask about a doctor's
        appointment. Optionally filter by a specialization (e.g. "Cardiology").

        Args:
            specialization: Optional specialization/department to filter by.
        """
        if not HEALTHCARE_ACCESS:
            res = {"url": None, "status": None, "success": False, "message": "gated", "data": None, "code": "NO_HEALTHCARE"}
            _record("find_doctors", {"specialization": specialization}, res)
            return ("Appointment booking isn't set up for this account. Ask the caller whether they're "
                    "instead looking to schedule a demo meeting.")
        result = await _appt_post("/doctors", _with_ent({"specialization": specialization} if specialization else {}))
        _record("find_doctors", {"specialization": specialization}, result)
        doctors = result.get("data") or []
        if not result.get("success") or not doctors:
            return result.get("message") or "I couldn't find any doctors for that request right now."
        lines = []
        for d in doctors:
            did = d.get("doctorId") or d.get("_id") or ""
            lines.append(f"- {d.get('name')} | specialization: {d.get('specialization')} | doctor_id: {did}")
        return ("Doctors found (use doctor_id ONLY for the other tools — never read ids aloud):\n"
                + "\n".join(lines) +
                "\nTell the caller the names and specializations and ask which doctor they'd like.")

    async def get_available_slots(doctor_id: str, date: str) -> str:
        """Get a doctor's open appointment slots on a specific date.

        Args:
            doctor_id: The chosen doctor's id, exactly as returned by find_doctors.
            date: The requested date in YYYY-MM-DD format.
        """
        if not HEALTHCARE_ACCESS:
            return "Appointment booking isn't available for this account."
        if not (doctor_id or "").strip():
            return "I need to know which doctor first — use find_doctors to list them."
        import re as _re
        if not _re.match(r"^\d{4}-\d{2}-\d{2}$", (date or "").strip()):
            return "Please capture the appointment date in YYYY-MM-DD format first."
        result = await _appt_post("/available-slots", _with_ent({"doctorId": doctor_id.strip(), "date": date.strip()}))
        _record("get_available_slots", {"doctor_id": doctor_id, "date": date}, result)
        data = result.get("data") or {}
        slots = data.get("slots") or []
        if not result.get("success"):
            return result.get("message") or "I couldn't check availability right now."
        if not slots:
            return ((result.get("message") or f"There are no open slots on {date}.") +
                    " Ask the caller if they'd like to try a different date.")
        lines = []
        for s in slots:
            iso = s.get("startIso") or s.get("start") or ""
            lines.append(f"- {s.get('label')} | slot_start: {iso}")
        _loc = data.get("location") or {}
        _loc_str = ", ".join(x for x in [_loc.get("area"), _loc.get("city")] if x) if isinstance(_loc, dict) else ""
        loc_line = (
            f"\nOn {date} the doctor will be at: {_loc_str}. Tell the caller the doctor is available at "
            "this location and ask whether they're willing to book the slot there before proceeding."
            if _loc_str else ""
        )
        return (f"Open slots on {date} (speak only the labels; pass slot_start to book_appointment):\n"
                + "\n".join(lines) + loc_line + "\nAsk the caller which time they'd like.")

    async def book_appointment(doctor_id: str, slot_start: str, patient_name: str, patient_phone: str) -> str:
        """Book a doctor's appointment slot for the caller and confirm it.

        Args:
            doctor_id: The chosen doctor's id from find_doctors.
            slot_start: The exact slot_start (ISO timestamp) from get_available_slots.
            patient_name: The caller's full name.
            patient_phone: The caller's phone number in international format.
        """
        if not HEALTHCARE_ACCESS:
            return ("Appointment booking isn't set up for this account. Ask the caller if they instead "
                    "want to schedule a demo meeting.")
        missing = [n for n, v in (("doctor", doctor_id), ("appointment time", slot_start),
                                  ("full name", patient_name), ("phone number", patient_phone))
                   if not (v or "").strip()]
        if missing:
            return "Before I can book, I still need the caller's " + ", ".join(missing) + "."
        result = await _appt_post("/book", _with_ent({
            "doctorId": doctor_id.strip(), "slotStart": slot_start.strip(),
            "patientName": patient_name.strip(), "patientPhone": patient_phone.strip(),
            "callId": "chat-test",
        }))
        _record("book_appointment", {"doctor_id": doctor_id, "slot_start": slot_start,
                                     "patient_name": patient_name, "patient_phone": patient_phone}, result)
        if result.get("message"):
            return result["message"]
        if result.get("success"):
            return "Your appointment is confirmed."
        return "I couldn't complete the booking. Please ask the caller to choose another time slot."

    try:
        contents = []
        for turn in history_in[-10:]:
            role = "user" if turn.get("role") == "user" else "model"
            text = str(turn.get("text") or "")
            if text:
                contents.append(types.Content(role=role, parts=[types.Part.from_text(text=text)]))
        contents.append(types.Content(role="user", parts=[types.Part.from_text(text=message)]))

        response = None
        for attempt in range(5):
            tool_calls.clear()
            try:
                response = await _client.aio.models.generate_content(
                    model=GEMINI_MODEL,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION,
                        tools=[find_doctors, get_available_slots, book_appointment],
                    ),
                )
                break
            except Exception as e:
                msg = str(e)
                if any(s in msg for s in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "overloaded")) and attempt < 4:
                    await asyncio.sleep(1.5 * (attempt + 1)); continue
                raise
        reply = (response.text or "").strip()
    except Exception as e:
        logger.error(f"Gemini error: {e}", exc_info=True)
        return JSONResponse({"ok": False, "error": f"Gemini error: {e}"}, status_code=500)

    return {"ok": True, "reply": reply, "tool_calls": tool_calls}


def _with_ent(payload: dict) -> dict:
    """Attach the configured enterpriseId to an agent-API payload."""
    return {"enterpriseId": APPT_ENTERPRISE_ID, **payload}


PAGE_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1.0"/>
<title>Hospital Appointment — Chat Test</title>
<style>
 :root{
   --brandgrad:linear-gradient(135deg,#0ea5e9 0%,#2563eb 100%);
   --page:#eef1f6; --surface:#ffffff; --line:#e6e9ef; --text:#111827; --muted:#8a93a3;
 }
 *{box-sizing:border-box;margin:0;padding:0}
 html,body{height:100%}
 body{font-family:'Segoe UI',system-ui,-apple-system,Roboto,sans-serif;background:var(--page);
   background-image:radial-gradient(circle at 15% 15%,rgba(14,165,233,.10),transparent 42%),radial-gradient(circle at 85% 85%,rgba(37,99,235,.10),transparent 42%);
   min-height:100vh;display:flex;align-items:center;justify-content:center;gap:18px;padding:20px;flex-wrap:wrap}
 .widget{width:100%;max-width:430px;height:min(92vh,780px);display:flex;flex-direction:column;
   background:var(--surface);border-radius:20px;overflow:hidden;
   box-shadow:0 24px 60px rgba(17,24,39,.18),0 2px 8px rgba(17,24,39,.06)}
 .whead{background:var(--brandgrad);color:#fff;padding:16px 18px;display:flex;align-items:center;gap:12px}
 .avatar{width:42px;height:42px;border-radius:50%;background:rgba(255,255,255,.18);display:flex;
   align-items:center;justify-content:center;font-weight:800;font-size:1.2rem;border:1.5px solid rgba(255,255,255,.4);flex:0 0 auto}
 .hname{font-weight:700;font-size:1rem;line-height:1.2}
 .hstatus{font-size:.78rem;opacity:.92;display:flex;align-items:center;gap:6px;margin-top:2px}
 .dot{width:8px;height:8px;border-radius:50%;background:#34d399;animation:pulse 1.8s infinite}
 @keyframes pulse{0%{box-shadow:0 0 0 0 rgba(52,211,153,.6)}70%{box-shadow:0 0 0 7px rgba(52,211,153,0)}100%{box-shadow:0 0 0 0 rgba(52,211,153,0)}}
 .log{flex:1;overflow-y:auto;overflow-x:hidden;background:var(--page);padding:18px 16px;display:flex;flex-direction:column;gap:4px}
 .grp{display:flex;flex-direction:column;margin-bottom:8px}
 .grp.user{align-items:flex-end} .grp.agent{align-items:flex-start}
 .bubble{max-width:82%;padding:10px 14px;border-radius:18px;line-height:1.45;font-size:.93rem;white-space:pre-wrap;word-wrap:break-word;box-shadow:0 1px 1px rgba(17,24,39,.05)}
 .agent .bubble{background:var(--surface);color:var(--text);border:1px solid var(--line);border-bottom-left-radius:5px}
 .user .bubble{background:var(--brandgrad);color:#fff;border-bottom-right-radius:5px}
 .time{font-size:.68rem;color:var(--muted);margin:3px 6px 0}
 .tool{align-self:flex-start;max-width:92%;margin:2px 0 6px;font-size:.72rem;border:1px solid var(--line);
   border-left:3px solid #0ea5e9;border-radius:8px;background:#f8fbff;padding:7px 10px;color:#334155}
 .tool b{color:#0369a1}
 .tool .ok{color:#15803d;font-weight:700} .tool .bad{color:#b91c1c;font-weight:700}
 .tool pre{margin:4px 0 0;white-space:pre-wrap;word-break:break-word;font-size:.68rem;color:#475569;max-height:140px;overflow:auto}
 .typing{display:flex;gap:4px;padding:13px 16px;background:var(--surface);border:1px solid var(--line);border-radius:18px;border-bottom-left-radius:5px;width:fit-content}
 .typing span{width:7px;height:7px;border-radius:50%;background:#b8c0cf;animation:bob 1.2s infinite}
 .typing span:nth-child(2){animation-delay:.2s} .typing span:nth-child(3){animation-delay:.4s}
 @keyframes bob{0%,60%,100%{transform:translateY(0);opacity:.5}30%{transform:translateY(-5px);opacity:1}}
 .winput{display:flex;align-items:center;gap:10px;padding:12px 14px;background:var(--surface);border-top:1px solid var(--line)}
 .winput input{flex:1;padding:12px 16px;background:var(--page);border:1px solid var(--line);border-radius:24px;color:var(--text);font-size:.95rem;outline:none}
 .winput input:focus{border-color:#2563eb;background:#fff}
 .sendbtn{width:44px;height:44px;flex:0 0 auto;border:none;border-radius:50%;background:var(--brandgrad);color:#fff;cursor:pointer;display:flex;align-items:center;justify-content:center;transition:transform .12s,opacity .12s}
 .sendbtn:hover{transform:scale(1.06)} .sendbtn:disabled{opacity:.5;cursor:not-allowed;transform:none}
 .sendbtn svg{width:19px;height:19px}
 .err{align-self:center;color:#dc2626;font-size:.82rem;text-align:center;padding:6px}
 .side{width:300px;max-width:92vw;background:var(--surface);border-radius:16px;border:1px solid var(--line);
   padding:16px 18px;font-size:.82rem;color:#334155;box-shadow:0 8px 24px rgba(17,24,39,.08);align-self:flex-start}
 .side h3{font-size:.95rem;margin-bottom:8px;color:#0369a1}
 .side .row{display:flex;justify-content:space-between;gap:10px;padding:4px 0;border-bottom:1px dashed #eef1f6}
 .side .row span:last-child{font-weight:600;text-align:right;word-break:break-all}
 .side .tips{margin-top:10px;font-size:.78rem;color:#64748b;line-height:1.5}
 .pill{display:inline-block;padding:1px 7px;border-radius:999px;font-size:.72rem;font-weight:700}
 .pill.live{background:#dcfce7;color:#15803d} .pill.off{background:#fee2e2;color:#b91c1c}
</style></head><body>
<div class="widget">
 <div class="whead">
  <div class="avatar">🏥</div>
  <div><div class="hname">Hospital Appointments</div><div class="hstatus"><span class="dot"></span> Asha · Chat Test</div></div>
 </div>
 <div class="log" id="log"></div>
 <div class="winput">
  <input id="input" placeholder="e.g. I'd like to see a cardiologist…" autocomplete="off"/>
  <button class="sendbtn" id="send" aria-label="Send">
   <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 2 11 13"/><path d="M22 2 15 22 11 13 2 9z"/></svg>
  </button>
 </div>
</div>
<div class="side" id="side">
 <h3>Test status</h3>
 <div id="status">loading…</div>
 <div class="tips">
   Try: <i>"I want to book an appointment with a cardiologist"</i> → pick a doctor →
   give a date → pick a slot → give your name &amp; phone. Each tool call and the
   live API response appear inline in the chat.
 </div>
</div>
<script>
 const logEl=document.getElementById('log'),inputEl=document.getElementById('input'),sendBtn=document.getElementById('send');
 const history=[];
 function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
 function now(){return new Date().toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'})}
 function bubble(role,text){const g=document.createElement('div');g.className='grp '+role;
   g.innerHTML='<div class="bubble">'+esc(text)+'</div><div class="time">'+now()+'</div>';
   logEl.appendChild(g);logEl.scrollTop=logEl.scrollHeight;return g}
 function toolCard(tc){const d=document.createElement('div');d.className='tool';
   const ok=tc.success?'<span class="ok">success</span>':'<span class="bad">fail'+(tc.code?(' · '+esc(tc.code)):'')+'</span>';
   let html='<b>🔧 '+esc(tc.tool)+'</b> → '+ok+(tc.status?(' · HTTP '+tc.status):'');
   if(tc.endpoint) html+='<pre>POST '+esc(tc.endpoint)+'\\nargs: '+esc(JSON.stringify(tc.args))+'</pre>';
   // NB: intentionally do NOT dump tc.data/tc.message here — the agent bubble
   // already states the result in prose; showing it again looked like a double answer.
   d.innerHTML=html;logEl.appendChild(d);logEl.scrollTop=logEl.scrollHeight}
 function showTyping(){const g=document.createElement('div');g.className='grp agent';
   g.innerHTML='<div class="typing"><span></span><span></span><span></span></div>';
   logEl.appendChild(g);logEl.scrollTop=logEl.scrollHeight;return g}
 function err(t){const d=document.createElement('div');d.className='err';d.textContent=t;logEl.appendChild(d);logEl.scrollTop=logEl.scrollHeight}
 async function send(){const text=inputEl.value.trim();if(!text)return;inputEl.value='';
   bubble('user',text);history.push({role:'user',text});
   sendBtn.disabled=true;const t=showTyping();
   try{const r=await fetch('/chat',{method:'POST',headers:{'Content-Type':'application/json'},
       body:JSON.stringify({message:text,history:history.slice(0,-1)})});
     const d=await r.json();t.remove();
     if(!d.ok){err(d.error||'Something went wrong.');return}
     (d.tool_calls||[]).forEach(toolCard);
     if(d.reply){bubble('agent',d.reply);history.push({role:'model',text:d.reply})}
   }catch(e){t.remove();err('Network error. Please try again.')}
   finally{sendBtn.disabled=false;inputEl.focus()}}
 sendBtn.addEventListener('click',send);inputEl.addEventListener('keydown',e=>{if(e.key==='Enter')send()});
 async function loadStatus(){try{const h=await(await fetch('/health')).json();
   const pill=h.appt_mode==='live'?'<span class="pill live">LIVE</span>':'<span class="pill off">MOCK</span>';
   document.getElementById('status').innerHTML=
     '<div class="row"><span>Appt API</span><span>'+pill+'</span></div>'+
     '<div class="row"><span>Host</span><span>'+esc(h.appt_api)+'</span></div>'+
     '<div class="row"><span>Secret</span><span>'+(h.secret_set?'set':'<b style=color:#b91c1c>missing</b>')+'</span></div>'+
     '<div class="row"><span>Enterprise</span><span>'+esc(h.enterprise_id)+'</span></div>'+
     '<div class="row"><span>healthcareAccess</span><span>'+(h.healthcare_access?'true':'false (demo redirect)')+'</span></div>'+
     '<div class="row"><span>Gemini</span><span>'+(h.gemini_ready?esc(h.model):'<b style=color:#b91c1c>not ready</b>')+'</span></div>';
 }catch(e){document.getElementById('status').textContent='status unavailable'}}
 loadStatus();
 setTimeout(()=>bubble('agent',"Hello! I'm Asha from the hospital 🏥 I can help you book a doctor's appointment. Who would you like to see?"),300);
 inputEl.focus();
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(PAGE_HTML)


if __name__ == "__main__":
    import uvicorn
    print("\n" + "=" * 58)
    print("Hospital Appointment — Chat Test")
    print("=" * 58)
    print(f"  Gemini ready : {_client is not None}  ({_client_err or 'ok'})")
    print(f"  Appt API     : {DOCTOR_APPT_API_URL or '(not set — tools will report not-configured)'}")
    print(f"  Secret set   : {bool(DOCTOR_APPT_AGENT_SECRET)}")
    print(f"  Enterprise   : {APPT_ENTERPRISE_ID}")
    print(f"  healthcare   : {HEALTHCARE_ACCESS}")
    print(f"  Open         : http://localhost:{PORT}")
    print("=" * 58 + "\n")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="info")
