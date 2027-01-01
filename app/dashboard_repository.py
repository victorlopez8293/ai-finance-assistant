import logging
import re
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from httpx import HTTPError as HttpxError
from postgrest.exceptions import APIError

from app.database import (
    ReplicaStaleError,
    get_available_months as get_sqlite_available_months,
    get_dashboard_transactions as get_sqlite_dashboard_transactions,
    get_monthly_transaction_context as get_sqlite_monthly_transaction_context,
    get_monthly_transactions as get_sqlite_monthly_transactions,
    get_recent_transactions as get_sqlite_recent_transactions,
    get_transactions_by_category as get_sqlite_transactions_by_category,
)
from app.auth import AuthenticatedUser
from app.plaid_category_mappings import get_automatic_ollidash_category
from app.settings import (
    DASHBOARD_DATA_SOURCE,
    DASHBOARD_PLAID_ENV,
    PLAID_SYNC_REVISIONS_ENABLED,
    PLAID_SYNC_TOMBSTONES_ENABLED,
)
from app.supabase_client import (
    SupabaseNotConfiguredError,
    SupabaseReadError,
    get_supabase_user_client,
    get_supabase_recent_transactions,
)
from app.transaction_classifier import (
    ClassificationEvidence,
    classify_transaction,
)


logger = logging.getLogger(__name__)
PAGE_SIZE = 1000
_CENT = Decimal("0.01")
_TRANSFER_CATEGORIES = {"TRANSFER_IN", "TRANSFER_OUT"}
_REFUND_DESCRIPTION_HINT = re.compile(r"\b(refund|reversal|reversed)\b", re.IGNORECASE)

# Mapping from Plaid primary categories to OlliDash parent groups for dashboard grouping
# When a user does not have a custom category override, their transactions are grouped
# under the OlliDash parent group instead of the Plaid primary category.
_PLAID_TO_OLLIDASH_GROUP_MAP = {
    "BANK_FEES": "Financial",
    "ENTERTAINMENT": "Lifestyle & Entertainment",
    "FOOD_AND_DRINK": "Food & Drink",
    "GENERAL_MERCHANDISE": "Lifestyle & Entertainment",
    "GENERAL_SERVICES": "Financial",
    "GOVERNMENT_AND_NON_PROFIT": "Gifts & Celebrations",
    "HOME_IMPROVEMENT": "Housing & Home",
    "INCOME": "Income",
    "LOAN_DISBURSEMENTS": "Financial",
    "LOAN_PAYMENTS": "Financial",
    "MEDICAL": "Health & Wellness",
    "OTHER": "Lifestyle & Entertainment",
    "PERSONAL_CARE": "Health & Wellness",
    "RENT_AND_UTILITIES": "Housing & Home",
    "TRANSFER_IN": "TRANSFER_IN",  # Transfers excluded from spending summaries
    "TRANSFER_OUT": "TRANSFER_OUT",  # Transfers excluded from spending summaries
    "TRANSPORTATION": "Transportation",
    "TRAVEL": "Travel",
    "Unknown": "Other",
}


class DashboardReadError(Exception):
    pass


def _get_automatic_category(custom_category, plaid_detailed_category, plaid_primary_category):
    """
    Compute automatic OlliDash category for display.
    
    Display priority:
    1. Manual custom_category (if set, return None to indicate no automatic mapping)
    2. Automatic mapping from plaid_detailed_category or plaid_primary_category
    3. None (let caller fall back to plaid_primary_category)
    
    Args:
        custom_category: User's manual override or None
        plaid_detailed_category: Plaid's detailed category code or None
        plaid_primary_category: Plaid's primary category code or None
    
    Returns:
        str in format "Group > Subcategory" if automatic mapping available, else None
    """
    # If user manually selected a category, don't return automatic (let caller use custom)
    if custom_category:
        return None
    
    # Compute automatic category from Plaid data
    automatic = get_automatic_ollidash_category(plaid_detailed_category, plaid_primary_category)
    return automatic


def build_transaction_classification_preview(transaction):
    description = transaction.get("merchant")
    evidence = None
    if isinstance(description, str) and _REFUND_DESCRIPTION_HINT.search(description):
        evidence = ClassificationEvidence(
            kind="refund",
            source="plaid_metadata",
            confidence="low",
        )

    classification = classify_transaction(
        amount=transaction.get("amount"),
        plaid_category=transaction.get("plaid_category"),
        custom_category=transaction.get("custom_category"),
        account_type=transaction.get("account_type"),
        account_subtype=transaction.get("account_subtype"),
        pending=bool(transaction.get("pending", False)),
        evidence=evidence,
    )
    return asdict(classification)


