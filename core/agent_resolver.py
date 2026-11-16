import logging
import re
from typing import Any
from bson import ObjectId
from core.mongo_manager import mongo_db
from controllers.bot_controller import get_company_id_by_phone

logger = logging.getLogger(__name__)

SUPPORTED_LANGUAGES = [
    {"code": "en-IN", "name": "English (Indian)"},
    {"code": "hi-IN", "name": "Hindi (हिन्दी)"},
    {"code": "te-IN", "name": "Telugu (తెలుగు)"},
    {"code": "ta-IN", "name": "Tamil (தமிழ்)"},
    {"code": "kn-IN", "name": "Kannada (ಕನ್ನಡ)"},
    {"code": "ml-IN", "name": "Malayalam (മലയാളം)"},
    {"code": "mr-IN", "name": "Marathi (मराठी)"},
    {"code": "bn-IN", "name": "Bengali (বাংলা)"},
    {"code": "gu-IN", "name": "Gujarati (ગુજરાતી)"},
    {"code": "pa-IN", "name": "Punjabi (ਪੰਜਾਬੀ)"},
    {"code": "od-IN", "name": "Odia (ଓଡ଼ିଆ)"}
]

SUPPORTED_LANGUAGE_CODES = {item["code"] for item in SUPPORTED_LANGUAGES}
DEFAULT_LANGUAGE_CODE = "en-IN"

# Build language lookup map mapping names, scripts, aliases, and short codes to canonical code
LANGUAGE_CODE_MAP: dict[str, str] = {}
for _item in SUPPORTED_LANGUAGES:
    _code = _item["code"]
    _name = _item["name"]
    LANGUAGE_CODE_MAP[_code.lower()] = _code
    LANGUAGE_CODE_MAP[_code.lower().replace("-", "_")] = _code
    LANGUAGE_CODE_MAP[_name.lower()] = _code
    if "(" in _name:
        _eng = _name.split("(")[0].strip().lower()
        _native = _name.split("(")[1].replace(")", "").strip().lower()
        LANGUAGE_CODE_MAP[_eng] = _code
        LANGUAGE_CODE_MAP[_native] = _code
    _prefix = _code.split("-")[0].lower()
    LANGUAGE_CODE_MAP[_prefix] = _code

LANGUAGE_CODE_MAP.update({
    "en-us": "en-IN",
    "en-gb": "en-IN",
    "english (india)": "en-IN",
    "indian english": "en-IN",
    "or": "od-IN",
    "or-in": "od-IN",
    "or_in": "od-IN",
    "odia": "od-IN",
    "oriya": "od-IN",
    "bangla": "bn-IN",
    "panjabi": "pa-IN",
})

def normalize_language_code(raw: Any) -> str | None:
    """Normalizes any display name, partial code, or script name to a canonical Sarvam language code.
    
    Examples:
        "English (Indian)" -> "en-IN"
        "Telugu (తెలుగు)" -> "te-IN"
        "en" -> "en-IN"
        "te" -> "te-IN"
        "te-IN" -> "te-IN"
        "English (Indian)-IN" -> "en-IN"
    """
    if raw is None or not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None

    # 1. Exact match with supported codes (case-insensitive)
    for code in SUPPORTED_LANGUAGE_CODES:
        if val.lower() == code.lower() or val.lower().replace("_", "-") == code.lower():
            return code

    # 2. Direct lookup in pre-built map
    lower = val.lower()
    if lower in LANGUAGE_CODE_MAP:
        return LANGUAGE_CODE_MAP[lower]

    # 3. Strip accidental trailing '-in' or '_in' (e.g. from prior bug adding -IN to display names)
    stripped = re.sub(r'[\-_]in$', '', lower, flags=re.IGNORECASE).strip()
    if stripped in LANGUAGE_CODE_MAP:
        return LANGUAGE_CODE_MAP[stripped]

    # 4. Check if string starts with any known code prefix or English name
    for key, code in LANGUAGE_CODE_MAP.items():
        if len(key) >= 2:
            if lower == key or lower.startswith(key + " ") or lower.startswith(key + "(") or lower.startswith(key + "-"):
                return code

    return None

