"""
Set the outgoing email sender for every Exotel agent of one enterprise.

Usage (PowerShell):
    $env:SENDER_APP_PASSWORD = "xxxx xxxx xxxx xxxx"   # Google App Password of SENDER_EMAIL
    python scripts/set_agent_sender_sales.py            # dry run: tests SMTP login, lists agents
    python scripts/set_agent_sender_sales.py --apply    # tests login, backs up old docs, saves

The App Password is verified against smtp.gmail.com BEFORE anything is written.
Old credential docs are backed up to scripts/backup_email_creds_<enterprise>.json
(contains old plaintext passwords - delete after verifying, never commit).
"""
import json
import os
import smtplib
import sys
from datetime import datetime, timezone

from bson import ObjectId
from dotenv import dotenv_values
from pymongo import MongoClient

ENTERPRISE_ID = "6a8edccc18dfae74c2c2173b"   # vcpl.bdm enterprise
SENDER_EMAIL = "vcpl.bdm@gmail.com"
SENDER_NAME = "Chauwk Team"

here = os.path.dirname(os.path.abspath(__file__))
env = dotenv_values(os.path.join(here, "..", ".env"))

password = (os.environ.get("SENDER_APP_PASSWORD") or "").replace(" ", "")
if not password:
    sys.exit(f"Set SENDER_APP_PASSWORD to the Google App Password of {SENDER_EMAIL} first.")

# 1) Verify the credentials actually work.
print(f"Testing SMTP login for {SENDER_EMAIL} ...")
try:
    s = smtplib.SMTP("smtp.gmail.com", 587, timeout=15)
    s.ehlo(); s.starttls(); s.ehlo()
    s.login(SENDER_EMAIL, password)
    s.quit()
except Exception as e:
    sys.exit(f"SMTP login FAILED, nothing changed: {e}")
print("SMTP login OK.")

db = MongoClient(env["DB_URL"], serverSelectionTimeoutMS=10000).get_default_database()
coll = db["agent_email_credentials"]
ent_match = [ENTERPRISE_ID, ObjectId(ENTERPRISE_ID)]
agents = list(db["exotel_agents"].find(
    {"$or": [{"enterprise": {"$in": ent_match}}, {"enterpriseId": {"$in": ent_match}}]},
    {"agentId": 1, "name": 1},
))
if not agents:
    sys.exit("No agents found for this enterprise; nothing changed.")

old_docs = []
for a in agents:
    old = coll.find_one({"agentId": a["agentId"]})
    old_docs.append(old) if old else None
    print(f"  {a['agentId']}  {a.get('name')!r:45}  current sender: {old and old.get('email')}")

if "--apply" not in sys.argv:
    print("Dry run only. Re-run with --apply to save.")
    sys.exit(0)

# 2) Back up old docs.
path = os.path.join(here, f"backup_email_creds_{ENTERPRISE_ID}.json")
with open(path, "w", encoding="utf-8") as f:
    json.dump(old_docs, f, default=str, indent=2)
print("Backed up old docs to", path)

# 3) Save - same shape as routes/agent_routes.py save_email_credentials.
now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
for a in agents:
    aid = a["agentId"]
    coll.update_one(
        {"agentId": aid},
        {"$set": {
            "agentId": aid,
            "docId": f"email_creds_{aid}",
            "email": SENDER_EMAIL,
            "senderName": SENDER_NAME,
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
            "smtp_user": SENDER_EMAIL,
            "smtp_password": password,
            "updatedAt": now,
        }},
        upsert=True,
    )
    print(f"  saved {aid} -> {(coll.find_one({'agentId': aid}) or {}).get('email')}")
print("Done.")
