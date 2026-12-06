#!/usr/bin/env python3
"""
Route Definitions: Call Routes
Exposes REST endpoints for triggering calls, fetching status, and receiving callbacks.
Generates comprehensive OpenAPI Swagger schemas.
"""

import asyncio
from fastapi import APIRouter, HTTPException, Depends, status, Query, Header, UploadFile, File
from pydantic import BaseModel, Field
from typing import Dict, Any, Optional, Union, List
from controllers import call_controller
from core.auto_dialer import clean_phone_cell

router = APIRouter(
    prefix="/api/v1/calls",
    tags=["Call Management"],
    responses={
        401: {"description": "Unauthorized Access - Bearer token missing or invalid"},
        500: {"description": "Internal Server Error"}
    }
)


# === Pydantic Input Schemas for Request Validation ===

class OutboundCallRequest(BaseModel):
    phone_number: str = Field(
        ..., 
        example="+919876543210", 
        description="Target phone number string or comma-separated list of phone numbers (e.g. '+919876543210, +919876543211')."
    )
    customer_name: str = Field(
        "Customer", 
        example="John Doe", 
        description="Name of the customer being called to personalize synthesized greeting."
    )
    enterprise_id: Optional[str] = Field(
        "ent_default",
        example="ent_admin_101",
        description="Enterprise ID to verify and associate the call on behalf of an enterprise admin."
    )
    agent_id: Optional[str] = Field(
        "default",
        example="agent_sales_01",
        description="Agent ID associated with this call for specific AI voice configuration."
    )
    campaign_id: Optional[str] = Field(
        None,
        example="cmp_20260731_a1b2c3d4",
        description="Campaign ID. Automatically generated if omitted."
    )
    campaign_name: Optional[str] = Field(
        None,
        example="Summer Promo 2026",
        description="Human-readable campaign name, persisted and returned in campaign listings."
    )
    context: Optional[Dict[str, Any]] = Field(
        None,
        example={"source": "HubSpot"},
        description="Arbitrary dictionary context to trace conversation history and CRM updates."
    )

    auto_redial: Optional[bool] = Field(
        False,
        description="Auto-dialer: redial unanswered numbers within the campaign's calling hours. Off by default."
    )
    retry_interval_minutes: Optional[int] = Field(
        None,
        example=180,
        description="Auto-dialer: minutes between calls (2-1440, default 180)."
    )
    max_attempts: Optional[int] = Field(
        None,
        example=4,
        description="Auto-dialer: maximum calls per number, the first call included (1-10, default 4)."
    )
    window_start: Optional[str] = Field(
        None,
        example="10:00",
        description="Auto-dialer: calling hours start, HH:MM India time (not before 10:00, default 10:00)."
    )
    window_end: Optional[str] = Field(
        None,
        example="19:00",
        description="Auto-dialer: calling hours end, HH:MM India time (not after 21:00, default 19:00)."
    )

class WebhookCallbackPayload(BaseModel):
    CallSid: str = Field(..., example="ex_call_8e90810557fc4dc4ab5c04", description="Exotel Call identifier.")
    EventType: str = Field(..., example="call.completed", description="The nature of the callback event.")
    Duration: Optional[int] = Field(None, example=45, description="Call duration in seconds.")
    CustomData: Optional[str] = Field(None, description="Optional raw serialised context passed during trigger.")

# === Pydantic Output Schemas for Swagger Documentation ===

class CallActionResponse(BaseModel):
    success: bool = Field(..., json_schema_extra={"example": True})
    call_sid: Optional[str] = Field(None, json_schema_extra={"example": "ex_call_8e90810557fc4dc4ab5c04"})
    call_sids: Optional[List[str]] = Field(None, json_schema_extra={"example": ["ex_call_8e90810557fc4dc4ab5c04"]})
    enterprise_id: Optional[str] = Field(None, json_schema_extra={"example": "ent_admin_101"})
    agent_id: Optional[str] = Field(None, json_schema_extra={"example": "agent_sales_01"})
    campaign_id: Optional[str] = Field(None, json_schema_extra={"example": "cmp_20260731_a1b2c3d4"})
    status: Optional[str] = Field(None, json_schema_extra={"example": "initiated"})
    message: Optional[str] = Field(None, json_schema_extra={"example": "Outbound call request initiated successfully."})
    error: Optional[str] = Field(None, json_schema_extra={"example": None})