def _rounded_amount(amount):
    return float(amount.quantize(_CENT, rounding=ROUND_HALF_UP))


def _get_grouping_category(row):
    """
    Normalize a transaction's category to its OlliDash parent group for dashboard grouping.

    For custom categories (e.g., "Transportation > Public Transit"), extracts the
    parent group name ("Transportation").

    For Plaid categories with no custom override, maps the Plaid primary category
    to the appropriate OlliDash parent group.

    This ensures transactions with and without overrides group under the same
    dashboard heading while preserving the detailed category for transaction-level views.

    Returns:
        str: The parent group name for dashboard grouping (e.g., "Transportation", "Income")
    """
    custom_category = row.get("custom_category")
    plaid_primary_category = row.get("category")

    # If user has a custom category override, extract its parent group
    if custom_category and ">" in custom_category:
        # Format: "Parent Group > Subcategory"
        parent_group = custom_category.split(">")[0].strip()
        return parent_group

    # If custom category is set but has no >, check if it's a Plaid category
    if custom_category:
        # If it's a Plaid category, map it
        if custom_category in _PLAID_TO_OLLIDASH_GROUP_MAP:
            return _PLAID_TO_OLLIDASH_GROUP_MAP[custom_category]
        # Otherwise, return it as-is (custom category that doesn't match mapping)
        return custom_category

    # No custom category: map Plaid primary category to OlliDash group
    if plaid_primary_category and plaid_primary_category in _PLAID_TO_OLLIDASH_GROUP_MAP:
        return _PLAID_TO_OLLIDASH_GROUP_MAP[plaid_primary_category]

    # Fallback: use Plaid primary as-is if unmapped
    return plaid_primary_category or "Unknown"


def _transaction_matches_grouping_category(row, grouping_category):
    """
    Check if a transaction belongs to a grouping category.
    
    This is used for category drill-down to match transactions by their grouping
    category (the displayed parent group) rather than exact category match.
    
    For example, grouping_category="Transportation" matches:
    - Plaid category "TRANSPORTATION"
    - Custom category "Transportation > Public Transit"
    - Custom category "Transportation > Gasoline / Fuel"
    
    Also accepts Plaid primary categories:
    - grouping_category="TRANSPORTATION" matches the same transactions
    
    Args:
        row: Transaction row (dict or tuple) with category, custom_category, etc.
        grouping_category: The grouping category to match, either:
            - OlliDash parent group (e.g., "Transportation")
            - Plaid primary category (e.g., "TRANSPORTATION")
    
    Returns:
        bool: True if the transaction belongs to this grouping category
    """
    # Convert row to dict if it's a tuple
    if isinstance(row, tuple):
        # Tuple format varies, so we need to know the schema
        # For now, assume it won't be called with tuples
        return False
    
    # Use the grouping function to normalize this transaction
    transaction_grouping = _get_grouping_category(row)
    
    # Normalize the requested grouping_category to handle both
    # OlliDash parent groups (e.g., "Transportation") and
    # Plaid primary categories (e.g., "TRANSPORTATION")
    normalized_grouping_category = grouping_category
    if grouping_category in _PLAID_TO_OLLIDASH_GROUP_MAP:
        normalized_grouping_category = _PLAID_TO_OLLIDASH_GROUP_MAP[grouping_category]
    
    return transaction_grouping == normalized_grouping_category


