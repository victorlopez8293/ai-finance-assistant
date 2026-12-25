import logging
from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from httpx import HTTPError as HttpxError
from postgrest.exceptions import APIError

from app.database import (
    ReplicaStaleError,
    get_available_months as get_sqlite_available_months,
    get_dashboard_transaction_context as get_sqlite_dashboard_transaction_context,
    get_dashboard_transactions as get_sqlite_dashboard_transactions,
    get_transaction_classification_context as get_sqlite_transaction_classification_context,
    get_monthly_transaction_context as get_sqlite_monthly_transaction_context,
    get_monthly_transactions as get_sqlite_monthly_transactions,
    get_recent_transactions as get_sqlite_recent_transactions,
    get_transactions_by_category as get_sqlite_transactions_by_category,
)
from app.auth import AuthenticatedUser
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
    classify_transaction_batch,
)


logger = logging.getLogger(__name__)
PAGE_SIZE = 1000
_CENT = Decimal("0.01")
_TRANSFER_CATEGORIES = {"TRANSFER_IN", "TRANSFER_OUT"}


class DashboardReadError(Exception):
    pass


def build_transaction_classification_preview(transaction):
    return build_transaction_classification_previews([transaction])[0]


def build_transaction_classification_previews(transactions):
    return [
        asdict(classification)
        for classification in classify_transaction_batch(transactions)
    ]


def _supabase_account(transaction):
    account = transaction.get("accounts") or {}
    if isinstance(account, list):
        return account[0] if account else {}
    return account if isinstance(account, dict) else {}


def _normalize_supabase_transaction(transaction):
    account = _supabase_account(transaction)
    normalized = {
        "id": transaction.get("plaid_transaction_id"),
        "item_id": transaction.get("item_id"),
        "merchant": transaction.get("merchant"),
        "amount": (
            float(transaction["amount"])
            if transaction.get("amount") is not None
            else None
        ),
        "date": transaction.get("transaction_date"),
        "plaid_category": transaction.get("category"),
        "custom_category": transaction.get("custom_category"),
        "category": (
            transaction.get("custom_category")
            or transaction.get("category")
        ),
        "account_id": account.get("plaid_account_id"),
        "account_relationship_id": account.get("id"),
        "account_type": account.get("type"),
        "account_subtype": account.get("subtype"),
        "pending": bool(transaction.get("pending", False)),
    }
    if "custom_flow_type" in transaction:
        normalized["custom_flow_type"] = transaction.get("custom_flow_type")
    return normalized


def _normalize_sqlite_context(row):
    extended = len(row) >= 14
    normalized = {
        "id": row[0],
        "item_id": row[1],
        "amount": float(row[2]) if row[2] is not None else None,
        "date": row[3],
        "plaid_category": row[4],
        "custom_category": row[5],
        "display_category": row[5] or row[4] or "Unknown",
        "transaction_currency_code": row[7] if extended else row[6],
        "pending": bool(row[8]) if extended and row[8] is not None else (
            bool(row[7]) if not extended and row[7] is not None else False
        ),
        "account_id": row[9] if extended else row[8],
        "account_relationship_id": row[10] if extended else row[9],
        "account_type": row[11] if extended else row[10],
        "account_subtype": row[12] if extended else row[11],
        "account_currency_code": row[13] if extended else row[12],
    }
    if extended:
        normalized["custom_flow_type"] = row[6]
    return normalized


def _classified_amount(classification, transaction):
    if classification.flow_type in {"payment", "transfer", "ambiguous"}:
        return "excluded", Decimal("0")
    amount = Decimal(str(transaction.get("amount")))
    if classification.flow_type == "expense":
        return "expense", abs(amount)
    if classification.flow_type == "refund":
        return "refund", abs(amount)
    if classification.flow_type == "income":
        return "income", abs(amount)
    return None, amount


def _transaction_key(transaction):
    item_id = transaction.get("item_id")
    transaction_id = transaction.get("id")
    if item_id is not None and transaction_id is not None:
        return item_id, transaction_id
    return "row", id(transaction)


def _summarize_classification(rows, classification_context=None):
    if classification_context is None:
        classifications = classify_transaction_batch(rows)
    else:
        context_classifications = classify_transaction_batch(
            classification_context
        )
        classification_by_transaction = {
            _transaction_key(transaction): classification
            for transaction, classification in zip(
                classification_context,
                context_classifications,
            )
        }
        classifications = [
            classification_by_transaction[_transaction_key(row)]
            for row in rows
        ]
    summary_rows = []
    for row, classification in zip(rows, classifications):
        flow_type, amount = _classified_amount(classification, row)
        if flow_type is None:
            plaid_category = row.get("plaid_category")
            if plaid_category in _TRANSFER_CATEGORIES or amount == 0:
                flow_type = "excluded"
            elif amount < 0:
                flow_type = (
                    "income" if plaid_category == "INCOME" else "refund"
                )
                amount = abs(amount)
            else:
                flow_type = "expense"
                amount = abs(amount)
        summary_rows.append((row, classification, flow_type, amount))
    return summary_rows