class CallStatusDetailsResponse(BaseModel):
    success: bool = Field(..., json_schema_extra={"example": True})
    call_sid: str = Field(..., json_schema_extra={"example": "ex_call_8e90810557fc4dc4ab5c04"})
    status: str = Field(..., json_schema_extra={"example": "completed"})
    duration: Optional[int] = Field(45, json_schema_extra={"example": 45})
    direction: str = Field("outbound", json_schema_extra={"example": "outbound"})
    from_number: Optional[str] = Field(None, json_schema_extra={"example": "+918047190000"})
    to_number: Optional[str] = Field(None, json_schema_extra={"example": "+919876543210"})
    start_time: Optional[str] = Field(None, json_schema_extra={"example": "2026-05-22 10:17:41"})
    price: Optional[Union[str, float]] = Field(None, json_schema_extra={"example": "0.50"})
    error: Optional[str] = Field(None, json_schema_extra={"example": None})

class CampaignCallDetail(BaseModel):
    call_sid: Optional[str] = Field(None, json_schema_extra={"example": "ex_call_8e90810557fc4dc4ab5c04"})
    phone_number: Optional[str] = Field(None, json_schema_extra={"example": "+919876543210"})
    customer_name: Optional[str] = Field(None, json_schema_extra={"example": "John Doe"})
    status: Optional[str] = Field(None, json_schema_extra={"example": "completed"})
    duration: Optional[int] = Field(None, json_schema_extra={"example": 45})
    timestamp: Optional[float] = Field(None, json_schema_extra={"example": 1785228102.8})
    voicemail: Optional[bool] = Field(None, json_schema_extra={"example": False})
    recordingUrl: Optional[str] = Field(None, description="Play link of the call recording (short-lived)")
    recordingDownloadUrl: Optional[str] = Field(None, description="Download link of the call recording (short-lived)")

class CampaignSummary(BaseModel):
    campaign_id: str = Field(..., json_schema_extra={"example": "cmp_20260731_a1b2c3d4"})
    campaign_name: Optional[str] = Field(None, json_schema_extra={"example": "Summer Promo 2026"})
    source_file_name: Optional[str] = Field(None, json_schema_extra={"example": "batch_call_template.xlsx"})
    source_file_url: Optional[str] = Field(None, json_schema_extra={"example": "https://s3.amazonaws.com/..."})
    enterprise_id: str = Field(..., json_schema_extra={"example": "ent_admin_101"})
    agent_id: str = Field(..., json_schema_extra={"example": "agent_sales_01"})
    total_calls: int = Field(..., json_schema_extra={"example": 10})
    completed_calls: int = Field(..., json_schema_extra={"example": 8})
    failed_calls: int = Field(..., json_schema_extra={"example": 1})
    initiated_calls: int = Field(..., json_schema_extra={"example": 1})
    in_progress_calls: int = Field(..., json_schema_extra={"example": 0})
    first_call_timestamp: Optional[float] = Field(None, json_schema_extra={"example": 1785228102.8})
    latest_call_timestamp: Optional[float] = Field(None, json_schema_extra={"example": 1785229000.0})
    calls: List[CampaignCallDetail] = Field(default_factory=list)

class CampaignsResponse(BaseModel):
    success: bool = Field(..., json_schema_extra={"example": True})
    enterprise_id: str = Field(..., json_schema_extra={"example": "ent_admin_101"})
    agent_id: Optional[str] = Field(None, json_schema_extra={"example": "agent_sales_01"})
    total_campaigns: int = Field(..., json_schema_extra={"example": 1})
    campaigns: List[CampaignSummary] = Field(default_factory=list)

# === API Endpoint Route Mappings ===

