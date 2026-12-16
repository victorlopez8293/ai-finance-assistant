from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pathlib import Path
from typing import Optional

from app.database import (
    create_tables,
    save_transaction,
    reset_transaction_category,
    update_transaction_category,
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
from app.plaid_item_store import (
    PlaidItemNotFoundError,
    PlaidItemSelectionRequiredError,
    PlaidItemStoreError,
    PlaidItemStoreNotConfiguredError,
    PlaidItemTokenUnavailableError,
    get_plaid_item,
    list_plaid_items,
    store_plaid_item,
)
from app.plaid_service import get_plaid_status
from app.settings import (
    DASHBOARD_DATA_SOURCE,
    DASHBOARD_PLAID_ENV,
    PLAID_ENV,
    SUPABASE_ANON_KEY,
    SUPABASE_URL,
)
from app.supabase_client import (
    SupabaseConnectionError,
    SupabaseNotConfiguredError,
    SupabaseWriteError,
    check_supabase_connection,
    upsert_supabase_account,
    upsert_supabase_transaction,
    reset_supabase_transaction_category,
    update_supabase_transaction_category,
)

from app.plaid_client import (
    PlaidEnvironmentNotConfiguredError,
    create_link_token,
    exchange_public_token,
    get_accounts,
    get_transactions
)

app = FastAPI()

create_tables()

TRANSACTION_CATEGORIES = (
    "BANK_FEES",
    "ENTERTAINMENT",
    "FOOD_AND_DRINK",
    "GENERAL_MERCHANDISE",
    "GENERAL_SERVICES",
    "GOVERNMENT_AND_NON_PROFIT",
    "HOME_IMPROVEMENT",
    "INCOME",
    "LOAN_PAYMENTS",
    "MEDICAL",
    "PERSONAL_CARE",
    "RENT_AND_UTILITIES",
    "TRANSPORTATION",
    "TRAVEL",
    "TRANSFER_IN",
    "TRANSFER_OUT",
    "Unknown",
)


def _call_plaid(operation, *args):
    try:
        return operation(*args)
    except PlaidEnvironmentNotConfiguredError as error:
        raise HTTPException(
            status_code=503,
            detail="Plaid is not configured for the requested environment.",
        ) from error


def _ensure_supabase_item_accounts(user_id, item_id, access_token, environment):
    accounts_data = _call_plaid(get_accounts, access_token, environment)

    account_ids = {}
    for account in accounts_data["accounts"]:
        account_ids[account["account_id"]] = upsert_supabase_account(
            user_id,
            item_id,
            account,
        )

    return user_id, item_id, account_ids


def _get_user_plaid_item(user_id, item_id=None):
    try:
        return get_plaid_item(user_id, item_id)
    except PlaidItemSelectionRequiredError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error
    except PlaidItemNotFoundError as error:
        raise HTTPException(
            status_code=404,
            detail=str(error),
        ) from error
    except PlaidItemTokenUnavailableError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error
    except (PlaidItemStoreNotConfiguredError, SupabaseNotConfiguredError) as error:
        raise HTTPException(
            status_code=503,
            detail="Plaid item storage is not configured.",
        ) from error
    except PlaidItemStoreError as error:
        raise HTTPException(
            status_code=503,
            detail="The Plaid item could not be loaded.",
        ) from error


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
    return {"authenticated": True}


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
def link_token(user: AuthenticatedUser = Depends(get_current_user)):
    return _call_plaid(create_link_token, user.user_id, PLAID_ENV)


@app.post("/exchange-public-token")
async def exchange_token(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    data = await request.json()
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=422,
            detail="A JSON object containing a Plaid public token is required.",
        )
    public_token = data.get("public_token")
    if not isinstance(public_token, str) or not public_token:
        raise HTTPException(
            status_code=422,
            detail="A Plaid public token is required.",
        )

    result = _call_plaid(exchange_public_token, public_token, PLAID_ENV)
    access_token = result.get("access_token")
    plaid_item_id = result.get("item_id")
    if not access_token or not plaid_item_id:
        raise HTTPException(
            status_code=502,
            detail="Plaid did not return valid Item credentials.",
        )

    try:
        item_id = store_plaid_item(
            user.user_id,
            plaid_item_id,
            access_token,
            PLAID_ENV,
        )
    except (PlaidItemStoreNotConfiguredError, SupabaseNotConfiguredError) as error:
        raise HTTPException(
            status_code=503,
            detail="Plaid item storage is not configured.",
        ) from error
    except PlaidItemStoreError as error:
        raise HTTPException(
            status_code=503,
            detail="Plaid item credentials could not be stored.",
        ) from error

    try:
        _ensure_supabase_item_accounts(
            user.user_id,
            item_id,
            access_token,
            PLAID_ENV,
        )
    except (SupabaseNotConfiguredError, SupabaseWriteError) as error:
        raise HTTPException(
            status_code=503,
            detail="The Plaid item was stored, but its accounts could not be synchronized.",
        ) from error

    return {
        "item_id": item_id,
        "status": "active",
    }


@app.get("/plaid-items")
def plaid_items(user: AuthenticatedUser = Depends(get_current_user)):
    try:
        items = list_plaid_items(user.user_id)
    except (PlaidItemStoreNotConfiguredError, SupabaseNotConfiguredError) as error:
        raise HTTPException(
            status_code=503,
            detail="Plaid item storage is not configured.",
        ) from error
    except PlaidItemStoreError as error:
        raise HTTPException(
            status_code=503,
            detail="Plaid items could not be loaded.",
        ) from error

    return [
        {
            "item_id": item["id"],
            "institution_id": item.get("institution_id"),
            "institution_name": item.get("institution_name"),
            "status": item["status"],
            "environment": item["environment"],
            "last_successful_sync_at": item.get("last_successful_sync_at"),
            "created_at": item["created_at"],
        }
        for item in items
    ]


@app.get("/accounts")
def accounts(
    item_id: Optional[str] = None,
    user: AuthenticatedUser = Depends(get_current_user),
):
    item = _get_user_plaid_item(user.user_id, item_id)
    return _call_plaid(
        get_accounts,
        item["access_token"],
        item["environment"],
    )


@app.get("/transactions")
def transactions(
    item_id: Optional[str] = None,
    user: AuthenticatedUser = Depends(get_current_user),
):
    item = _get_user_plaid_item(user.user_id, item_id)
    return _call_plaid(
        get_transactions,
        item["access_token"],
        item["environment"],
    )


@app.get("/simple-transactions")
def simple_transactions(
    item_id: Optional[str] = None,
    user: AuthenticatedUser = Depends(get_current_user),
):
    item = _get_user_plaid_item(user.user_id, item_id)

    data = _call_plaid(
        get_transactions,
        item["access_token"],
        item["environment"],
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
            environment=item["environment"],
            item_id=item["id"],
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
    try:
        supabase_context = _ensure_supabase_item_accounts(
            user.user_id,
            item["id"],
            item["access_token"],
            item["environment"],
        )
    except (SupabaseNotConfiguredError, SupabaseWriteError) as error:
        supabase_error = error

    if supabase_context:
        user_id, stored_item_id, account_ids = supabase_context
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
                    stored_item_id,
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
    return _read_dashboard_data(get_dashboard_data, user, month)


@app.get("/recent-transactions")
def recent_transactions(
    user: AuthenticatedUser = Depends(get_dashboard_user),
):

    results = _read_dashboard_data(get_recent_transactions, user)

    data = []

    for (
        transaction_id,
        item_id,
        merchant,
        amount,
        date,
        plaid_category,
        custom_category,
    ) in results:

        data.append({
            "id": transaction_id,
            "item_id": item_id,
            "merchant": merchant,
            "amount": amount,
            "date": date,
            "plaid_category": plaid_category,
            "custom_category": custom_category,
            "category": custom_category or plaid_category,
        })

    return data


@app.get("/transaction-categories")
def transaction_categories(
    user: AuthenticatedUser = Depends(get_dashboard_user),
):
    return list(TRANSACTION_CATEGORIES)


@app.patch("/transactions/{transaction_id}/category")
async def set_transaction_category(
    transaction_id: str,
    request: Request,
    item_id: str,
    user: AuthenticatedUser = Depends(get_dashboard_user),
):
    try:
        data = await request.json()
    except ValueError as error:
        raise HTTPException(
            status_code=422,
            detail="A category selection is required.",
        ) from error

    if not isinstance(data, dict):
        raise HTTPException(
            status_code=422,
            detail="A category selection is required.",
        )
    category = data.get("category")
    if category not in TRANSACTION_CATEGORIES:
        raise HTTPException(
            status_code=422,
            detail="Select a category from the predefined list.",
        )

    if DASHBOARD_DATA_SOURCE == "sqlite":
        if DASHBOARD_PLAID_ENV not in {"sandbox", "development", "production"}:
            raise HTTPException(
                status_code=503,
                detail="The dashboard environment is not supported.",
            )
        updated = update_transaction_category(
            transaction_id,
            item_id,
            category,
            environment=DASHBOARD_PLAID_ENV,
        )
    elif DASHBOARD_DATA_SOURCE == "supabase":
        try:
            updated = update_supabase_transaction_category(
                user.user_id,
                user.access_token,
                transaction_id,
                item_id,
                category,
            )
        except (SupabaseNotConfiguredError, SupabaseWriteError) as error:
            raise HTTPException(
                status_code=503,
                detail="The transaction category could not be updated.",
            ) from error
    else:
        raise HTTPException(
            status_code=503,
            detail="DASHBOARD_DATA_SOURCE must be 'supabase' or 'sqlite'.",
        )

    if not updated:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    return {
        "transaction_id": transaction_id,
        "category": category,
        "custom_category": category,
    }


@app.delete("/transactions/{transaction_id}/category")
def reset_transaction_category_override(
    transaction_id: str,
    item_id: str,
    user: AuthenticatedUser = Depends(get_dashboard_user),
):
    if DASHBOARD_DATA_SOURCE == "sqlite":
        if DASHBOARD_PLAID_ENV not in {"sandbox", "development", "production"}:
            raise HTTPException(
                status_code=503,
                detail="The dashboard environment is not supported.",
            )
        updated = reset_transaction_category(
            transaction_id,
            item_id,
            environment=DASHBOARD_PLAID_ENV,
        )
    elif DASHBOARD_DATA_SOURCE == "supabase":
        try:
            updated = reset_supabase_transaction_category(
                user.user_id,
                user.access_token,
                transaction_id,
                item_id,
            )
        except (SupabaseNotConfiguredError, SupabaseWriteError) as error:
            raise HTTPException(
                status_code=503,
                detail="The transaction category could not be reset.",
            ) from error
    else:
        raise HTTPException(
            status_code=503,
            detail="DASHBOARD_DATA_SOURCE must be 'supabase' or 'sqlite'.",
        )

    if not updated:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    return {
        "transaction_id": transaction_id,
        "category": None,
        "custom_category": None,
    }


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