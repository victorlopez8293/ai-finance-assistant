import logging
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from httpx import HTTPError as HttpxError
from postgrest.exceptions import APIError

from app.database import (
    get_available_months as get_sqlite_available_months,
    get_dashboard_transactions as get_sqlite_dashboard_transactions,
    get_recent_transactions as get_sqlite_recent_transactions,
    get_transactions_by_category as get_sqlite_transactions_by_category,
)
from app.auth import AuthenticatedUser
from app.settings import DASHBOARD_DATA_SOURCE, DASHBOARD_PLAID_ENV
from app.supabase_client import (
    SupabaseNotConfiguredError,
    SupabaseReadError,
    get_supabase_user_client,
    get_supabase_recent_transactions,
)


logger = logging.getLogger(__name__)
PAGE_SIZE = 1000
_CENT = Decimal("0.01")
_TRANSFER_CATEGORIES = {"TRANSFER_IN", "TRANSFER_OUT"}


class DashboardReadError(Exception):
    pass


def _rounded_amount(amount):
    return float(amount.quantize(_CENT, rounding=ROUND_HALF_UP))


def _summarize_finances(rows):
    income = Decimal("0")
    expenses = Decimal("0")
    refunds = Decimal("0")
    categories = {}

    for row in rows:
        if isinstance(row, dict):
            amount = row.get("amount")
            plaid_category = row.get("category")
            custom_category = row.get("custom_category")
        else:
            amount, plaid_category, custom_category = row

        if amount is None:
            continue

        amount = Decimal(str(amount))
        category = custom_category or plaid_category or "Unknown"
        if category in _TRANSFER_CATEGORIES or amount == 0:
            continue

        category_totals = categories.setdefault(
            category,
            {
                "income": Decimal("0"),
                "expenses": Decimal("0"),
                "refunds": Decimal("0"),
            },
        )
        if amount < 0:
            inflow = -amount
            if category == "INCOME":
                income += inflow
                category_totals["income"] += inflow
            else:
                refunds += inflow
                category_totals["refunds"] += inflow
        else:
            expenses += amount
            category_totals["expenses"] += amount

    category_results = []
    for category, amounts in sorted(categories.items()):
        category_income = amounts["income"]
        category_expenses = amounts["expenses"]
        category_refunds = amounts["refunds"]
        category_results.append(
            {
                "category": category,
                "income": _rounded_amount(category_income),
                "expenses": _rounded_amount(category_expenses),
                "refunds": _rounded_amount(category_refunds),
                "net": _rounded_amount(category_expenses - category_refunds),
                "net_cash_flow": _rounded_amount(
                    category_income + category_refunds - category_expenses
                ),
            }
        )

    net_cash_flow = income + refunds - expenses
    return {
        "income": _rounded_amount(income),
        "expenses": _rounded_amount(expenses),
        "refunds": _rounded_amount(refunds),
        "net_cash_flow": _rounded_amount(net_cash_flow),
        "categories": category_results,
    }


def _month_bounds(month):
    try:
        parsed_month = datetime.strptime(month, "%Y-%m")
    except ValueError:
        return None

    if parsed_month.strftime("%Y-%m") != month:
        return None

    year = parsed_month.year
    month_number = parsed_month.month
    if month_number == 12:
        if year == 9999:
            return None
        next_month = datetime(year + 1, 1, 1)
    else:
        next_month = datetime(year, month_number + 1, 1)

    return parsed_month.strftime("%Y-%m-01"), next_month.strftime("%Y-%m-%d")


def _dashboard_environment():
    if DASHBOARD_PLAID_ENV not in {"sandbox", "development", "production"}:
        raise DashboardReadError(
            "DASHBOARD_PLAID_ENV must be sandbox, development, or production."
        )
    return DASHBOARD_PLAID_ENV