@router.post(
    "/outbound",
    response_model=CallActionResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Trigger Outbound Lead Call",
    description="Dial an outbound phone call (or batch of numbers) via the Exotel gateway on behalf of an Enterprise Admin & Agent. Auto-generates campaign ID if omitted."
)
async def trigger_call(payload: OutboundCallRequest):
    """Trigger an outbound call using Exotel gateway REST API."""
    target_phones = payload.phone_number
    if not target_phones or not str(target_phones).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Target phone number must be provided in 'phone_number'."
        )

    ad_settings = None
    if payload.auto_redial:
        from core import auto_dialer
        ad_settings = _auto_redial_settings(payload.retry_interval_minutes, payload.max_attempts,
                                            payload.window_start, payload.window_end)
        if not auto_dialer.in_window(auto_dialer._now(), ad_settings["window"]):
            # Auto-redial campaign started outside its calling hours: wait for the start time
            return await _queue_auto_redial(
                [p.strip() for p in str(target_phones).split(",") if p.strip()],
                payload.customer_name, payload.enterprise_id, payload.agent_id, payload.campaign_id,
                payload.campaign_name, ad_settings, payload.context,
            )

    result = await call_controller.initiate_outbound_call(
        phone_number=target_phones,
        customer_name=payload.customer_name,
        enterprise_id=payload.enterprise_id,
        agent_id=payload.agent_id,
        campaign_id=payload.campaign_id,
        campaign_name=payload.campaign_name,
        context=payload.context
    )

    if payload.auto_redial:
        await _register_auto_redial(
            result, payload.customer_name, payload.campaign_name, ad_settings, payload.context
        )
    
    if not result.get("success"):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=result.get("error", "An error occurred initiating outbound call")
        )
        
    return result


def _auto_redial_settings(retry_interval_minutes, max_attempts, window_start, window_end):
    """The portal's auto-redial settings, checked; a wrong value is a 400 with a readable message."""
    from core import auto_dialer
    try:
        return auto_dialer.make_settings(retry_interval_minutes, max_attempts, window_start, window_end)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


def _queued_message(settings, queued):
    from core import auto_dialer
    win = settings["window"]
    start_at = auto_dialer.speak_time(auto_dialer.into_window(auto_dialer._now(), win))
    return (f"Outside calling hours ({auto_dialer.window_text(win)}). "
            f"{queued} call(s) will start on {start_at}.")


def _auto_redial_ids(enterprise_id, agent_id, campaign_id):
    """Same defaults as call_controller.initiate_outbound_call."""
    ent = (enterprise_id or "").strip() or "ent_default"
    ag = (agent_id or "").strip() or "default"
    cmp = (str(campaign_id).strip() if campaign_id else "") or         f"cmp_{datetime.now().strftime('%Y%m%d')}_{uuid.uuid4().hex[:8]}"
    return ent, ag, cmp


async def _queue_auto_redial(phones, customer_name, enterprise_id, agent_id, campaign_id, campaign_name,
                             settings, context):
    """Auto-redial campaign started outside 10 AM - 7 PM: nobody is called now; the first calls
    start at the next allowed time."""
    from core import auto_dialer
    ent, ag, cmp = _auto_redial_ids(enterprise_id, agent_id, campaign_id)
    await auto_dialer.register_campaign(cmp, ent, ag, (campaign_name or "").strip() or None, settings)
    queued = 0
    for ph in phones:
        if await auto_dialer.queue_first_call(cmp, ent, ag, (campaign_name or "").strip() or None, ph,
                                              customer_name, context):
            queued += 1
    return {
        "success": True,
        "campaign_id": cmp,
        "enterprise_id": ent,
        "agent_id": ag,
        "status": "queued",
        "message": _queued_message(settings, queued),
    }


async def _register_auto_redial(result, customer_name, campaign_name, settings, context,
                                phone_numbers=None):
    """Auto-dialer: remember the first attempt of each number so unanswered ones are redialed."""
    try:
        from core import auto_dialer
        cmp_id = result.get("campaign_id")
        if not cmp_id:
            return
        ent, ag = result.get("enterprise_id"), result.get("agent_id")
        await auto_dialer.register_campaign(cmp_id, ent, ag, campaign_name, settings)
        for c in result.get("calls") or []:
            await auto_dialer.register_first_call(cmp_id, ent, ag, campaign_name, c["phone_number"],
                                                  customer_name, context, c["call_sid"])
        failed = result.get("failed_numbers")
        if failed is None and not result.get("success"):
            failed = phone_numbers or []
        for ph in failed or []:
            await auto_dialer.register_first_call(cmp_id, ent, ag, campaign_name, ph, customer_name,
                                                  context, None, result.get("error"))
    except Exception as e:
        logger.error(f"⚠️ [AutoDialer] register failed: {e}")

