"""
Sends a voice agent's WhatsApp template through the Chauwk WhatsApp service
(WhatsappAutomation) instead of calling Meta directly:

    POST {WHATSAPP_SERVICE_URL}/api/internal/voice-agent/send-whatsapp
    x-api-key / Authorization: Bearer {INTERNAL_API_KEY}   (fallback: WHATSAPP_API_TOKEN)

The service picks the sending account (tenantId = the enterprise's own
connected account; no tenantId = Chauwk's account), adds a DOCUMENT / IMAGE /
VIDEO header from the template's mediaId, and re-uploads expired media
automatically.

Which template is sent:
  - the agent's own template (exotel_agents.whatsappTemplate), passed as
    `template`, if the agent has one;
  - otherwise the company default (enterprises.whatsappAccount.selectedTemplate),
    which the service reads itself.

Returns the same result shape as WhatsAppClient.send_template so the
whatsapp_logs record stays unchanged:
    {"called", "api_url", "status", "message_id", "response", "success"}
"""

import json
import logging
import re
from typing import Optional

import aiohttp
from bson import ObjectId

from config import Config

logger = logging.getLogger(__name__)

SEND_PATH = "/api/internal/voice-agent/send-whatsapp"


def service_base_url() -> str:
    """WHATSAPP_SERVICE_URL, or the scheme+host of the older WHATSAPP_API_URL."""
    base = (getattr(Config, "WHATSAPP_SERVICE_URL", "") or "").strip()
    if not base:
        legacy = (Config.WHATSAPP_API_URL or "").strip()
        m = re.match(r"^(https?://[^/]+)", legacy)
        base = m.group(1) if m else ""
    return base.rstrip("/")


def agent_template_payload(wa_cfg: dict) -> Optional[dict]:
    """The agent's own template in the service's `template` shape, or None."""
    name = (wa_cfg or {}).get("name") or ""
    if not str(name).strip():
        return None
    return {
        "templateName": str(name).strip(),
        "languageCode": (wa_cfg.get("languageCode") or Config.WHATSAPP_DEFAULT_LANGUAGE),
        "headerType": (wa_cfg.get("headerType") or "NONE"),
        "bodyParameterCount": int(wa_cfg.get("bodyParameterCount") or 0),
        "mediaId": wa_cfg.get("mediaId"),
        "mediaFilename": wa_cfg.get("mediaFilename"),
        "gridfsFileId": wa_cfg.get("gridfsFileId"),
        "mediaMimetype": wa_cfg.get("mediaMimetype"),
    }


async def load_company_default(db, enterprise_id) -> Optional[dict]:
    """enterprises.whatsappAccount.selectedTemplate for this enterprise, or None."""
    try:
        eid = str(enterprise_id or "")
        if not eid or not ObjectId.is_valid(eid):
            return None
        doc = await db["enterprises"].find_one(
            {"_id": ObjectId(eid)}, {"whatsappAccount.selectedTemplate": 1, "whatsappAccount.status": 1}
        )
        wa = (doc or {}).get("whatsappAccount") or {}
        tmpl = wa.get("selectedTemplate") or None
        if not tmpl or not tmpl.get("templateName"):
            return None
        if wa.get("status") and wa.get("status") != "connected":
            return None
        return tmpl
    except Exception as e:
        logger.error(f"⚠️ Could not load company default WhatsApp template for {enterprise_id}: {e}")
        return None


async def send_via_service(
    *,
    recipient_phone: str,
    tenant_id: Optional[str],
    body_parameters: list,
    template: Optional[dict] = None,
    agent_id: Optional[str] = None,
) -> dict:
    base = service_base_url()
    api_url = f"{base}{SEND_PATH}" if base else None
    if not api_url:
        logger.warning("WHATSAPP_SERVICE_URL is not set - WhatsApp send skipped (mock).")
        return {"called": False, "api_url": None, "status": None, "message_id": None,
                "response": "MOCK: WHATSAPP_SERVICE_URL not configured; no API call made.", "success": True}

    payload = {
        "customerPhone": re.sub(r"\D", "", str(recipient_phone or "")),
        "type": "template",
        "bodyParameters": [str(v) for v in (body_parameters or [])],
    }
    if tenant_id:
        payload["tenantId"] = str(tenant_id)
    if template:
        payload["template"] = template
        if agent_id:
            payload["agentId"] = str(agent_id)

    headers = {"Content-Type": "application/json"}
    # INTERNAL_API_KEY is what the live WhatsApp service checks (x-api-key); the
    # older WHATSAPP_API_TOKEN is only a fallback when it isn't configured.
    token = (getattr(Config, "INTERNAL_API_KEY", "") or Config.WHATSAPP_API_TOKEN or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["x-api-key"] = token

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                api_url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=30)
            ) as resp:
                text = await resp.text()
                try:
                    data = json.loads(text) if text else {}
                except ValueError:
                    data = {}
                ok = 200 <= resp.status < 300 and data.get("success") is not False
                if not ok:
                    err = (data.get("error") or {}) if isinstance(data, dict) else {}
                    logger.error(f"❌ WhatsApp service send failed ({resp.status}): {err.get('code')} {err.get('message')}")
                return {
                    "called": True,
                    "api_url": api_url,
                    "status": resp.status,
                    "message_id": data.get("messageId") if isinstance(data, dict) else None,
                    "response": (text or "")[:2000],
                    "success": bool(ok),
                }
    except Exception as e:
        logger.error(f"❌ WhatsApp service unreachable: {e}")
        return {"called": True, "api_url": api_url, "status": None, "message_id": None,
                "response": f"ERROR: {e}", "success": False}
