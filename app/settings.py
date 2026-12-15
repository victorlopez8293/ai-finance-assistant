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
PLAID_ENV = (
    os.getenv("PLAID_ENV", "sandbox").strip().lower()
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