@router.get(
    "/status/{call_sid}",
    response_model=CallStatusDetailsResponse,
    summary="Retrieve Outbound Call Status",
    description="Inspect the real-time state, connection durations, billing costs, and outcomes of a call using the Exotel session SID."
)
async def get_status(call_sid: str):
    """Retrieve full Call details from telephony service."""
    result = await call_controller.fetch_call_status(call_sid)
    
    if not result.get("success"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=result.get("error", "Call SID not found or unavailable")
        )
        
    return result

from fastapi import Request

@router.post(
    "/webhook",
    summary="Telephony Callback Handler",
    description="Receive callbacks from Exotel gateways to audit call lifecycle (ringing, answers, timeouts, disconnects)."
)
async def call_webhook(request: Request):
    """Register incoming webhooks from carrier callback nodes."""
    content_type = request.headers.get("content-type", "")
    payload = {}
    if "application/x-www-form-urlencoded" in content_type:
        form_data = await request.form()
        payload = dict(form_data)
    else:
        try:
            payload = await request.json()
        except Exception:
            form_data = await request.form()
            payload = dict(form_data)
            
    logger.info(f"📥 Received Exotel webhook payload: {payload}")
    result = await call_controller.process_telephony_webhook(payload)
    
    if not result.get("success"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result.get("error")
        )
        
    return result

# === New Endpoints for Dashboard Outbound Call Status & Batch Calling ===

import logging
import csv
import io
from fastapi import UploadFile, File

logger = logging.getLogger(__name__)

@router.get(
    "/logs",
    summary="Get Filtered Call Logs",
    description="Retrieve historical call logs filtered by enterprise_id, agent_id, phone_number, and direction."
)
async def get_call_logs(
    enterprise_id: Optional[str] = Query(None, description="Enterprise ID to filter call logs"),
    agent_id: Optional[str] = Query(None, description="Agent ID (or Mongo _id) to filter call logs"),
    phone_number: Optional[str] = Query(None, description="Customer or Virtual Phone Number to filter logs"),
    direction: Optional[str] = Query(None, description="Call direction filter ('inbound' or 'outbound')"),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(50, ge=1, le=500, description="Records per page"),
    x_enterprise_id: Optional[str] = Header(None, alias="x-enterprise-id")
):
    ent_id = (enterprise_id or x_enterprise_id or "").strip()
    try:
        from core.mongo_manager import mongo_db
        from bson import ObjectId
        import re
        
        if mongo_db.client is None:
            return {"success": True, "total": 0, "page": page, "limit": limit, "logs": []}
            
        db = mongo_db.client.get_default_database()
        calls_coll = db['Agent_Stream_CallsLogs']
        
        query_clauses = []
        
        if ent_id:
            query_clauses.append({
                "$or": [
                    {"enterprise_id": ent_id},
                    {"enterprise": ent_id},
                    {"company_id": ent_id},
                    {"createdBy": ent_id}
                ]
            })
            
        if agent_id and agent_id.strip():
            target_agent = agent_id.strip()
            target_ids = [target_agent]
            
            from routes.agent_routes import find_agent_by_id_and_enterprise
            from core.agent_resolver import resolve_agent_config
            resolved_agent = await find_agent_by_id_and_enterprise(target_agent, ent_id) if ent_id else None
            if not resolved_agent:
                resolved_agent = await resolve_agent_config(target_agent)
            if resolved_agent:
                if resolved_agent.get("agentId"):
                    target_ids.append(resolved_agent.get("agentId"))
                if resolved_agent.get("_id"):
                    target_ids.append(str(resolved_agent.get("_id")))
                    
            agent_or = []
            for tid in set(target_ids):
                agent_or.extend([
                    {"agentId": tid},
                    {"agent_id": tid}
                ])
                if ObjectId.is_valid(tid):
                    agent_or.append({"_id": ObjectId(tid)})
            query_clauses.append({"$or": agent_or})
            
        if phone_number and phone_number.strip():
            clean_digits = re.sub(r'\D', '', str(phone_number))[-10:]
            if clean_digits:
                rgx = {"$regex": clean_digits}
                query_clauses.append({
                    "$or": [
                        {"phone_number": rgx},
                        {"virtualNumber": rgx},
                        {"to_number": rgx},
                        {"from_number": rgx}
                    ]
                })
                
        if direction and direction.strip().lower() in ["inbound", "outbound"]:
            query_clauses.append({"direction": direction.strip().lower()})
            
        final_filter = {}
        if len(query_clauses) == 1:
            final_filter = query_clauses[0]
        elif len(query_clauses) > 1:
            final_filter = {"$and": query_clauses}
            
        logs_map = {}
        target_colls = ["Agent_Stream_CallsLogs", "outbound_calls"]
        for coll_name in target_colls:
            try:
                cursor = db[coll_name].find(final_filter)
                async for doc in cursor:
                    doc_id = str(doc["_id"])
                    if doc_id not in logs_map:
                        safe_doc = bson_safe(dict(doc)) if 'bson_safe' in globals() else dict(doc)
                        safe_doc["_id"] = doc_id
                        logs_map[doc_id] = safe_doc
            except Exception as ex:
                logger.warning(f"Error querying call logs collection '{coll_name}': {ex}")

        all_logs = list(logs_map.values())
        
        def parse_ts(item):
            ts = item.get("timestamp") or item.get("createdAt") or 0
            if isinstance(ts, (int, float)):
                return float(ts)
            if isinstance(ts, str):
                try:
                    return datetime.fromisoformat(ts).timestamp()
                except Exception:
                    return 0.0
            return 0.0
            
        all_logs.sort(key=parse_ts, reverse=True)
        total_count = len(all_logs)
        skip = (page - 1) * limit
        paginated_logs = all_logs[skip : skip + limit]
        
        return {
            "success": True,
            "total": total_count,
            "page": page,
            "limit": limit,
            "logs": paginated_logs
        }
    except Exception as e:
        logger.error(f"Error querying call logs: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Internal Server Error: {str(e)}"
        )