def _get_effective_type(row):
    """
    Determine the effective transaction type for spending calculations.
    If custom_type is set, use that; otherwise use computed flow_type.
    """
    custom_type = row.get("custom_type")
    if custom_type:
        return custom_type.lower()

    # Compute flow_type based on category and amount
    # This mirrors the logic from transaction_classifier
    category = row.get("custom_category") or row.get("category")
    amount = row.get("amount")

    if not category or amount is None:
        return "expense"  # Default

    # Transfers are determined by category
    if category in _TRANSFER_CATEGORIES:
        return "transfer"

    # Income category is special - check for INCOME prefix, exact match, or OlliDash Income group
    if (category == "INCOME" 
        or (isinstance(category, str) and category.startswith("INCOME_"))
        or category == "Income"
        or (isinstance(category, str) and category.startswith("Income >"))):
        return "income"

    # Payments
    if category in {"LOAN_PAYMENTS", "LOAN_FEES"}:
        return "payment"

    # Default to expense for positive amounts, income-like for negative
    amount_decimal = Decimal(str(amount))
    if amount_decimal < 0:
        # Negative amounts that aren't INCOME category default to refund
        return "refund"

    return "expense"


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
            plaid_primary_category = row.get("plaid_primary_category")
            plaid_detailed_category = row.get("plaid_detailed_category")
        else:
            # Tuple format variations:
            # 4-tuple: (amount, category, custom_category, custom_type)
            # 6-tuple: (amount, category, custom_category, custom_type, plaid_primary, plaid_detailed)
            if len(row) >= 6:
                amount, plaid_category, custom_category, custom_type, plaid_primary_category, plaid_detailed_category = row[:6]
            elif len(row) == 4:
                amount, plaid_category, custom_category, custom_type = row
                plaid_primary_category = None
                plaid_detailed_category = None
            else:
                amount, plaid_category, custom_category = row
                custom_type = None
                plaid_primary_category = None
                plaid_detailed_category = None

        if amount is None:
            continue

        amount = Decimal(str(amount))

        # Skip zero amounts
        if amount == 0:
            continue

        # Normalize category for grouping: map Plaid and custom categories to OlliDash parent groups
        # This ensures transactions are grouped under consistent parent headings, regardless of
        # whether they have custom category overrides
        row_dict = {
            "category": plaid_primary_category or plaid_category,
            "custom_category": custom_category,
        }
        grouping_category = _get_grouping_category(row_dict)

        # Get effective type (custom override or computed)
        # For dict rows, pass as-is; for tuple rows, convert to dict
        if isinstance(row, dict):
            effective_type = _get_effective_type(row)
        else:
            effective_type = _get_effective_type({
                "category": plaid_category,
                "custom_category": custom_category,
                "custom_type": custom_type,
                "amount": amount
            })

        # Skip transfers
        if effective_type == "transfer":
            continue

        # Skip payments (they don't count as spending)
        if effective_type == "payment":
            continue

        category_totals = categories.setdefault(
            grouping_category,
            {
                "income": Decimal("0"),
                "expenses": Decimal("0"),
                "refunds": Decimal("0"),
            },
        )

        # Route based on effective type
        if effective_type == "income":
            # Income is always a positive bucket, regardless of sign
            inflow = abs(amount)
            income += inflow
            category_totals["income"] += inflow
        elif effective_type == "refund":
            # Refunds are always positive amounts
            refund_amount = abs(amount)
            refunds += refund_amount
            category_totals["refunds"] += refund_amount
        else:  # "expense" or unknown
            expense_amount = abs(amount)
            expenses += expense_amount
            category_totals["expenses"] += expense_amount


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
    if PLAID_SYNC_TOMBSTONES_ENABLED:
        query = query.eq("plaid_removed", False)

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
        "category,custom_category,amount,custom_type,plaid_primary_category,plaid_detailed_category",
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
        "merchant,amount,transaction_date,category,custom_category,custom_type",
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
        if _transaction_matches_grouping_category(row, category)
        and _get_effective_type(row) not in {"payment", "transfer"}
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


def get_supabase_monthly_transactions(user_id, access_token, month):
    revision_field = ",category_revision" if PLAID_SYNC_REVISIONS_ENABLED else ""
    rows = _fetch_supabase_transactions(
        user_id,
        access_token,
        (
            "plaid_transaction_id,item_id,merchant,amount,transaction_date,"
            "category,custom_category,plaid_primary_category,plaid_detailed_category,custom_type,pending"
            f"{revision_field},"
            "accounts!transactions_account_item_owner_fk("
            "plaid_account_id,name,official_name,mask,type,subtype)"
        ),
        month=month,
        order_by_date=True,
    )
    transactions = []
    for row in rows:
        account_data = row.get("accounts") or {}
        account = (
            account_data[0]
            if isinstance(account_data, list) and account_data
            else account_data
            if isinstance(account_data, dict)
            else {}
        )
        transactions.append(
            {
                "id": row.get("plaid_transaction_id"),
                "item_id": row.get("item_id"),
                "merchant": row.get("merchant"),
                "amount": (
                    float(row["amount"])
                    if row.get("amount") is not None
                    else None
                ),
                "date": row.get("transaction_date"),
                "plaid_category": row.get("category"),
                "custom_category": row.get("custom_category"),
                "category": row.get("custom_category") or row.get("category"),
                "plaid_primary_category": row.get("plaid_primary_category"),
                "plaid_detailed_category": row.get("plaid_detailed_category"),
                "custom_type": row.get("custom_type"),
                "account_id": account.get("plaid_account_id"),
                "account_name": account.get("official_name") or account.get("name"),
                "account_mask": account.get("mask"),
                "account_type": account.get("type"),
                "account_subtype": account.get("subtype"),
                "pending": bool(row.get("pending", False)),
                **(
                    {"category_revision": row.get("category_revision")}
                    if PLAID_SYNC_REVISIONS_ENABLED
                    else {}
                ),
            }
        )
    return transactions


