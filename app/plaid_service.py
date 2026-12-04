import os
from pathlib import Path
from dotenv import load_dotenv

env_path = Path(__file__).parent / ".env"
load_dotenv(env_path)

PLAID_CLIENT_ID = os.getenv("PLAID_CLIENT_ID")
PLAID_SECRET = os.getenv("PLAID_SECRET")
PLAID_ENV = os.getenv("PLAID_ENV")

def get_plaid_status():
    return {
        "environment": PLAID_ENV,
        "client_loaded": PLAID_CLIENT_ID is not None,
        "secret_loaded": PLAID_SECRET is not None
    }