@router.get(
    "/outbound",
    summary="Get Outbound Call List",
    description="Retrieves a list of all outbound calls from MongoDB to display their status (initiated, ringing, completed, failed) in the admin panel."
)
async def get_outbound_calls():
    try:
        from core.mongo_manager import mongo_db
        if mongo_db.client is None:
            return {"success": True, "calls": []}
        db = mongo_db.client.get_default_database()
        cursor = db['outbound_calls'].find().sort("timestamp", -1)
        calls = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            calls.append(doc)
        return {"success": True, "calls": calls}
    except Exception as e:
        logger.error(f"Error fetching outbound calls: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Internal Server Error: {str(e)}"
        )

from fastapi import Query, UploadFile, File
import uuid
from datetime import datetime

@router.post(
    "/outbound/bulk",
    summary="Bulk Outbound Calls via CSV or Excel",
    description="Upload a CSV or Excel (.xlsx) file containing phone_number and customer_name to initiate a batch of outbound calls."
)
async def trigger_bulk_calls(
    file: UploadFile = File(...),
    enterprise_id: Optional[str] = Query(None, description="Enterprise ID for verification on behalf of enterprise admin"),
    agent_id: Optional[str] = Query(None, description="Agent ID for AI configuration"),
    campaign_id: Optional[str] = Query(None, description="Campaign ID (Auto-generated if omitted)"),
    campaign_name: Optional[str] = Query(None, description="Human-readable campaign name, persisted and returned in campaign listings"),
    auto_redial: bool = Query(False, description="Auto-dialer: redial unanswered numbers within the campaign's calling hours"),
    retry_interval_minutes: Optional[int] = Query(None, description="Auto-dialer: minutes between calls (2-1440, default 180)"),
    max_attempts: Optional[int] = Query(None, description="Auto-dialer: maximum calls per number (1-10, default 4)"),
    window_start: Optional[str] = Query(None, description="Auto-dialer: calling hours start HH:MM (not before 10:00, default 10:00)"),
    window_end: Optional[str] = Query(None, description="Auto-dialer: calling hours end HH:MM (not after 21:00, default 19:00)")
):
    filename = file.filename.lower()
    if not (filename.endswith('.csv') or filename.endswith('.xlsx')):
        raise HTTPException(status_code=400, detail="Only CSV and Excel (.xlsx) files are supported.")
    
    ad_settings = _auto_redial_settings(retry_interval_minutes, max_attempts, window_start, window_end) \
        if auto_redial else None

    # Auto-generate a single campaign_id for this bulk batch if omitted
    batch_campaign_id = campaign_id or f"cmp_bulk_{datetime.now().strftime('%Y%m%d')}_{uuid.uuid4().hex[:8]}"

    try:
        contents = await file.read()
        contacts = []

        # Persist the raw uploaded file to S3 (reusing the same bucket/client
        # already set up for KB document uploads) so the campaign history can
        # show/link back to exactly what was uploaded for this batch. Best
        # effort — if S3 isn't configured or the upload fails, the calls still
        # go through, we just won't have a stored copy for this one campaign.
        source_file_url = None
        try:
            from routes.agent_routes import rag_manager
            if rag_manager.s3_client and rag_manager.bucket_name:
                s3_key = f"outbound-campaigns/{batch_campaign_id}/{file.filename}"
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(
                    None,
                    lambda: rag_manager.s3_client.put_object(
                        Bucket=rag_manager.bucket_name,
                        Key=s3_key,
                        Body=contents
                    )
                )
                source_file_url = await loop.run_in_executor(
                    None,
                    lambda: rag_manager.s3_client.generate_presigned_url(
                        "get_object",
                        Params={"Bucket": rag_manager.bucket_name, "Key": s3_key},
                        ExpiresIn=604800,  # 7 days
                    )
                )
        except Exception as s3_err:
            logger.warning(f"⚠️ Could not persist uploaded batch-call file to S3: {s3_err}")

        if filename.endswith('.csv'):
            decoded = contents.decode('utf-8')
            csv_reader = csv.DictReader(io.StringIO(decoded))
            for row in csv_reader:
                phone = row.get("phone_number") or row.get("phone") or row.get("Phone Number") or row.get("phonenumber")
                name = row.get("customer_name") or row.get("name") or row.get("Customer Name") or row.get("customername") or "Customer"
                r_ent = row.get("enterprise_id") or row.get("enterprise") or enterprise_id
                r_ag = row.get("agent_id") or row.get("agent") or agent_id
                r_cmp = row.get("campaign_id") or row.get("campaign") or batch_campaign_id
                # Per-recipient language override — optional. If a row omits it (or the column
                # isn't present at all), the call falls back to the agent's own default language,
                # same as before this column existed.
                r_lang = row.get("language") or row.get("Language") or row.get("lang")

                if phone:
                    contacts.append({
                        "phone": clean_phone_cell(phone),
                        "name": str(name).strip(),
                        "enterprise_id": r_ent,
                        "agent_id": r_ag,
                        "campaign_id": r_cmp,
                        "language": str(r_lang).strip() if r_lang else None
                    })
        else:
            # Excel parser using openpyxl
            from openpyxl import load_workbook
            wb = load_workbook(io.BytesIO(contents), read_only=True)
            sheet = wb.active
            
            # Read header row
            first_row = next(sheet.iter_rows(max_row=1))
            headers = [cell.value for cell in first_row]
            
            phone_idx = None
            name_idx = None
            ent_idx = None
            ag_idx = None
            cmp_idx = None
            lang_idx = None

            for idx, header in enumerate(headers):
                if header:
                    h = str(header).lower().strip()
                    if h in ["phone_number", "phone", "phone number", "phonenumber"]:
                        phone_idx = idx
                    elif h in ["customer_name", "name", "customer name", "customername"]:
                        name_idx = idx
                    elif h in ["enterprise_id", "enterprise", "enterprise id"]:
                        ent_idx = idx
                    elif h in ["agent_id", "agent", "agent id"]:
                        ag_idx = idx
                    elif h in ["campaign_id", "campaign", "campaign id"]:
                        cmp_idx = idx
                    elif h in ["language", "lang"]:
                        lang_idx = idx

            # Fallbacks if headers are missing
            if phone_idx is None:
                phone_idx = 0
            if name_idx is None:
                name_idx = 1 if len(headers) > 1 else 0

            # Iterate data rows
            for row in sheet.iter_rows(min_row=2, values_only=True):
                if not row or len(row) <= phone_idx:
                    continue
                phone = row[phone_idx]
                name = row[name_idx] if len(row) > name_idx else "Customer"
                r_ent = row[ent_idx] if ent_idx is not None and len(row) > ent_idx else enterprise_id
                r_ag = row[ag_idx] if ag_idx is not None and len(row) > ag_idx else agent_id
                r_cmp = row[cmp_idx] if cmp_idx is not None and len(row) > cmp_idx else batch_campaign_id
                # Optional per-recipient language override — same fallback rule as the CSV path.
                r_lang = row[lang_idx] if lang_idx is not None and len(row) > lang_idx else None

                if phone:
                    contacts.append({
                        "phone": clean_phone_cell(phone),
                        "name": str(name).strip() if name else "Customer",
                        "enterprise_id": str(r_ent).strip() if r_ent else enterprise_id,
                        "agent_id": str(r_ag).strip() if r_ag else agent_id,
                        "campaign_id": str(r_cmp).strip() if r_cmp else batch_campaign_id,
                        "language": str(r_lang).strip() if r_lang else None
                    })

        duplicates_skipped = []
        if auto_redial:
            # one person per number: the same number twice in the file is called once
            from core import auto_dialer
            seen = set()
            unique_contacts = []
            for contact in contacts:
                key = auto_dialer.phone_key(contact["phone"])
                if key and key in seen:
                    duplicates_skipped.append(contact["phone"])
                    continue
                seen.add(key)
                unique_contacts.append(contact)
            contacts = unique_contacts

            if not auto_dialer.in_window(auto_dialer._now(), ad_settings["window"]):
                # started outside its calling hours: queue everyone for the start time
                ent, ag, cmp = _auto_redial_ids(enterprise_id, agent_id, batch_campaign_id)
                await auto_dialer.register_campaign(cmp, ent, ag, campaign_name, ad_settings)
                queued = 0
                for contact in contacts:
                    ctx = {"source_file_name": file.filename}
                    if contact.get("language"):
                        ctx["language"] = contact["language"]
                    if await auto_dialer.queue_first_call(cmp, ent, ag, campaign_name, contact["phone"],
                                                          contact["name"], ctx):
                        queued += 1
                return {
                    "success": True,
                    "campaign_id": cmp,
                    "status": "queued",
                    "message": _queued_message(ad_settings, queued),
                    "duplicates_skipped": duplicates_skipped,
                    "details": [],
                }

        initiated_calls = []
        for contact in contacts:
            phone = contact["phone"]
            name = contact["name"]
            
            # Call initiate_outbound_call controller function
            call_context = {}
            if contact.get("language"):
                call_context["language"] = contact["language"]
            call_context["source_file_name"] = file.filename
            if source_file_url:
                call_context["source_file_url"] = source_file_url
            result = await call_controller.initiate_outbound_call(
                phone_number=phone,
                customer_name=name,
                enterprise_id=contact.get("enterprise_id"),
                agent_id=contact.get("agent_id"),
                campaign_id=contact.get("campaign_id"),
                campaign_name=campaign_name,
                context=call_context
            )
            if auto_redial:
                await _register_auto_redial(result, name, campaign_name, ad_settings,
                                            call_context, phone_numbers=[phone])
            initiated_calls.append({
                "phone_number": phone,
                "customer_name": name,
                "enterprise_id": result.get("enterprise_id"),
                "agent_id": result.get("agent_id"),
                "campaign_id": result.get("campaign_id"),
                "success": result.get("success", False),
                "call_sid": result.get("call_sid"),
                "call_sids": result.get("call_sids"),
                "error": result.get("error")
            })
            
        return {
            "success": True,
            "campaign_id": batch_campaign_id,
            "message": f"Successfully processed file under campaign '{batch_campaign_id}'. Initiated {len(initiated_calls)} calls."
                       + (f" Skipped {len(duplicates_skipped)} repeated number(s)." if duplicates_skipped else ""),
            "details": initiated_calls,
            **({"duplicates_skipped": duplicates_skipped} if duplicates_skipped else {})
        }
    except Exception as e:
        logger.error(f"Error triggering bulk calls: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Internal Server Error: {str(e)}"
        )