def get_supabase_monthly_transaction_context(user_id, access_token, month):
    rows = _fetch_supabase_transactions(
        user_id,
        access_token,
        (
            "plaid_transaction_id,item_id,amount,transaction_date,"
            "category,custom_category,plaid_primary_category,plaid_detailed_category,currency_code,pending,"
            "accounts!transactions_account_item_owner_fk("
            "id,plaid_account_id,type,subtype,currency_code)"
        ),
        month=month,
        order_by_date=True,
    )
    context = []
    for row in rows:
        account_data = row.get("accounts") or {}
        account = (
            account_data[0]
            if isinstance(account_data, list) and account_data
            else account_data
            if isinstance(account_data, dict)
            else {}
        )
        context.append(
            {
                "id": row.get("plaid_transaction_id"),
                "item_id": row.get("item_id"),
                "amount": (
                    float(row["amount"])
                    if row.get("amount") is not None
                    else None
                ),
                "date": row.get("transaction_date"),
                "plaid_category": row.get("category"),
                "custom_category": row.get("custom_category"),
                "plaid_primary_category": row.get("plaid_primary_category"),
                "plaid_detailed_category": row.get("plaid_detailed_category"),
                "display_category": (
                    row.get("custom_category")
                    or row.get("category")
                    or "Unknown"
                ),
                "transaction_currency_code": row.get("currency_code"),
                "pending": bool(row.get("pending", False)),
                "account_id": account.get("plaid_account_id"),
                "account_relationship_id": account.get("id"),
                "account_type": account.get("type"),
                "account_subtype": account.get("subtype"),
                "account_currency_code": account.get("currency_code"),
            }
        )
    return context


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
        try:
            return sqlite_operation(*args, environment=environment)
        except ReplicaStaleError as error:
            raise DashboardReadError("SQLite replication requires recovery.") from error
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


def get_monthly_transactions(user: AuthenticatedUser, month):
    if DASHBOARD_DATA_SOURCE == "sqlite":
        rows = _read(
            get_sqlite_monthly_transactions,
            get_supabase_monthly_transactions,
            user,
            month,
        )
        return [
            {
                "id": row[0],
                "item_id": row[1],
                "merchant": row[2],
                "amount": float(row[3]) if row[3] is not None else None,
                "date": row[4],
                "plaid_category": row[5],
                "custom_category": row[6],
                "category": row[6] or _get_automatic_category(row[6], row[8], row[7]) or row[5],
                "plaid_primary_category": row[7],
                "plaid_detailed_category": row[8],
                "custom_type": row[9],
                "account_id": row[10],
                "account_name": None,
                "account_mask": None,
                "account_type": row[12] if len(row) > 12 else None,
                "account_subtype": row[13] if len(row) > 13 else None,
                "pending": bool(row[11]) if len(row) > 11 and row[11] is not None else False,
            }
            for row in rows
        ]
    return _read(
        get_sqlite_monthly_transactions,
        get_supabase_monthly_transactions,
        user,
        month,
    )


def get_monthly_transaction_context(user: AuthenticatedUser, month):
    if DASHBOARD_DATA_SOURCE == "sqlite":
        rows = _read(
            get_sqlite_monthly_transaction_context,
            get_supabase_monthly_transaction_context,
            user,
            month,
        )
        return [
            {
                "id": row[0],
                "item_id": row[1],
                "amount": float(row[2]) if row[2] is not None else None,
                "date": row[3],
                "plaid_category": row[4],
                "custom_category": row[5],
                "plaid_primary_category": row[6],
                "plaid_detailed_category": row[7],
                "display_category": row[5] or _get_automatic_category(row[5], row[7], row[6]) or row[4] or "Unknown",
                "transaction_currency_code": row[8],
                "pending": bool(row[9]) if row[9] is not None else None,
                "account_id": row[10],
                "account_relationship_id": row[11],
                "account_type": row[12],
                "account_subtype": row[13],
                "account_currency_code": row[14],
            }
            for row in rows
        ]
    return _read(
        get_sqlite_monthly_transaction_context,
        get_supabase_monthly_transaction_context,
        user,
        month,
    )


def get_dashboard_data(user: AuthenticatedUser, month=None):
    return _read(
        _get_sqlite_dashboard_data,
        get_supabase_dashboard_data,
        user,
        month,
    )


def get_recent_transactions(user: AuthenticatedUser):
    if PLAID_SYNC_REVISIONS_ENABLED:
        if not PLAID_SYNC_TOMBSTONES_ENABLED:
            raise DashboardReadError("Revision checking requires tombstone-aware reads.")
        if DASHBOARD_DATA_SOURCE not in {"sqlite", "supabase"}:
            raise DashboardReadError("The dashboard data source is invalid.")
        return _read_from_supabase(
            get_supabase_recent_transactions, user.user_id, user.access_token
        )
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