def _rounded_amount(amount):
    return float(amount.quantize(_CENT, rounding=ROUND_HALF_UP))


def _summarize_finances(rows, classification_context=None):
    income = Decimal("0")
    expenses = Decimal("0")
    refunds = Decimal("0")
    categories = {}

    if rows and isinstance(rows[0], dict):
        summary_rows = _summarize_classification(
            rows,
            classification_context,
        )
    else:
        summary_rows = []
        for row in rows:
            amount, plaid_category, custom_category = row
            normalized = {
                "amount": amount,
                "plaid_category": plaid_category,
                "custom_category": custom_category,
            }
            summary_rows.append((normalized, None, None, Decimal(str(amount))))

    for row, classification, classified_type, classified_amount in summary_rows:
        if isinstance(row, dict):
            amount = Decimal(str(row.get("amount")))
            plaid_category = row.get("plaid_category") or row.get("category")
            custom_category = row.get("custom_category")
        else:
            amount, plaid_category, custom_category = row

        if amount is None:
            continue

        amount = Decimal(str(amount))
        display_category = (
            row.get("custom_category")
            or row.get("plaid_category")
            or row.get("category")
            or "Unknown"
        )
        if classified_type == "excluded":
            continue
        if classified_type is None:
            plaid_category = row.get("plaid_category")
            if plaid_category in _TRANSFER_CATEGORIES or classified_amount == 0:
                continue
            classified_type = (
                "income"
                if classified_amount < 0 and plaid_category == "INCOME"
                else "refund"
                if classified_amount < 0
                else "expense"
            )
            classified_amount = abs(classified_amount)

        category_totals = categories.setdefault(
            display_category,
            {
                "income": Decimal("0"),
                "expenses": Decimal("0"),
                "refunds": Decimal("0"),
            },
        )
        if classified_type == "income":
            income += classified_amount
            category_totals["income"] += classified_amount
        elif classified_type == "refund":
            refunds += classified_amount
            category_totals["refunds"] += classified_amount
        else:
            expenses += classified_amount
            category_totals["expenses"] += classified_amount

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
    context_days=0,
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
        start = datetime.strptime(bounds[0], "%Y-%m-%d") - timedelta(
            days=context_days
        )
        end = datetime.strptime(bounds[1], "%Y-%m-%d") + timedelta(
            days=context_days
        )
        query = query.gte(
            "transaction_date",
            start.strftime("%Y-%m-%d"),
        ).lt(
            "transaction_date",
            end.strftime("%Y-%m-%d"),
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
        (
            "plaid_transaction_id,item_id,merchant,amount,transaction_date,"
            "category,custom_category,custom_flow_type,pending,"
            "accounts!transactions_account_item_owner_fk("
            "id,plaid_account_id,type,subtype)"
        ),
        month=month,
        context_days=3,
    )
    classification_context = [
        _normalize_supabase_transaction(row) for row in rows
    ]
    month_rows = [
        row
        for row in classification_context
        if not row.get("date") or row["date"][:7] == month
    ] if month else classification_context
    return _summarize_finances(
        month_rows,
        classification_context=classification_context,
    )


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


def get_supabase_monthly_transactions(user_id, access_token, month):
    revision_field = ",category_revision" if PLAID_SYNC_REVISIONS_ENABLED else ""
    rows = _fetch_supabase_transactions(
        user_id,
        access_token,
        (
            "plaid_transaction_id,item_id,merchant,amount,transaction_date,"
            "category,custom_category,custom_flow_type,pending"
            f"{revision_field},"
            "accounts!transactions_account_item_owner_fk("
            "plaid_account_id,name,official_name,mask,type,subtype)"
        ),
        month=month,
        order_by_date=True,
        context_days=3,
    )
    context_rows = []
    for row in rows:
        transaction = _normalize_supabase_transaction(row)
        account = _supabase_account(row)
        transaction.update(
            {
                "account_name": account.get("official_name") or account.get("name"),
                "account_mask": account.get("mask"),
                **(
                    {"category_revision": row.get("category_revision")}
                    if PLAID_SYNC_REVISIONS_ENABLED
                    else {}
                ),
            }
        )
        context_rows.append(transaction)
    previews = build_transaction_classification_previews(context_rows)
    for transaction, preview in zip(context_rows, previews):
        transaction["classification_preview"] = preview
    return [
        transaction
        for transaction in context_rows
        if not transaction.get("date") or transaction["date"][:7] == month
    ]