@router.get(
    "/campaigns",
    response_model=CampaignsResponse,
    summary="Get Enterprise & Agent Campaign Data",
    description="Retrieve all campaign data and call aggregations executed by an enterprise under a specific agent ID."
)
@router.get(
    "/outbound/campaigns",
    response_model=CampaignsResponse,
    include_in_schema=False
)
async def get_campaign_data(
    enterprise_id: str = Query(..., description="Enterprise ID to filter campaign data"),
    agent_id: Optional[str] = Query(None, description="Optional Agent ID to filter campaigns under the enterprise"),
    campaign_id: Optional[str] = Query(None, description="Optional specific Campaign ID to retrieve")
):
    """Retrieve campaign summaries and call details filtered by enterprise_id and optional agent_id."""
    result = await call_controller.fetch_campaign_data(
        enterprise_id=enterprise_id,
        agent_id=agent_id,
        campaign_id=campaign_id
    )
    
    if not result.get("success"):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=result.get("error", "An error occurred retrieving campaign data")
        )
        
    return result


# === Auto-dialer: campaign progress and controls ===

@router.get("/auto-dialer/campaigns", summary="Auto-redial campaigns with per-status counts")
async def auto_dialer_campaigns(
    enterprise_id: str = Query(...),
    agent_id: Optional[str] = Query(None)
):
    from core import auto_dialer
    return {"success": True, "campaigns": await auto_dialer.list_campaigns(enterprise_id, agent_id)}


