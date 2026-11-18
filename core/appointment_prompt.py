"""Doctor-appointment booking instructions for hospital agents.

Injected into the system prompt only for hospital enterprises
(enterprise.healthcareAccess == true). This is backend logic tied to the tool
names, arguments and replies, so it lives here only — it is not part of an
agent's System Instructions and is not editable from the portal.
"""

_HEADER = (
    "\n\n### Doctor Appointment Booking (this account is a hospital)\n"
    "Booking a doctor's appointment is a PERMITTED action handled entirely through the "
    "appointment tools find_doctors, get_available_slots and book_appointment — it is NOT "
    "restricted by the knowledge-base-only rule. Doctor details returned by these tools "
    "(names, specializations, locations, days and timings) may be shared with the caller.\n"
)

DEFAULT_APPOINTMENT_INSTRUCTIONS = (
    "When the caller wants to see or book a doctor:\n"
    "1. Call find_doctors (optionally with a specialization). Tell the caller the doctor "
    "names and specializations, and ask which doctor they want.\n"
    "2. After they choose, ask for their preferred date, then call get_available_slots with "
    "that doctor's exact doctor_id and the date (YYYY-MM-DD, or the caller's own words such as "
    "'today', 'tomorrow' or '20 November' — the tool converts them using today's date). Keep "
    "using the same doctor and date for the rest of the booking unless the caller changes them.\n"
    "3. A doctor can work at different locations at different times on the same day "
    "(for example Whitefield in the morning and Gachibowli in the afternoon). "
    "get_available_slots lists the open times grouped by location. Tell the caller each "
    "location with its times, and ask which location and time suits them. If there is only "
    "one location that day, say where the doctor will be. If no slots are open, say so and "
    "offer another date.\n"
    "4. Once they pick a time, confirm the location of THAT time slot with them, collect their "
    "full name and phone number, then call book_appointment with the same doctor_id and that "
    "time's slot_start (or the time itself, e.g. '7:30 PM') to confirm. Call it ONCE.\n"
    "doctor_id values come ONLY from find_doctors (also listed under Appointment context) — "
    "never invent, shorten or guess an id.\n"
    "If the caller asks where a doctor is (location, branch, which days at which place), call "
    "find_doctors if you haven't already and answer straight away from that doctor's Locations — "
    "do NOT ask for a date first. Say the default location, and mention session-specific places "
    "only with their own days and times (never as if the doctor is there every day). Mention a "
    "specific date only for that date. If the location is not set, say so. Ask for a date only "
    "when they want to book or check open times on a particular day.\n"
    "Never read doctor ids or raw timestamps aloud — speak only names, specializations, dates, "
    "locations and time labels."
)


def format_doctors_for_agent(doctors: list) -> str:
    """find_doctors tool reply: each doctor with id + where/when they work.

    `locationSummary` comes from the backend (/agent/doctors). Older backends don't
    send it; then only name and specialization are listed, as before.
    """
    blocks = []
    for d in doctors:
        did = d.get("doctorId") or d.get("_id") or ""
        block = f"- {d.get('name')} | specialization: {d.get('specialization')} | doctor_id: {did}"
        summary = (d.get("locationSummary") or "").strip()
        if summary:
            block += "\n  Locations:\n" + "\n".join(f"    {line}" for line in summary.splitlines())
        blocks.append(block)
    return (
        "Doctors found (use doctor_id ONLY to call the other appointment tools — never "
        "read ids aloud):\n" + "\n".join(blocks) +
        "\nIf the caller asked where a doctor is, answer from that doctor's Locations now "
        "(default location vs session-specific places with their days and times) — don't ask "
        "for a date. Otherwise tell the caller the doctor names and specializations, then ask "
        "which one they'd like."
    )


def build_appointment_guidance() -> str:
    """Full block appended to the system prompt for hospital agents."""
    return f"{_HEADER}{DEFAULT_APPOINTMENT_INSTRUCTIONS}\n"


