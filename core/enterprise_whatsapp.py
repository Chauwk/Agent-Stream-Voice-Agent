"""
WhatsApp from an enterprise's OWN connected account (Meta Embedded Signup).

STRICT ISOLATION: an agent sends WhatsApp only from the WhatsApp Business
Account its enterprise connected in the portal ("Connect WhatsApp (Facebook)"),
with that enterprise's own token, phone number and templates. There is no
fallback to Chauwk's shared account - only agents Super Admin explicitly marks
as Chauwk internal (whatsappUseChauwkAccount) use Chauwk's account (WhatsAppClient).

The token is saved by chauwk-api in enterprises.whatsappAccount.accessTokenEnc,
encrypted with WHATSAPP_TOKEN_ENC_KEY (same value on both servers):
    "enc:v1:" + base64( iv(12) | authTag(16) | ciphertext ), AES-256-GCM, key = sha256(secret)
"""
import base64
import hashlib
import logging

import aiohttp
from bson import ObjectId

from config import Config

logger = logging.getLogger(__name__)

_PREFIX = "enc:v1:"


def decrypt_token(value):
    """Plain token, or None if missing / wrong key / tampered."""
    secret = Config.WHATSAPP_TOKEN_ENC_KEY
    if not secret or not value or not str(value).startswith(_PREFIX):
        return None
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        raw = base64.b64decode(str(value)[len(_PREFIX):])
        iv, tag, ct = raw[:12], raw[12:28], raw[28:]
        key = hashlib.sha256(secret.encode("utf-8")).digest()
        return AESGCM(key).decrypt(iv, ct + tag, None).decode("utf-8")
    except Exception as e:
        logger.warning(f"⚠️ Could not decrypt enterprise WhatsApp token: {e}")
        return None


async def load_enterprise_account(db, enterprise_id):
    """(account, None) for a usable connected account, else (None, reason)."""
    eid = str(enterprise_id or "").strip()
    if not eid or not ObjectId.is_valid(eid):
        return None, "no enterprise on this agent"
    doc = await db["enterprises"].find_one({"_id": ObjectId(eid)}, {"whatsappAccount": 1})
    acc = (doc or {}).get("whatsappAccount") or {}
    if acc.get("status") != "connected" or not acc.get("phoneNumberId"):
        return None, "enterprise has not connected its WhatsApp account"
    token = decrypt_token(acc.get("accessTokenEnc"))
    if not token or acc.get("tokenStatus") == "invalid":
        return None, "enterprise WhatsApp connection must be reconnected"
    return {**acc, "accessToken": token, "enterpriseId": eid}, None


async def send_template(db, account, recipient_phone, template_name, language_code, components=None):
    """Same result shape as WhatsAppClient.send_template, for the whatsapp_logs."""
    to = "".join(ch for ch in str(recipient_phone or "") if ch.isdigit())
    api_url = f"https://graph.facebook.com/{Config.WHATSAPP_GRAPH_VERSION}/{account['phoneNumberId']}/messages"
    if not to:
        return {"success": False, "called": False, "status": None, "response": "Empty recipient phone number.",
                "api_url": None, "message_id": None}
    template = {"name": template_name, "language": {"code": language_code or "en_US"}}
    if components:
        template["components"] = components
    payload = {"messaging_product": "whatsapp", "to": to, "type": "template", "template": template}
    headers = {"Authorization": f"Bearer {account['accessToken']}", "Content-Type": "application/json"}
    try:
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(api_url, json=payload, headers=headers) as resp:
                body = await resp.text()
                data = {}
                try:
                    import json as _json
                    data = _json.loads(body or "{}")
                except Exception:
                    pass
                message_id = ((data.get("messages") or [{}])[0] or {}).get("id")
                err = data.get("error") or {}
                if err.get("code") == 190:
                    # Token expired / app removed: ask the enterprise to reconnect.
                    try:
                        await db["enterprises"].update_one(
                            {"_id": ObjectId(account["enterpriseId"])},
                            {"$set": {"whatsappAccount.tokenStatus": "invalid",
                                      "whatsappAccount.tokenError": err.get("message")}},
                        )
                    except Exception:
                        pass
                success = 200 <= resp.status < 300 and bool(message_id)
                return {"success": success, "called": True, "status": resp.status,
                        "response": (body or "")[:2000], "api_url": api_url, "message_id": message_id}
    except Exception as e:
        return {"success": False, "called": True, "status": None, "response": f"exception: {e}",
                "api_url": api_url, "message_id": None}