def get_supabase_monthly_transaction_context(user_id, access_token, month):
    rows = _fetch_supabase_transactions(
        user_id,
        access_token,
        (
            "plaid_transaction_id,item_id,amount,transaction_date,"
            "category,custom_category,custom_flow_type,currency_code,pending,"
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
        normalized = {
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
        if "custom_flow_type" in row:
            normalized["custom_flow_type"] = row.get("custom_flow_type")
        context.append(normalized)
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
    source_rows = get_sqlite_dashboard_transaction_context(
        month=month,
        environment=environment or _dashboard_environment(),
    )
    if source_rows and len(source_rows[0]) == 3:
        return _summarize_finances(source_rows)
    rows = [
        _normalize_sqlite_context(row)
        for row in source_rows
    ]
    month_rows = [
        row
        for row in rows
        if not month or not row.get("date") or row["date"][:7] == month
    ]
    return _summarize_finances(
        month_rows,
        classification_context=rows,
    )


def get_monthly_transactions(user: AuthenticatedUser, month):
    if DASHBOARD_DATA_SOURCE == "sqlite":
        rows = _read(
            get_sqlite_monthly_transactions,
            get_supabase_monthly_transactions,
            user,
            month,
        )
        transactions = []
        for row in rows:
            extended = len(row) >= 12
            transaction = {
                "id": row[0],
                "item_id": row[1],
                "merchant": row[2],
                "amount": float(row[3]) if row[3] is not None else None,
                "date": row[4],
                "plaid_category": row[5],
                "custom_category": row[6],
                "category": row[6] or row[5],
                "account_id": row[8] if extended else row[7],
                "account_name": None,
                "account_mask": None,
                "account_type": row[10] if extended and len(row) > 10 else None,
                "account_subtype": row[11] if extended and len(row) > 11 else None,
                "pending": (
                    bool(row[9])
                    if extended and row[9] is not None
                    else bool(row[8])
                    if not extended and len(row) > 8 and row[8] is not None
                    else False
                ),
            }
            if extended:
                transaction["custom_flow_type"] = row[7]
            transactions.append(transaction)
        return transactions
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
        transactions = []
        for row in rows:
            extended = len(row) >= 14
            transaction = {
                "id": row[0],
                "item_id": row[1],
                "amount": float(row[2]) if row[2] is not None else None,
                "date": row[3],
                "plaid_category": row[4],
                "custom_category": row[5],
                "display_category": row[5] or row[4] or "Unknown",
                "transaction_currency_code": row[7] if extended else row[6],
                "pending": bool(row[8]) if extended and row[8] is not None else (
                    bool(row[7]) if not extended and row[7] is not None else None
                ),
                "account_id": row[9] if extended else row[8],
                "account_relationship_id": row[10] if extended else row[9],
                "account_type": row[11] if extended else row[10],
                "account_subtype": row[12] if extended else row[11],
                "account_currency_code": row[13] if extended else row[12],
            }
            if extended:
                transaction["custom_flow_type"] = row[6]
            transactions.append(transaction)
        return transactions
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


def get_transaction_classification(
    user: AuthenticatedUser,
    transaction_id,
    item_id,
):
    if DASHBOARD_DATA_SOURCE == "sqlite":
        rows = [
            _normalize_sqlite_context(row)
            for row in _read(
                get_sqlite_transaction_classification_context,
                lambda *_args, **_kwargs: [],
                user,
                transaction_id,
                item_id,
            )
        ]
    elif DASHBOARD_DATA_SOURCE == "supabase":
        client = get_supabase_user_client(user.access_token)
        try:
            response = (
                client.table("transactions")
                .select("transaction_date")
                .eq("user_id", user.user_id)
                .eq("item_id", item_id)
                .eq("plaid_transaction_id", transaction_id)
                .eq("plaid_removed", False)
                .limit(1)
                .execute()
            )
        except (APIError, HttpxError, TimeoutError) as error:
            raise DashboardReadError(
                "Transaction classification is unavailable."
            ) from error
        target = (response.data or [None])[0]
        if not target:
            raise DashboardReadError("Transaction classification was not found.")
        transaction_date = target.get("transaction_date")
        if not isinstance(transaction_date, str) or len(transaction_date) < 7:
            raise DashboardReadError("Transaction classification date is invalid.")
        rows = [
            _normalize_supabase_transaction(row)
            for row in _fetch_supabase_transactions(
                user.user_id,
                user.access_token,
                (
                    "plaid_transaction_id,item_id,merchant,amount,transaction_date,"
                    "category,custom_category,custom_flow_type,pending,"
                    "accounts!transactions_account_item_owner_fk("
                    "id,plaid_account_id,type,subtype)"
                ),
                month=transaction_date[:7],
                context_days=3,
            )
        ]
    else:
        raise DashboardReadError("The dashboard data source is invalid.")

    for row, preview in zip(rows, build_transaction_classification_previews(rows)):
        if (
            row.get("id") == transaction_id
            and row.get("item_id") == item_id
        ):
            return preview
    raise DashboardReadError("Transaction classification was not found.")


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
