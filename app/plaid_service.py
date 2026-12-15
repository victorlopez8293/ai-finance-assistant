from app.plaid_client import PlaidEnvironmentNotConfiguredError
from app.settings import (
    PLAID_DEVELOPMENT_CLIENT_ID,
    PLAID_DEVELOPMENT_SECRET,
    PLAID_ENV,
    PLAID_PRODUCTION_CLIENT_ID,
    PLAID_PRODUCTION_SECRET,
    PLAID_SANDBOX_CLIENT_ID,
    PLAID_SANDBOX_SECRET,
)


def _active_credentials():
    credentials = {
        "sandbox": (PLAID_SANDBOX_CLIENT_ID, PLAID_SANDBOX_SECRET),
        "development": (
            PLAID_DEVELOPMENT_CLIENT_ID,
            PLAID_DEVELOPMENT_SECRET,
        ),
        "production": (PLAID_PRODUCTION_CLIENT_ID, PLAID_PRODUCTION_SECRET),
    }
    if PLAID_ENV not in credentials:
        raise PlaidEnvironmentNotConfiguredError(
            "The configured Plaid environment is not supported."
        )
    return credentials[PLAID_ENV]


def get_plaid_status():
    client_id, secret = _active_credentials()
    return {
        "environment": PLAID_ENV,
        "client_loaded": bool(client_id),
        "secret_loaded": bool(secret),
    }
