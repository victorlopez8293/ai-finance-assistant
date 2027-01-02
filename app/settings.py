import os
from pathlib import Path

from dotenv import load_dotenv


load_dotenv(Path(__file__).parent / ".env")

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY", "").strip()
SUPABASE_SERVICE_ROLE_KEY = os.getenv(
    "SUPABASE_SERVICE_ROLE_KEY",
    "",
).strip()
SUPABASE_USER_ID = os.getenv("SUPABASE_USER_ID", "").strip()
PLAID_CLIENT_ID = os.getenv("PLAID_CLIENT_ID", "").strip()
PLAID_SECRET = os.getenv("PLAID_SECRET", "").strip()
PLAID_SANDBOX_CLIENT_ID = os.getenv(
    "PLAID_SANDBOX_CLIENT_ID",
    PLAID_CLIENT_ID,
).strip()
PLAID_SANDBOX_SECRET = os.getenv(
    "PLAID_SANDBOX_SECRET",
    PLAID_SECRET,
).strip()
PLAID_DEVELOPMENT_CLIENT_ID = os.getenv(
    "PLAID_DEVELOPMENT_CLIENT_ID",
    PLAID_CLIENT_ID,
).strip()
PLAID_DEVELOPMENT_SECRET = os.getenv(
    "PLAID_DEVELOPMENT_SECRET",
    "",
).strip()
PLAID_PRODUCTION_CLIENT_ID = os.getenv(
    "PLAID_PRODUCTION_CLIENT_ID",
    PLAID_CLIENT_ID,
).strip()
PLAID_PRODUCTION_SECRET = os.getenv(
    "PLAID_PRODUCTION_SECRET",
    "",
).strip()
PLAID_ENV = (
    os.getenv("PLAID_ENV", "sandbox").strip().lower()
    or "sandbox"
)
DASHBOARD_PLAID_ENV = (
    os.getenv("DASHBOARD_PLAID_ENV", "sandbox").strip().lower()
    or "sandbox"
)
PLAID_TOKEN_ENCRYPTION_KEY = os.getenv(
    "PLAID_TOKEN_ENCRYPTION_KEY",
    "",
).strip()
DASHBOARD_DATA_SOURCE = (
    os.getenv("DASHBOARD_DATA_SOURCE", "supabase").strip().lower()
    or "supabase"
)
PLAID_SYNC_TOMBSTONES_ENABLED = (
    os.getenv("PLAID_SYNC_TOMBSTONES_ENABLED", "").strip().lower() == "true"
)
PLAID_SYNC_REVISIONS_ENABLED = (
    os.getenv("PLAID_SYNC_REVISIONS_ENABLED", "").strip().lower() == "true"
)

PLAID_WEBHOOK_ENABLED = (
    os.getenv("PLAID_WEBHOOK_ENABLED", "").strip().lower() == "true"
)

PLAID_WEBHOOK_AUTO_SYNC_ENABLED = (
    os.getenv("PLAID_WEBHOOK_AUTO_SYNC_ENABLED", "").strip().lower() == "true"
)

PLAID_WEBHOOK_URL = os.getenv("PLAID_WEBHOOK_URL", "").strip()

# Webhook verification keys storage strategy:
# In Phase 1: test keys only (hardcoded in webhook endpoint)
# In Phase 2: retrieve from Plaid API with caching
# In production: refresh periodically with error fallback