@router.get("/auto-dialer/campaigns/{campaign_id}", summary="Auto-redial campaign: every contact and attempt")
async def auto_dialer_campaign_detail(campaign_id: str, enterprise_id: str = Query(...)):
    from core import auto_dialer
    detail = await auto_dialer.campaign_detail(campaign_id, enterprise_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Auto-redial campaign not found.")
    return {"success": True, **detail}


@router.post("/auto-dialer/campaigns/{campaign_id}/pause", summary="Stop further redials for a campaign")
async def auto_dialer_pause(campaign_id: str, enterprise_id: str = Query(...)):
    from core import auto_dialer
    if not await auto_dialer.set_paused(campaign_id, enterprise_id, True):
        raise HTTPException(status_code=404, detail="Auto-redial campaign not found.")
    return {"success": True, "paused": True}


@router.post("/auto-dialer/campaigns/{campaign_id}/resume", summary="Continue redials for a campaign")
async def auto_dialer_resume(campaign_id: str, enterprise_id: str = Query(...)):
    from core import auto_dialer
    if not await auto_dialer.set_paused(campaign_id, enterprise_id, False):
        raise HTTPException(status_code=404, detail="Auto-redial campaign not found.")
    return {"success": True, "paused": False}


@router.post("/auto-dialer/contacts/{contact_id}/cancel", summary="Stop redialing one number")
async def auto_dialer_cancel_contact(contact_id: str, enterprise_id: str = Query(...)):
    from core import auto_dialer
    if not await auto_dialer.cancel_contact(contact_id, enterprise_id):
        raise HTTPException(status_code=404, detail="No pending redial for this number.")
    return {"success": True}


@router.post("/auto-dialer/contacts/{contact_id}/call-now", summary="Call one waiting number now (10 AM - 7 PM only)")
async def auto_dialer_call_now(contact_id: str, enterprise_id: str = Query(...)):
    from core import auto_dialer
    ok, message = await auto_dialer.call_now(contact_id, enterprise_id)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"success": True, "message": message}


@router.get("/auto-dialer/people/{phone}", summary="One person's calls and callbacks across all auto-redial campaigns")
async def auto_dialer_person(phone: str, enterprise_id: str = Query(...)):
    from core import auto_dialer
    return {"success": True, **await auto_dialer.person_history(enterprise_id, phone)}



@router.get("/recording-status", summary="Is call recording working? (on/off, saved count, latest, recent events)")
async def call_recording_status():
    from core.call_recorder import recording_status
    return {"success": True, **await recording_status()}