def normalize_languages_list(
    raw_langs: Any,
    primary_lang: Any = None
) -> tuple[str, list[str]]:
    """Normalizes language (primary) and languages (list) into canonical Sarvam language codes.
    
    Returns (primary_code, list_of_codes).
    Guarantees that primary_code is always a supported code (defaulting to 'en-IN'),
    and list_of_codes starts with primary_code and contains only unique supported codes.
    """
    resolved: list[str] = []
    
    norm_primary = None
    if isinstance(primary_lang, str) and primary_lang.strip():
        norm_primary = normalize_language_code(primary_lang)
    elif isinstance(primary_lang, list) and primary_lang:
        norm_primary = normalize_language_code(str(primary_lang[0]))

    candidates: list[str] = []
    if isinstance(raw_langs, list):
        for item in raw_langs:
            if item is not None:
                candidates.append(str(item).strip())
    elif isinstance(raw_langs, str) and raw_langs.strip():
        candidates = [c.strip() for c in raw_langs.split(",") if c.strip()]

    for c in candidates:
        code = normalize_language_code(c)
        if code and code not in resolved:
            resolved.append(code)

    if norm_primary:
        if norm_primary in resolved:
            resolved.remove(norm_primary)
        resolved.insert(0, norm_primary)
        primary = norm_primary
    elif resolved:
        primary = resolved[0]
    else:
        primary = DEFAULT_LANGUAGE_CODE
        resolved = [DEFAULT_LANGUAGE_CODE]

    return primary, resolved

def _sanitize_agent_doc(agent: dict | None) -> dict | None:
    if not agent:
        return None
    cleaned = dict(agent)
    for k, v in list(cleaned.items()):
        if isinstance(v, ObjectId):
            cleaned[k] = str(v)
    # Ensure per-agent voice_bot_mode is set (defaulting to 'modular' if omitted).
    # Also accept "voiceBotMode" (camelCase) — the admin portal's Node backend writes
    # the mode under that key, which this snake_case lookup was silently missing,
    # so every agent set to Realtime kept resolving to the "modular" default.
    resolved_mode = str(
        cleaned.get("voice_bot_mode") or cleaned.get("voiceBotMode") or cleaned.get("mode") or "modular"
    ).lower().strip()
    if resolved_mode not in ["modular", "realtime"]:
        resolved_mode = "modular"
    cleaned.pop("mode", None)
    cleaned.pop("voiceBotMode", None)
    cleaned["voice_bot_mode"] = resolved_mode

    # Normalise language and languages to codes using the supported list
    # (e.g. "English (Indian)" -> en-IN, "Telugu (తెలుగు)" -> te-IN, "en" -> en-IN)
    primary_lang, resolved_langs = normalize_languages_list(
        raw_langs=cleaned.get("languages") or cleaned.get("allowedLanguages"),
        primary_lang=cleaned.get("language")
    )
    cleaned["language"] = primary_lang
    cleaned["languages"] = resolved_langs
    if "allowedLanguages" in cleaned:
        cleaned["allowedLanguages"] = list(resolved_langs)

    return cleaned

