from app.settings import PLAID_CLIENT_ID, PLAID_ENV, PLAID_SECRET

def get_plaid_status():
    return {
        "environment": PLAID_ENV,
        "client_loaded": bool(PLAID_CLIENT_ID),
        "secret_loaded": bool(PLAID_SECRET)
    }
