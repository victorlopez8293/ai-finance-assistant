from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pathlib import Path
from typing import Optional

from app.database import (
    create_tables,
    save_transaction,
    get_dashboard_data,
    get_recent_transactions,
    get_transactions_by_category,
    get_available_months,
)

from app.plaid_service import get_plaid_status
from app.supabase_client import (
    SupabaseConnectionError,
    SupabaseNotConfiguredError,
    check_supabase_connection,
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


@app.get("/", response_class=HTMLResponse)
def index():

    html_file = (
        Path(__file__).parent
        / "templates"
        / "index.html"
    )

    return html_file.read_text()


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
            detail="Supabase is not configured.",
        ) from error
    except SupabaseConnectionError as error:
        raise HTTPException(
            status_code=503,
            detail="Supabase connection check failed.",
        ) from error

    return {
        "connected": True,
        "storage": "sqlite",
    }


@app.get("/create-link-token")
def link_token():

    return create_link_token()


@app.post("/exchange-public-token")
async def exchange_token(request: Request):

    global ACCESS_TOKEN

    data = await request.json()

    result = exchange_public_token(
        data["public_token"]
    )

    ACCESS_TOKEN = result["access_token"]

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

        save_transaction(
            transaction["transaction_id"],
            transaction.get(
                "merchant_name"
            ),
            transaction.get(
                "amount"
            ),
            transaction.get(
                "date"
            ),
            transaction.get(
                "personal_finance_category",
                {}
            ).get(
                "primary",
                "Unknown"
            )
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

    return transactions


@app.get("/dashboard-data")
def dashboard_data(month: Optional[str] = None):

    results = get_dashboard_data(month)

    data = []

    for category, amount in results:

        data.append({
            "category": category,
            "amount": round(amount, 2)
        })

    return data


@app.get("/recent-transactions")
def recent_transactions():

    results = get_recent_transactions()

    data = []

    for merchant, amount, date in results:

        data.append({
            "merchant": merchant,
            "amount": amount,
            "date": date
        })

    return data


@app.get("/category-transactions/{category}")
def category_transactions(category, month: Optional[str] = None):

    results = get_transactions_by_category(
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
def months():

    return get_available_months()