async def resolve_agent_config(destination_id: str) -> dict | None:
    """
    Resolves the voice agent configuration based on the incoming SIP destination ID or phone number.
    """
    if not mongo_db.client or not destination_id:
        return None
        
    try:
        db = mongo_db.client.get_default_database()
        collections_to_search = ['exotel_agents']  # Exotel agents only, never ElevenLabs
        
        for coll_name in collections_to_search:
            agents_collection = db[coll_name]
            
            # 1. Search directly by custom agentId
            agent = await agents_collection.find_one({"agentId": destination_id, "status": "active"})
            if agent:
                logger.info(f"🎯 Dynamic agent resolved by Agent ID in {coll_name}: {agent.get('name')} ({agent.get('agentId')})")
                return _sanitize_agent_doc(agent)
    
            # 2. Search by MongoDB _id (string or ObjectId)
            agent = await agents_collection.find_one({"_id": destination_id, "status": "active"})
            if not agent and ObjectId.is_valid(destination_id):
                agent = await agents_collection.find_one({"_id": ObjectId(destination_id), "status": "active"})
            if agent:
                logger.info(f"🎯 Dynamic agent resolved by MongoDB _id in {coll_name}: {agent.get('name')} ({agent.get('agentId')})")
                return _sanitize_agent_doc(agent)
    
            # 3. Search by assigned virtualNumber in MongoDB (exact match)
            agent = await agents_collection.find_one({"virtualNumber": destination_id})
            if agent:
                logger.info(f"🎯 Dynamic agent resolved by Virtual Number in {coll_name}: {agent.get('name')} ({agent.get('agentId')})")
                return _sanitize_agent_doc(agent)
    
            # 4. Search by digits of virtualNumber (last 10 digits regex match)
            clean_10 = re.sub(r'\D', '', str(destination_id))[-10:] if destination_id else ""
            if clean_10 and len(clean_10) >= 7:
                agent = await agents_collection.find_one({"virtualNumber": {"$regex": clean_10}})
                if agent:
                    logger.info(f"🎯 Dynamic agent resolved by Virtual Number Regex ({clean_10}) in {coll_name}: {agent.get('name')} ({agent.get('agentId')})")
                    return _sanitize_agent_doc(agent)
                
            # 5. Search by phone number mapping (using Company SQL lookup)
            company_id = await get_company_id_by_phone(destination_id)
            if company_id:
                # Load the active agent bound to this phone or the most recently updated active agent
                if clean_10:
                    agent = await agents_collection.find_one({
                        "$and": [
                            {"virtualNumber": {"$regex": clean_10}},
                            {"$or": [
                                {"enterprise": company_id},
                                {"company_id": company_id}
                            ]},
                            {"status": "active"}
                        ]
                    })
                if not agent:
                    agent = await agents_collection.find_one(
                        {"enterprise": company_id, "status": "active"},
                        sort=[("updatedAt", -1)]
                    )
                if not agent:
                    agent = await agents_collection.find_one(
                        {"company_id": company_id, "status": "active"},
                        sort=[("updatedAt", -1)]
                    )
                if agent:
                    logger.info(f"🎯 Dynamic agent resolved for company {company_id} via phone {destination_id} in {coll_name}: {agent.get('name')}")
                    return _sanitize_agent_doc(agent)

    except Exception as e:
        logger.error(f"❌ Failed to resolve agent config: {e}")
        
    return None

async def get_enterprise_doc(enterprise_id: str) -> dict | None:
    """Fetch an enterprise document by id from the `enterprises` collection.

    ObjectId-aware: accepts either a 24-hex ObjectId string or a raw id and
    matches on `_id`. Returns the raw Mongo document (including fields such as
    `healthcareAccess`, `hospitalId`, `email`, `userName`) or None on miss/error.
    """
    if not mongo_db.client or not enterprise_id:
        return None
    try:
        db = mongo_db.client.get_default_database()
        ent_id = ObjectId(enterprise_id) if ObjectId.is_valid(enterprise_id) else enterprise_id
        return await db['enterprises'].find_one({"_id": ent_id})
    except Exception as e:
        logger.error(f"Failed to fetch enterprise doc for ID {enterprise_id}: {e}")
    return None


async def get_company_name(company_id: str) -> str | None:
    """Helper to query MongoDB database for company name by ID"""
    if not mongo_db.client:
        return None
    try:
        db = mongo_db.client.get_default_database()
        companies_collection = db['companies']
        company = await companies_collection.find_one({"company_id": company_id})
        if company:
            return company.get("name")
    except Exception as e:
        logger.error(f"Failed to lookup company name in MongoDB for ID {company_id}: {e}")
    return None