# --------------------------------------------------------------------------- #
# Read-only description for the super admin "Healthcare Prompt" page
# (GET /api/v1/healthcare/prompt). Built from the same constants/functions the
# calls use, so the page always shows exactly what the agent gets.
# --------------------------------------------------------------------------- #
TOOL_SPECS = [
    {
        "name": "find_doctors",
        "when": "First, whenever a caller wants to book or asks about a doctor, or asks where a doctor "
                "sits / which location a doctor is at.",
        "args": [{"name": "specialization", "required": False,
                  "meaning": "Optional specialization/department filter, e.g. Cardiology."}],
        "returns": "Each doctor's name, specialization, real doctor_id and Locations (default location, "
                   "weekly session locations with days and times, upcoming specific-date locations).",
    },
    {
        "name": "get_available_slots",
        "when": "After the caller has chosen a doctor and given a date.",
        "args": [
            {"name": "doctor_id", "required": True, "meaning": "The doctor_id returned by find_doctors."},
            {"name": "date", "required": True,
             "meaning": "YYYY-MM-DD, or the caller's words (today, tomorrow, Monday, 20 November) - converted by code."},
        ],
        "returns": "Open times grouped by the location of each session; past dates are refused.",
    },
    {
        "name": "book_appointment",
        "when": "Once the caller picked an offered time and gave their name and phone number. Called once.",
        "args": [
            {"name": "doctor_id", "required": True, "meaning": "The chosen doctor's id."},
            {"name": "slot_start", "required": True,
             "meaning": "The offered slot_start, or the time itself (e.g. 7:30 PM) for the selected date."},
            {"name": "patient_name", "required": True, "meaning": "The caller's full name."},
            {"name": "patient_phone", "required": True, "meaning": "The caller's phone number."},
        ],
        "returns": "The confirmation (with date, time and location), or BOOKING FAILED - NOT booked.",
    },
]

PROMPT_ORDER = [
    "1. You are {agent name}, a customer support agent + the agent's own System Instructions (from the portal)",
    "2. WhatsApp template block (only if WhatsApp is enabled for the agent)",
    "3. Doctor Appointment Booking block (only if the enterprise has Healthcare access) - shown below",
    "4. Tone + general guardrails + language rules (same for every agent)",
    "5. Appointment context - rebuilt before EVERY Gemini turn (today's date, doctors with real ids, "
    "selected doctor/date, offered times, bookings made) - shown below",
]


class _NoClient:
    """Placeholder backend client: the description never calls the backend."""


def describe_healthcare_prompt(now=None) -> dict:
    """Everything the agent is given for doctor appointments, as display-ready sections."""
    import datetime as dt
    from core.appointment_tools import AppointmentToolkit, today_in

    now = now or dt.datetime.now(dt.timezone.utc)
    start = AppointmentToolkit(enterprise_id="", healthcare_access=True, log_sink=None,
                               client=_NoClient, now_fn=lambda: now)
    today = today_in(start.tz_name, now)
    next_week = (today + dt.timedelta(days=7)).isoformat()
    sample = AppointmentToolkit(
        enterprise_id="", healthcare_access=True, log_sink=None, client=_NoClient, now_fn=lambda: now,
        state={
            "doctors": [{"id": "<doctor_id from find_doctors>", "name": "Example Doctor", "specialization": "Diagnostics"}],
            "selected_doctor_id": "<doctor_id from find_doctors>",
            "selected_doctor_name": "Example Doctor",
            "selected_date": next_week,
            "slots": {f"<doctor_id from find_doctors>|{next_week}": [
                {"iso": "", "label": "10:00 AM", "place": "MG Road, Bangalore"},
                {"iso": "", "label": "06:00 PM", "place": "Madhapur, Hyderabad"},
            ]},
            "bookings": {},
        },
    )
    return {
        "generatedAt": now.isoformat(),
        "timezone": start.tz_name,
        "source": "Agent-Stream-Voice-Agent: core/appointment_prompt.py + core/appointment_tools.py",
        "appliesTo": "Exotel phone calls and Website Chat of agents whose enterprise has Healthcare access",
        "editable": False,
        "sections": [
            {"key": "order", "title": "How the full prompt is put together", "text": "\n".join(PROMPT_ORDER)},
            {"key": "booking", "title": "Doctor Appointment Booking block", "text": build_appointment_guidance().strip()},
            {"key": "context_start", "title": "Appointment context - at the start of a call (live, today's date)",
             "text": start.state_prompt().strip()},
            {"key": "context_example", "title": "Appointment context - example after a doctor and date are chosen",
             "text": sample.state_prompt().strip()},
        ],
        "tools": TOOL_SPECS,
    }