def _fetch_supabase_transactions(
    user_id,
    access_token,
    fields,
    month=None,
    order_by_date=False,
    environment=None,
):
    environment = (
        _dashboard_environment()
        if environment is None
        else environment
    )
    if environment not in {"sandbox", "development", "production"}:
        raise DashboardReadError(
            "The requested dashboard environment is not supported."
        )

    client = get_supabase_user_client(access_token)
    query = (
        client.table("transactions")
        .select(
            f"{fields},"
            "plaid_items!transactions_item_owner_fk!inner(environment)"
        )
        .eq("user_id", user_id)
        .eq("plaid_items.environment", environment)
        .eq("excluded_from_dashboard", False)
    )

    if month is not None:
        bounds = _month_bounds(month)
        if bounds is None:
            return []
        query = query.gte("transaction_date", bounds[0]).lt(
            "transaction_date",
            bounds[1],
        )

    if order_by_date:
        query = query.order("transaction_date", desc=True).order("id")
    else:
        query = query.order("id")

    rows = []
    offset = 0
    while True:
        try:
            response = query.range(
                offset,
                offset + PAGE_SIZE - 1,
            ).execute()
        except (APIError, HttpxError, TimeoutError) as error:
            raise SupabaseReadError(
                "Supabase dashboard transactions read failed."
            ) from error

        page = response.data or []
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows
        offset += PAGE_SIZE


def get_supabase_dashboard_data(user_id, access_token, month=None):
    rows = _fetch_supabase_transactions(
        user_id,
        access_token,
        "category,custom_category,amount",
        month=month,
    )
    return _summarize_finances(rows)


def get_supabase_transactions_by_category(
    user_id,
    access_token,
    category,
    month=None,
):
    rows = _fetch_supabase_transactions(
        user_id,
        access_token,
        "merchant,amount,transaction_date,category,custom_category",
        month=month,
        order_by_date=True,
    )
    return [
        (
            row.get("merchant"),
            float(row["amount"]) if row.get("amount") is not None else None,
            row.get("transaction_date"),
        )
        for row in rows
        if (row.get("custom_category") or row.get("category")) == category
    ]


def get_supabase_available_months(user_id, access_token):
    rows = _fetch_supabase_transactions(
        user_id,
        access_token,
        "transaction_date",
    )
    months = set()
    for row in rows:
        transaction_date = row.get("transaction_date")
        if transaction_date:
            months.add(transaction_date[:7])
    return sorted(months, reverse=True)


def _read_from_supabase(operation, *args):
    try:
        return operation(*args)
    except (SupabaseNotConfiguredError, SupabaseReadError) as error:
        logger.error(
            "Supabase dashboard read failed (%s).",
            type(error).__name__,
        )
        raise DashboardReadError(
            "Dashboard data is unavailable from Supabase."
        ) from error


def _read(sqlite_operation, supabase_operation, user, *args):
    environment = _dashboard_environment()
    if DASHBOARD_DATA_SOURCE == "sqlite":
        return sqlite_operation(*args, environment=environment)
    if DASHBOARD_DATA_SOURCE != "supabase":
        raise DashboardReadError(
            "DASHBOARD_DATA_SOURCE must be 'supabase' or 'sqlite'."
        )
    return _read_from_supabase(
        supabase_operation,
        user.user_id,
        user.access_token,
        *args,
    )


def _get_sqlite_dashboard_data(month=None, environment=None):
    return _summarize_finances(
        get_sqlite_dashboard_transactions(
            month=month,
            environment=environment or _dashboard_environment(),
        )
    )


def get_dashboard_data(user: AuthenticatedUser, month=None):
    return _read(
        _get_sqlite_dashboard_data,
        get_supabase_dashboard_data,
        user,
        month,
    )


def get_recent_transactions(user: AuthenticatedUser):
    return _read(
        get_sqlite_recent_transactions,
        get_supabase_recent_transactions,
        user,
    )


def get_transactions_by_category(
    user: AuthenticatedUser,
    category,
    month=None,
):
    return _read(
        get_sqlite_transactions_by_category,
        get_supabase_transactions_by_category,
        user,
        category,
        month,
    )


def get_available_months(user: AuthenticatedUser):
    return _read(
        get_sqlite_available_months,
        get_supabase_available_months,
        user,
    )
