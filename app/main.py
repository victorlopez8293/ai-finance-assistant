from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pathlib import Path
from typing import Optional

from app.database import (
    create_tables,
    save_transaction,
)

from app.dashboard_repository import (
    DashboardReadError,
    get_available_months,
    get_dashboard_data,
    get_recent_transactions,
    get_transactions_by_category,
)
from app.auth import (
    AuthenticatedUser,
    get_current_user,
    get_dashboard_user,
)
from app.plaid_service import get_plaid_status
from app.settings import SUPABASE_ANON_KEY, SUPABASE_URL
from app.supabase_client import (
    SupabaseConnectionError,
    SupabaseNotConfiguredError,
    SupabaseWriteError,
    check_supabase_connection,
    get_supabase_user_id,
    upsert_plaid_item,
    upsert_supabase_account,
    upsert_supabase_transaction,
)

from app.plaid_client import (
    create_link_token,
    exchange_public_token,
    get_accounts,
    get_transactions
)

app = FastAPI()

create_tables()

ACCESS_TOKEN = None
PLAID_ITEM_ID = None


def _ensure_supabase_item_accounts(access_token, plaid_item_id):
    user_id = get_supabase_user_id()
    item_id = upsert_plaid_item(user_id, plaid_item_id)
    accounts_data = get_accounts(access_token)

    account_ids = {}
    for account in accounts_data["accounts"]:
        account_ids[account["account_id"]] = upsert_supabase_account(
            user_id,
            item_id,
            account,
        )

    return user_id, item_id, account_ids


def _read_dashboard_data(operation, *args):
    try:
        return operation(*args)
    except DashboardReadError as error:
        raise HTTPException(
            status_code=503,
            detail="Dashboard data is currently unavailable.",
        ) from error


@app.get("/", response_class=HTMLResponse)
def index():

    html_file = (
        Path(__file__).parent
        / "templates"
        / "index.html"
    )

    return html_file.read_text()


@app.get("/auth-config")
def auth_config():
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        raise HTTPException(
            status_code=503,
            detail="Supabase Auth is not configured.",
        )

    return {
        "supabase_url": SUPABASE_URL,
        "anon_key": SUPABASE_ANON_KEY,
    }


@app.get("/auth/status")
def auth_status(user: AuthenticatedUser = Depends(get_current_user)):
    try:
        current_owner_id = get_supabase_user_id()
    except SupabaseNotConfiguredError as error:
        raise HTTPException(
            status_code=503,
            detail="The existing dashboard owner is not configured.",
        ) from error

    return {
        "authenticated": True,
        "matches_data_owner": user.user_id == current_owner_id,
    }


@app.get("/plaid-status")
def plaid_status():

    return get_plaid_status()


@app.get("/supabase-status")
def supabase_status():

    try:
        check_supabase_connection()
    except SupabaseNotConfiguredError as error:
        raise HTTPException(
            status_code=503,
            detail="Supabase dual-write is not configured.",
        ) from error
    except SupabaseConnectionError as error:
        raise HTTPException(
            status_code=503,
            detail="Supabase connection check failed.",
        ) from error

    return {
        "connected": True,
        "storage": "sqlite+supabase",
    }


@app.get("/create-link-token")
def link_token():

    return create_link_token()


@app.post("/exchange-public-token")
async def exchange_token(request: Request):

    global ACCESS_TOKEN, PLAID_ITEM_ID

    data = await request.json()

    result = exchange_public_token(
        data["public_token"]
    )

    ACCESS_TOKEN = result["access_token"]
    PLAID_ITEM_ID = result["item_id"]

    try:
        _ensure_supabase_item_accounts(
            ACCESS_TOKEN,
            PLAID_ITEM_ID,
        )
    except SupabaseNotConfiguredError as error:
        raise HTTPException(
            status_code=503,
            detail="Plaid Sandbox item was received but Supabase is not configured.",
        ) from error
    except SupabaseWriteError as error:
        raise HTTPException(
            status_code=503,
            detail="Plaid Sandbox item was received but could not be linked to Supabase.",
        ) from error

    return result


@app.get("/accounts")
def accounts():

    if not ACCESS_TOKEN:

        return {
            "error": "No access token available"
        }

    return get_accounts(ACCESS_TOKEN)


@app.get("/transactions")
def transactions():

    if not ACCESS_TOKEN:

        return {
            "error": "No access token available"
        }

    return get_transactions(ACCESS_TOKEN)


@app.get("/simple-transactions")
def simple_transactions():

    if not ACCESS_TOKEN:

        return {
            "error": "No access token available"
        }

    data = get_transactions(
        ACCESS_TOKEN
    )

    transactions = []

    for transaction in data["added"]:

        category = transaction.get(
            "personal_finance_category",
            {},
        ).get(
            "primary",
            "Unknown",
        )
        save_transaction(
            transaction["transaction_id"],
            transaction.get("merchant_name"),
            transaction.get("amount"),
            transaction.get("date"),
            category,
        )

        transactions.append({
            "merchant":
                transaction.get(
                    "merchant_name"
                ),
            "amount":
                transaction.get(
                    "amount"
                ),
            "date":
                transaction.get(
                    "date"
                )
        })

    supabase_error = None
    supabase_context = None
    if PLAID_ITEM_ID:
        try:
            supabase_context = _ensure_supabase_item_accounts(
                ACCESS_TOKEN,
                PLAID_ITEM_ID,
            )
        except (SupabaseNotConfiguredError, SupabaseWriteError) as error:
            supabase_error = error
    else:
        supabase_error = SupabaseWriteError(
            "No Plaid Sandbox item is available for Supabase ownership."
        )

    if supabase_context:
        user_id, item_id, account_ids = supabase_context
        for transaction in data["added"]:
            account_id = account_ids.get(
                transaction.get("account_id")
            )
            if not account_id:
                supabase_error = SupabaseWriteError(
                    "Plaid transaction references an account not linked to Supabase."
                )
                break

            try:
                upsert_supabase_transaction(
                    user_id,
                    item_id,
                    account_id,
                    transaction,
                )
            except (SupabaseNotConfiguredError, SupabaseWriteError) as error:
                supabase_error = error
                break

    if supabase_error:
        raise HTTPException(
            status_code=503,
            detail="Transactions were saved to SQLite but could not be fully written to Supabase.",
        ) from supabase_error

    return transactions


@app.get("/dashboard-data")
def dashboard_data(
    month: Optional[str] = None,
    user: AuthenticatedUser = Depends(get_dashboard_user),
):

    results = _read_dashboard_data(get_dashboard_data, user, month)

    data = []

    for category, amount in results:

        data.append({
            "category": category,
            "amount": round(amount, 2)
        })

    return data


@app.get("/recent-transactions")
def recent_transactions(
    user: AuthenticatedUser = Depends(get_dashboard_user),
):

    results = _read_dashboard_data(get_recent_transactions, user)

    data = []

    for merchant, amount, date in results:

        data.append({
            "merchant": merchant,
            "amount": amount,
            "date": date
        })

    return data


@app.get("/category-transactions/{category}")
def category_transactions(
    category,
    month: Optional[str] = None,
    user: AuthenticatedUser = Depends(get_dashboard_user),
):

    results = _read_dashboard_data(
        get_transactions_by_category,
        user,
        category,
        month
    )

    data = []

    for merchant, amount, date in results:

        data.append({
            "merchant": merchant,
            "amount": amount,
            "date": date
        })

    return data


@app.get("/months")
def months(user: AuthenticatedUser = Depends(get_dashboard_user)):

    return _read_dashboard_data(get_available_months, user)