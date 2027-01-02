from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
import json
import logging
import re
from pathlib import Path
from typing import Optional
from uuid import UUID, uuid4

from plaid.exceptions import ApiException
from pydantic import BaseModel, StrictBool
from urllib3.exceptions import (
    HTTPError as Urllib3Error,
    ConnectionError as Urllib3ConnectionError,
    TimeoutError as Urllib3TimeoutError,
    MaxRetryError as Urllib3MaxRetryError,
)
import jwt

from app.webhook_verification import (
    verify_webhook_signature,
    WebhookVerificationError,
    WebhookSignatureInvalidError,
    WebhookBodyHashMismatchError,
    WebhookExpiredError,
)

from app.webhook_dispatch import (
    dispatch_sync_updates_available,
    WebhookDispatchError,
    ItemNotFoundError,
    UserNotFoundError,
    SyncNotPreparedError,
)

from app.webhook_sync_coordinator import (
    execute_background_sync,
)

from app.database import (
    ReplicaStaleError,
    create_tables,
    reset_transaction_category,
    reset_transaction_type,
    update_transaction_category,
    update_transaction_type,
)

from app.dashboard_repository import (
    DashboardReadError,
    build_transaction_classification_preview,
    get_available_months,
    get_dashboard_data,
    get_monthly_transactions,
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
    plaid_item_has_secret,
    archive_plaid_item_without_secret,
    store_plaid_item,
    finalize_plaid_item_disconnect,
    mark_plaid_item_reauth_required,
    mark_plaid_item_reconnected,
    update_plaid_item_metadata,
)
from app.plaid_service import get_plaid_status
from app.plaid_sync import InvalidSyncPageError, collect_transaction_updates
from app.settings import (
    DASHBOARD_DATA_SOURCE,
    DASHBOARD_PLAID_ENV,
    PLAID_ENV,
    PLAID_SYNC_REVISIONS_ENABLED,
    PLAID_SYNC_TOMBSTONES_ENABLED,
    PLAID_WEBHOOK_URL,
    SUPABASE_ANON_KEY,
    SUPABASE_URL,
)
from app.supabase_client import (
    SupabaseConnectionError,
    SupabaseCategoryConflictError,
    SupabaseNotConfiguredError,
    SupabaseReadError,
    SupabaseWriteError,
    check_supabase_connection,
    compare_and_set_supabase_category,
    get_supabase_active_accounts,
    upsert_supabase_account,
    reset_supabase_transaction_category,
    reset_supabase_transaction_type,
    update_supabase_transaction_category,
    update_supabase_transaction_type,
)
from app.supabase_sync_recovery import (
    apply_supabase_recovery,
    find_pending_supabase_recovery,
    prepare_supabase_recovery,
)

from app.plaid_client import (
    PlaidEnvironmentNotConfiguredError,
    create_link_token,
    exchange_public_token,
    get_accounts,
    get_institution_logo,
    get_item_metadata,
    get_transactions,
    create_update_link_token,
    item_webhook_update,
    remove_item,
)
from app.sqlite_replication import ReplicationError, reconcile_sqlite

app = FastAPI()
logger = logging.getLogger(__name__)

create_tables()

# Primary Categories (official Plaid PFC v2 as of 2025-12)
TRANSACTION_CATEGORIES = (
    "BANK_FEES",
    "ENTERTAINMENT",
    "FOOD_AND_DRINK",
    "GENERAL_MERCHANDISE",
    "GENERAL_SERVICES",
    "GOVERNMENT_AND_NON_PROFIT",
    "HOME_IMPROVEMENT",
    "INCOME",
    "LOAN_DISBURSEMENTS",
    "LOAN_PAYMENTS",
    "MEDICAL",
    "OTHER",
    "PERSONAL_CARE",
    "RENT_AND_UTILITIES",
    "TRANSFER_IN",
    "TRANSFER_OUT",
    "TRANSPORTATION",
    "TRAVEL",
    "Unknown",  # Custom category for unclassified transactions
)

# Plaid PFC v2 detailed categories grouped by primary category
# Source: https://plaid.com/documents/pfc-taxonomy-all.csv
PLAID_DETAILED_CATEGORIES_BY_PRIMARY = {
    "BANK_FEES": [
        "BANK_FEES_ATM_FEES",
        "BANK_FEES_CASH_ADVANCE",
        "BANK_FEES_FOREIGN_TRANSACTION_FEES",
        "BANK_FEES_INSUFFICIENT_FUNDS",
        "BANK_FEES_INTEREST_CHARGE",
        "BANK_FEES_LATE_FEES",
        "BANK_FEES_OTHER_BANK_FEES",
        "BANK_FEES_OVERDRAFT_FEES",
    ],
    "ENTERTAINMENT": [
        "ENTERTAINMENT_CASINOS_AND_GAMBLING",
        "ENTERTAINMENT_MUSIC_AND_AUDIO",
        "ENTERTAINMENT_OTHER_ENTERTAINMENT",
        "ENTERTAINMENT_SPORTING_EVENTS_AMUSEMENT_PARKS_AND_MUSEUMS",
        "ENTERTAINMENT_TV_AND_MOVIES",
        "ENTERTAINMENT_VIDEO_GAMES",
    ],
    "FOOD_AND_DRINK": [
        "FOOD_AND_DRINK_BEER_WINE_AND_LIQUOR",
        "FOOD_AND_DRINK_COFFEE",
        "FOOD_AND_DRINK_FAST_FOOD",
        "FOOD_AND_DRINK_GROCERIES",
        "FOOD_AND_DRINK_OTHER_FOOD_AND_DRINK",
        "FOOD_AND_DRINK_RESTAURANT",
        "FOOD_AND_DRINK_VENDING_MACHINES",
    ],
    "GENERAL_MERCHANDISE": [
        "GENERAL_MERCHANDISE_BOOKSTORES_AND_NEWSSTANDS",
        "GENERAL_MERCHANDISE_CLOTHING_AND_ACCESSORIES",
        "GENERAL_MERCHANDISE_CONVENIENCE_STORES",
        "GENERAL_MERCHANDISE_DEPARTMENT_STORES",
        "GENERAL_MERCHANDISE_DISCOUNT_STORES",
        "GENERAL_MERCHANDISE_ELECTRONICS",
        "GENERAL_MERCHANDISE_GIFTS_AND_NOVELTIES",
        "GENERAL_MERCHANDISE_OFFICE_SUPPLIES",
        "GENERAL_MERCHANDISE_ONLINE_MARKETPLACES",
        "GENERAL_MERCHANDISE_OTHER_GENERAL_MERCHANDISE",
        "GENERAL_MERCHANDISE_PET_SUPPLIES",
        "GENERAL_MERCHANDISE_SPORTING_GOODS",
        "GENERAL_MERCHANDISE_SUPERSTORES",
        "GENERAL_MERCHANDISE_TOBACCO_AND_VAPE",
    ],
    "GENERAL_SERVICES": [
        "GENERAL_SERVICES_ACCOUNTING_AND_FINANCIAL_PLANNING",
        "GENERAL_SERVICES_AUTOMOTIVE",
        "GENERAL_SERVICES_CHILDCARE",
        "GENERAL_SERVICES_CONSULTING_AND_LEGAL",
        "GENERAL_SERVICES_EDUCATION",
        "GENERAL_SERVICES_INSURANCE",
        "GENERAL_SERVICES_OTHER_GENERAL_SERVICES",
        "GENERAL_SERVICES_POSTAGE_AND_SHIPPING",
        "GENERAL_SERVICES_STORAGE",
    ],
    "GOVERNMENT_AND_NON_PROFIT": [
        "GOVERNMENT_AND_NON_PROFIT_DONATIONS",
        "GOVERNMENT_AND_NON_PROFIT_GOVERNMENT_DEPARTMENTS_AND_AGENCIES",
        "GOVERNMENT_AND_NON_PROFIT_OTHER_GOVERNMENT_AND_NON_PROFIT",
        "GOVERNMENT_AND_NON_PROFIT_TAX_PAYMENT",
    ],
    "HOME_IMPROVEMENT": [
        "HOME_IMPROVEMENT_FURNITURE",
        "HOME_IMPROVEMENT_HARDWARE",
        "HOME_IMPROVEMENT_OTHER_HOME_IMPROVEMENT",
        "HOME_IMPROVEMENT_REPAIR_AND_MAINTENANCE",
        "HOME_IMPROVEMENT_SECURITY",
    ],
    "INCOME": [
        "INCOME_CHILD_SUPPORT",
        "INCOME_CONTRACTOR",
        "INCOME_DIVIDENDS",
        "INCOME_GIG_ECONOMY",
        "INCOME_INTEREST_EARNED",
        "INCOME_LONG_TERM_DISABILITY",
        "INCOME_MILITARY",
        "INCOME_OTHER",
        "INCOME_RENTAL",
        "INCOME_RETIREMENT_PENSION",
        "INCOME_SALARY",
        "INCOME_TAX_REFUND",
        "INCOME_UNEMPLOYMENT",
    ],
    "LOAN_DISBURSEMENTS": [
        "LOAN_DISBURSEMENTS_AUTO",
        "LOAN_DISBURSEMENTS_CASH_ADVANCES",
        "LOAN_DISBURSEMENTS_EWA",
        "LOAN_DISBURSEMENTS_MORTGAGE",
        "LOAN_DISBURSEMENTS_OTHER_DISBURSEMENT",
        "LOAN_DISBURSEMENTS_PERSONAL",
        "LOAN_DISBURSEMENTS_STUDENT",
    ],
    "LOAN_PAYMENTS": [
        "LOAN_PAYMENTS_BNPL",
        "LOAN_PAYMENTS_CAR_PAYMENT",
        "LOAN_PAYMENTS_CASH_ADVANCES",
        "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT",
        "LOAN_PAYMENTS_EWA",
        "LOAN_PAYMENTS_MORTGAGE_PAYMENT",
        "LOAN_PAYMENTS_OTHER_PAYMENT",
        "LOAN_PAYMENTS_PERSONAL_LOAN_PAYMENT",
        "LOAN_PAYMENTS_STUDENT_LOAN_PAYMENT",
    ],
    "MEDICAL": [
        "MEDICAL_DENTAL_CARE",
        "MEDICAL_EYE_CARE",
        "MEDICAL_NURSING_CARE",
        "MEDICAL_OTHER_MEDICAL",
        "MEDICAL_PHARMACIES_AND_SUPPLEMENTS",
        "MEDICAL_PRIMARY_CARE",
        "MEDICAL_VETERINARY_SERVICES",
    ],
    "OTHER": [
        "OTHER_OTHER",
    ],
    "PERSONAL_CARE": [
        "PERSONAL_CARE_GYMS_AND_FITNESS_CENTERS",
        "PERSONAL_CARE_HAIR_AND_BEAUTY",
        "PERSONAL_CARE_LAUNDRY_AND_DRY_CLEANING",
        "PERSONAL_CARE_OTHER_PERSONAL_CARE",
    ],
    "RENT_AND_UTILITIES": [
        "RENT_AND_UTILITIES_GAS_AND_ELECTRICITY",
        "RENT_AND_UTILITIES_INTERNET_AND_CABLE",
        "RENT_AND_UTILITIES_OTHER_UTILITIES",
        "RENT_AND_UTILITIES_RENT",
        "RENT_AND_UTILITIES_SEWAGE_AND_WASTE_MANAGEMENT",
        "RENT_AND_UTILITIES_TELEPHONE",
        "RENT_AND_UTILITIES_WATER",
    ],
    "TRANSFER_IN": [
        "TRANSFER_IN_ACCOUNT_TRANSFER",
        "TRANSFER_IN_DEPOSIT",
        "TRANSFER_IN_INVESTMENT_AND_RETIREMENT_FUNDS",
        "TRANSFER_IN_OTHER_TRANSFER_IN",
        "TRANSFER_IN_SAVINGS",
        "TRANSFER_IN_TRANSFER_IN_FROM_APPS",
        "TRANSFER_IN_WIRE",
    ],
    "TRANSFER_OUT": [
        "TRANSFER_OUT_ACCOUNT_TRANSFER",
        "TRANSFER_OUT_CRYPTO",
        "TRANSFER_OUT_INVESTMENT_AND_RETIREMENT_FUNDS",
        "TRANSFER_OUT_OTHER_TRANSFER_OUT",
        "TRANSFER_OUT_SAVINGS",
        "TRANSFER_OUT_TRANSFER_OUT_FROM_APPS",
        "TRANSFER_OUT_WIRE",
        "TRANSFER_OUT_WITHDRAWAL",
    ],
    "TRANSPORTATION": [
        "TRANSPORTATION_BIKES_AND_SCOOTERS",
        "TRANSPORTATION_GAS",
        "TRANSPORTATION_OTHER_TRANSPORTATION",
        "TRANSPORTATION_PARKING",
        "TRANSPORTATION_PUBLIC_TRANSIT",
        "TRANSPORTATION_TAXIS_AND_RIDE_SHARES",
        "TRANSPORTATION_TOLLS",
    ],
    "TRAVEL": [
        "TRAVEL_FLIGHTS",
        "TRAVEL_LODGING",
        "TRAVEL_OTHER_TRAVEL",
        "TRAVEL_RENTAL_CARS",
    ],
    "Unknown": ["Unknown"],  # Custom category
}

# Build a set of all valid detailed categories for fast lookup
_ALL_PLAID_DETAILED_CATEGORIES = set()
for detailed_list in PLAID_DETAILED_CATEGORIES_BY_PRIMARY.values():
    _ALL_PLAID_DETAILED_CATEGORIES.update(detailed_list)


# 12 OlliDash predefined category groups with 73 categories
PREDEFINED_CUSTOM_CATEGORIES = {
    "Housing & Home": [
        "Rent / Mortgage",
        "Utilities",
        "Internet / Phone",
        "Home Maintenance & Repairs",
        "Furniture / Appliances",
        "Household Supplies",
    ],
    "Food & Drink": [
        "Groceries",
        "Dining Out",
        "Fast Food",
        "Coffee Shops",
    ],
    "Transportation": [
        "Gasoline / Fuel",
        "Public Transit",
        "Rideshare",
        "Car Insurance",
        "Car Repairs & Maintenance",
        "Oil Changes",
        "Parking & Tolls",
        "Vehicle Registration",
    ],
    "Health & Wellness": [
        "Healthcare / Doctor Visits",
        "Prescriptions",
        "Dental",
        "Vision",
        "Fitness / Gym",
        "Personal Care",
        "Health Supplements",
    ],
    "Financial": [
        "Debt Payments",
        "Insurance",
        "Taxes & Government Fees",
        "Bank Fees",
        "Investment Contributions",
        "Retirement Contributions",
    ],
    "Lifestyle & Entertainment": [
        "Subscriptions & Memberships",
        "Entertainment",
        "Clothing",
        "Streaming Services",
        "Hobbies & Interests",
        "Sports Equipment",
        "Photography",
    ],
    "Education & Work": [
        "Courses / Training",
        "Books",
        "Work-related Tools",
        "Office & Equipment",
        "School Supplies",
        "Conferences & Events",
    ],
    "Family & Pets": [
        "Family Expenses",
        "Child Support",
        "Childcare",
        "Family Activities",
        "Baby Supplies",
        "Allowances",
        "Pets / Pet Supplies",
    ],
    "Gifts & Celebrations": [
        "Gifts & Celebrations",
        "Birthday Gifts",
        "Donations",
    ],
    "Travel": [
        "Travel & Vacation",
        "Flights",
        "Hotels / Lodging",
        "Car Rentals",
    ],
    "Savings Goals": [
        "Emergency Fund",
        "Vacation Fund",
        "New Car Fund",
        "House Down Payment",
        "Retirement Savings",
        "Other Savings Goals",
    ],
    "Income": [
        "Salary / Wages",
        "Rental Income",
        "Business / Contractor Income",
        "Interest Earned",
        "Dividends",
        "Retirement / Pension",
        "Government Benefits",
        "Tax Refunds",
        "Other Income",
    ],
}



def _is_valid_category(category: str) -> bool:
    """
    Validate a category.

    Accepts:
    - Primary categories (from TRANSACTION_CATEGORIES)
    - Plaid detailed categories (from Plaid PFC v2)
    - User-defined hierarchical categories (format: words separated by " > ")
    """
    if not category or not isinstance(category, str):
        return False

    # Check if it's a primary category
    if category in TRANSACTION_CATEGORIES:
        return True

    # Check if it's a Plaid detailed category
    if category in _ALL_PLAID_DETAILED_CATEGORIES:
        return True

    # Check if it's a user-defined category (format: "Word > Word > Word")
    # Must have at least one > separator and non-empty parts
    if ">" in category:
        parts = [part.strip() for part in category.split(">")]
        return all(len(part) > 0 and part.isascii() for part in parts) and len(parts) >= 2

    return False


class LocalArchiveConfirmation(BaseModel):
    confirm_local_only: StrictBool


def _call_plaid(operation, *args):
    try:
        return operation(*args)
    except PlaidEnvironmentNotConfiguredError as error:
        raise HTTPException(
            status_code=503,
            detail="Plaid is not configured for the requested environment.",
        ) from error


def _ensure_supabase_item_accounts(
    user_id,
    item_id,
    access_token,
    environment,
    accounts_data=None,
):
    if accounts_data is None:
        accounts_data = _call_plaid(get_accounts, access_token, environment)

    account_ids = {}
    for account in accounts_data["accounts"]:
        account_ids[account["account_id"]] = upsert_supabase_account(
            user_id,
            item_id,
            account,
            environment,
        )

    return user_id, item_id, account_ids


def _get_user_plaid_item(
    user_id,
    item_id=None,
    allowed_statuses=("active",),
):
    try:
        return get_plaid_item(user_id, item_id, allowed_statuses)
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


def _normalized_account_name(account):
    name = account.get("official_name") or account.get("name")
    if not isinstance(name, str):
        return ""
    return re.sub(r"\s+", " ", name.strip().casefold())


def _normalized_name(name):
    if not isinstance(name, str):
        return ""
    return re.sub(r"\s+", " ", name.strip().casefold())


def _find_duplicate_account(
    user_id,
    environment,
    institution_id,
    institution_name,
    plaid_item_id,
    accounts,
):
    existing_accounts = get_supabase_active_accounts(user_id, environment)
    for candidate in accounts:
        persistent_id = candidate.get("persistent_account_id")
        candidate_name = _normalized_account_name(candidate)
        candidate_mask = candidate.get("mask")
        for existing in existing_accounts:
            existing_item = existing.get("plaid_items") or {}
            if existing_item.get("plaid_item_id") == plaid_item_id:
                continue
            existing_institution_id = existing_item.get("institution_id")

            if (
                persistent_id
                and existing.get("persistent_account_id") == persistent_id
            ):
                return existing

            known_ids_conflict = (
                institution_id
                and existing_institution_id
                and institution_id != existing_institution_id
            )
            institution_matches = (
                institution_id
                and institution_id == existing_institution_id
            ) or (
                _normalized_name(institution_name)
                and _normalized_name(institution_name)
                == _normalized_name(existing_item.get("institution_name"))
            )
            if known_ids_conflict or not institution_matches:
                continue

            if (
                candidate_mask
                and candidate_mask == existing.get("mask")
                and candidate_name
                and candidate_name == _normalized_account_name(existing)
                and candidate.get("type") == existing.get("type")
                and candidate.get("subtype") == existing.get("subtype")
            ):
                return existing
    return None


def _duplicate_response(institution_name, existing_item_id):
    bank_name = institution_name or "This institution"
    return JSONResponse(
        status_code=409,
        content={
            "detail": (
                f"{bank_name} is already connected. Sync or reconnect "
                "the existing institution instead."
            ),
            "existing_item_id": existing_item_id,
        },
    )


def _revoke_or_quarantine_plaid_item(
    user_id,
    plaid_item_id,
    access_token,
    environment,
    metadata,
):
    try:
        _call_plaid(remove_item, access_token, environment)
    except ApiException:
        try:
            return store_plaid_item(
                user_id,
                plaid_item_id,
                access_token,
                environment,
                metadata.get("institution_id"),
                metadata.get("institution_name"),
                "duplicate_cleanup_required",
            )
        except (PlaidItemStoreError, SupabaseNotConfiguredError) as error:
            raise HTTPException(
                status_code=503,
                detail=(
                    "Plaid could not revoke the unverified connection, and "
                    "it could not be saved for cleanup."
                ),
            ) from error
    return None


def _abort_unverified_connection(
    user_id,
    plaid_item_id,
    access_token,
    environment,
    detail,
    error,
):
    pending_item_id = _revoke_or_quarantine_plaid_item(
        user_id,
        plaid_item_id,
        access_token,
        environment,
        {},
    )
    if pending_item_id:
        return JSONResponse(
            status_code=503,
            content={
                "detail": (
                    f"{detail} Plaid could not revoke the connection; "
                    "disconnect the quarantined item before retrying."
                ),
                "item_id": pending_item_id,
            },
        )
    raise HTTPException(status_code=502, detail=detail) from error


def _cleanup_failed_connection(
    user_id,
    item_id,
    plaid_item_id,
    access_token,
    environment,
    metadata,
):
    try:
        _call_plaid(remove_item, access_token, environment)
    except ApiException:
        try:
            store_plaid_item(
                user_id,
                plaid_item_id,
                access_token,
                environment,
                metadata.get("institution_id"),
                metadata.get("institution_name"),
                "duplicate_cleanup_required",
            )
        except (PlaidItemStoreError, SupabaseNotConfiguredError) as error:
            raise HTTPException(
                status_code=503,
                detail=(
                    "The new connection could not be synchronized or revoked, "
                    "and it could not be saved for cleanup."
                ),
            ) from error
        return False

    try:
        finalize_plaid_item_disconnect(user_id, item_id)
    except (PlaidItemStoreError, SupabaseNotConfiguredError) as error:
        raise HTTPException(
            status_code=503,
            detail=(
                "Plaid revoked the new connection, but its local status could "
                "not be updated."
            ),
        ) from error
    return True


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
    return _call_plaid(create_link_token, user.user_id, PLAID_ENV, PLAID_WEBHOOK_URL)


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
        metadata = _call_plaid(get_item_metadata, access_token, PLAID_ENV)
    except ApiException as error:
        return _abort_unverified_connection(
            user.user_id,
            plaid_item_id,
            access_token,
            PLAID_ENV,
            "Plaid could not verify the connected institution details.",
            error,
        )
    try:
        accounts_data = _call_plaid(get_accounts, access_token, PLAID_ENV)
    except ApiException as error:
        pending_item_id = _revoke_or_quarantine_plaid_item(
            user.user_id,
            plaid_item_id,
            access_token,
            PLAID_ENV,
            metadata,
        )
        if pending_item_id:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": (
                        "Plaid could not retrieve accounts and could not "
                        "revoke the connection. Disconnect the quarantined "
                        "item before retrying."
                    ),
                    "item_id": pending_item_id,
                },
            )
        raise HTTPException(
            status_code=502,
            detail="Plaid could not retrieve accounts for the new connection.",
        ) from error
    try:
        duplicate = _find_duplicate_account(
            user.user_id,
            PLAID_ENV,
            metadata.get("institution_id"),
            metadata.get("institution_name"),
            plaid_item_id,
            accounts_data["accounts"],
        )
    except (SupabaseNotConfiguredError, SupabaseReadError) as error:
        pending_item_id = _revoke_or_quarantine_plaid_item(
            user.user_id,
            plaid_item_id,
            access_token,
            PLAID_ENV,
            metadata,
        )
        if pending_item_id:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": (
                        "The connection could not be checked for duplicates "
                        "and Plaid could not revoke it. Disconnect the "
                        "quarantined connection before retrying."
                    ),
                    "item_id": pending_item_id,
                },
            )
        raise HTTPException(
            status_code=503,
            detail="Existing connected accounts could not be checked for duplicates.",
        ) from error

    if duplicate:
        existing_item = duplicate.get("plaid_items") or {}
        existing_item_id = duplicate.get("item_id")
        pending_item_id = _revoke_or_quarantine_plaid_item(
            user.user_id,
            plaid_item_id,
            access_token,
            PLAID_ENV,
            metadata,
        )
        if pending_item_id:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": (
                        "A duplicate connection was detected, but Plaid could "
                        "not revoke it. Disconnect the quarantined connection "
                        "before retrying."
                    ),
                    "item_id": pending_item_id,
                    "existing_item_id": existing_item_id,
                    "institution_name": (
                        metadata.get("institution_name")
                        or existing_item.get("institution_name")
                    ),
                },
            )
        return _duplicate_response(
            metadata.get("institution_name")
            or existing_item.get("institution_name"),
            existing_item_id,
        )

    try:
        item_id = store_plaid_item(
            user.user_id,
            plaid_item_id,
            access_token,
            PLAID_ENV,
            metadata.get("institution_id"),
            metadata.get("institution_name"),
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
            accounts_data,
        )
    except (SupabaseNotConfiguredError, SupabaseWriteError) as error:
        revoked = _cleanup_failed_connection(
            user.user_id,
            item_id,
            plaid_item_id,
            access_token,
            PLAID_ENV,
            metadata,
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "The Plaid item accounts could not be synchronized. "
                + (
                    "The item was revoked."
                    if revoked
                    else "The item is quarantined; disconnect it before retrying."
                )
            ),
        ) from error

    return {
        "item_id": item_id,
        "status": "active",
    }


@app.get("/plaid-items")
def plaid_items(user: AuthenticatedUser = Depends(get_current_user)):
    try:
        items = list_plaid_items(user.user_id)
        for item in items:
            item["can_archive_locally"] = (
                item.get("status") == "reauth_required"
                and not plaid_item_has_secret(user.user_id, item["id"])
            )
            if (
                item.get("status") == "active"
                and (
                    not item.get("institution_id")
                    or not item.get("institution_name")
                )
            ):
                stored_item = _get_user_plaid_item(
                    user.user_id,
                    item["id"],
                )
                try:
                    metadata = _call_plaid(
                        get_item_metadata,
                        stored_item["access_token"],
                        stored_item["environment"],
                    )
                except ApiException as error:
                    raise HTTPException(
                        status_code=502,
                        detail="Plaid could not retrieve institution details.",
                    ) from error
                if (
                    metadata.get("institution_id")
                    or metadata.get("institution_name")
                ):
                    update_plaid_item_metadata(
                        user.user_id,
                        item["id"],
                        metadata.get("institution_id"),
                        metadata.get("institution_name"),
                    )
                    item.update(metadata)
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

    logos = {}
    for item in items:
        key = (item.get("institution_id"), item["environment"])
        if not key[0] or key in logos:
            continue
        try:
            logos[key] = get_institution_logo(*key)
        except (
            ApiException,
            PlaidEnvironmentNotConfiguredError,
            Urllib3Error,
            TimeoutError,
        ) as error:
            logger.warning("Institution logo unavailable (%s).", type(error).__name__)
            logos[key] = None

    return [
        {
            "item_id": item["id"],
            "institution_id": item.get("institution_id"),
            "institution_name": item.get("institution_name"),
            "status": item["status"],
            "environment": item["environment"],
            "account_count": item.get("account_count", 0),
            "accounts": item.get("accounts", []),
            "can_archive_locally": item["can_archive_locally"],
            "institution_logo": logos.get(
                (item.get("institution_id"), item["environment"])
            ),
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

    try:
        pending_batch_id = find_pending_supabase_recovery(
            user,
            item["id"],
            item["environment"],
        )
        if pending_batch_id:
            apply_supabase_recovery(
                user,
                item["id"],
                item["environment"],
                pending_batch_id,
            )
            item = _get_user_plaid_item(user.user_id, item["id"])

        data = collect_transaction_updates(
            get_transactions,
            item["access_token"],
            item["environment"],
            item.get("sync_cursor"),
        )
    except ApiException as error:
        try:
            plaid_error = json.loads(error.body or b"{}")
        except (json.JSONDecodeError, TypeError):
            plaid_error = {}
        if plaid_error.get("error_code") == "ITEM_LOGIN_REQUIRED":
            try:
                mark_plaid_item_reauth_required(user.user_id, item["id"])
            except (PlaidItemStoreError, SupabaseNotConfiguredError) as store_error:
                raise HTTPException(
                    status_code=503,
                    detail="Plaid requires you to reconnect, but the item status could not be updated.",
                ) from store_error
            raise HTTPException(
                status_code=409,
                detail="Your bank requires reconnection. Use the Reconnect button.",
            ) from error
        raise HTTPException(
            status_code=502,
            detail="Plaid transaction sync failed.",
        ) from error
    except InvalidSyncPageError as error:
        raise HTTPException(
            status_code=502,
            detail="Plaid returned an invalid transaction update.",
        ) from error
    except PlaidEnvironmentNotConfiguredError as error:
        raise HTTPException(
            status_code=503,
            detail="Plaid is not configured for the requested environment.",
        ) from error
    except (PlaidItemStoreError, SupabaseNotConfiguredError, SupabaseWriteError) as error:
        raise HTTPException(
            status_code=503,
            detail="The pending Plaid synchronization could not be recovered or fetched.",
        ) from error

    transactions = [
        {
            "merchant": transaction.get("merchant_name"),
            "amount": transaction.get("amount"),
            "date": transaction.get("date"),
        }
        for transaction in data["added"]
    ]
    if not data["next_cursor"] and not any(
        data[kind] for kind in ("added", "modified", "removed")
    ):
        return transactions

    try:
        _ensure_supabase_item_accounts(
            user.user_id,
            item["id"],
            item["access_token"],
            item["environment"],
        )
        batch_id = str(uuid4())
        state = prepare_supabase_recovery(
            user,
            item["id"],
            item["environment"],
            batch_id,
            item.get("sync_cursor"),
            data,
        )
        if state == "prepared":
            apply_supabase_recovery(
                user,
                item["id"],
                item["environment"],
                batch_id,
            )
    except ApiException as error:
        raise HTTPException(
            status_code=502,
            detail="Plaid account synchronization failed.",
        ) from error
    except (SupabaseNotConfiguredError, SupabaseWriteError) as error:
        raise HTTPException(
            status_code=503,
            detail="The Plaid transaction batch could not be committed.",
        ) from error

    return transactions


@app.post("/plaid-items/{item_id}/sync")
def sync_plaid_item(
    item_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    imported = simple_transactions(item_id=item_id, user=user)
    return {
        "imported_count": len(imported),
        "transactions": imported,
    }


@app.post("/plaid-items/{item_id}/register-webhook")
def register_item_webhook(
    item_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Register or update webhook URL for an existing Plaid Item."""
    if not PLAID_WEBHOOK_URL:
        raise HTTPException(
            status_code=503,
            detail="Webhook URL is not configured on this server.",
        )
    
    item = _get_user_plaid_item(
        user.user_id,
        item_id,
        allowed_statuses=("active",),
    )
    
    # Validate that the Item's environment matches the server's configured PLAID_ENV
    # Webhooks must be registered for Items in the same environment where they will
    # receive events. Mismatches prevent webhook delivery failures.
    item_environment = item.get("environment", "").lower()
    server_environment = PLAID_ENV.lower()
    
    if item_environment != server_environment:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Item environment '{item_environment}' does not match "
                f"server environment '{server_environment}'. "
                f"Webhook registration requires matching environments."
            ),
        )
    
    try:
        result = _call_plaid(
            item_webhook_update,
            item["access_token"],
            PLAID_WEBHOOK_URL,
            item["environment"],
        )
        return {
            "item_id": item_id,
            "status": "webhook_registered",
            "webhook": result.get("item", {}).get("webhook"),
        }
    except (ApiException, Urllib3ConnectionError, Urllib3TimeoutError, Urllib3MaxRetryError, Urllib3Error) as error:
        # All transport-level failures wrapped by Plaid SDK or urllib3
        raise HTTPException(
            status_code=502,
            detail="Plaid could not register the webhook for this Item.",
        ) from error


@app.delete("/plaid-items/{item_id}")
def disconnect_plaid_item(
    item_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    item = _get_user_plaid_item(
        user.user_id,
        item_id,
        allowed_statuses=("active", "reauth_required", "duplicate_cleanup_required"),
    )
    try:
        _call_plaid(
            remove_item,
            item["access_token"],
            item["environment"],
        )
    except ApiException as error:
        raise HTTPException(
            status_code=502,
            detail="Plaid could not disconnect this institution.",
        ) from error

    try:
        finalize_plaid_item_disconnect(user.user_id, item_id)
    except (PlaidItemStoreError, SupabaseNotConfiguredError) as error:
        raise HTTPException(
            status_code=503,
            detail=(
                "Plaid disconnected the institution, but local history could "
                "not be updated. Retry disconnect or contact support."
            ),
        ) from error
    return {"item_id": item_id, "status": "disconnected"}


@app.post("/plaid-items/{item_id}/archive-local")
def archive_plaid_item_locally(
    item_id: UUID,
    confirmation: LocalArchiveConfirmation,
    user: AuthenticatedUser = Depends(get_current_user),
):
    if not confirmation.confirm_local_only:
        raise HTTPException(
            status_code=400,
            detail="Confirm that this is a local-only archive.",
        )
    try:
        result = archive_plaid_item_without_secret(user.user_id, str(item_id))
    except (PlaidItemStoreError, SupabaseNotConfiguredError) as error:
        raise HTTPException(
            status_code=503,
            detail="The item could not be archived locally.",
        ) from error

    if result == "not_found":
        raise HTTPException(status_code=404, detail="Plaid Item was not found.")
    if result in {"token_present", "not_eligible"}:
        raise HTTPException(
            status_code=409,
            detail="This item is not eligible for local-only archive.",
        )
    if result not in {"archived", "already_archived"}:
        raise HTTPException(
            status_code=503,
            detail="The item could not be archived locally.",
        )
    return {
        "item_id": str(item_id),
        "status": "archived_local_only",
        "already_archived": result == "already_archived",
        "plaid_revocation_verified": False,
    }


@app.post("/plaid-items/{item_id}/reconnect-link-token")
def reconnect_link_token(
    item_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    item = _get_user_plaid_item(
        user.user_id,
        item_id,
        allowed_statuses=("active", "reauth_required"),
    )
    try:
        return _call_plaid(
            create_update_link_token,
            user.user_id,
            item["access_token"],
            item["environment"],
            PLAID_WEBHOOK_URL,
        )
    except ApiException as error:
        raise HTTPException(
            status_code=502,
            detail="Plaid could not start the institution reconnection flow.",
        ) from error


@app.post("/plaid-items/{item_id}/reconnect-complete")
def reconnect_complete(
    item_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    item = _get_user_plaid_item(
        user.user_id,
        item_id,
        allowed_statuses=("reauth_required",),
    )
    try:
        mark_plaid_item_reconnected(user.user_id, item_id)
    except (PlaidItemStoreError, SupabaseNotConfiguredError) as error:
        raise HTTPException(
            status_code=503,
            detail="The reconnected institution status could not be updated.",
        ) from error
    
    # Register webhook if one is configured and the Item environment matches the server
    if PLAID_WEBHOOK_URL:
        item_environment = item.get("environment", "").lower()
        server_environment = PLAID_ENV.lower()
        
        if item_environment == server_environment:
            try:
                _call_plaid(
                    item_webhook_update,
                    item["access_token"],
                    PLAID_WEBHOOK_URL,
                    item["environment"],
                )
            except (ApiException, Urllib3ConnectionError, Urllib3TimeoutError, Urllib3MaxRetryError, Urllib3Error) as error:
                # All transport-level failures wrapped by Plaid SDK or urllib3
                # Log with generic message and don't block the reconnection
                logger.warning(
                    f"Could not register webhook for Item {item_id}: {type(error).__name__}"
                )
    
    imported = simple_transactions(item_id=item_id, user=user)
    return {
        "imported_count": len(imported),
    }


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

    for row in results:
        # Handle variable row length depending on PLAID_SYNC_REVISIONS_ENABLED
        if PLAID_SYNC_REVISIONS_ENABLED:
            transaction_id, item_id, merchant, amount, date, plaid_category, custom_category, plaid_primary, plaid_detailed, revision = row
        else:
            transaction_id, item_id, merchant, amount, date, plaid_category, custom_category, plaid_primary, plaid_detailed = row

        result = {
            "id": transaction_id,
            "item_id": item_id,
            "merchant": merchant,
            "amount": amount,
            "date": date,
            "plaid_category": plaid_category,
            "custom_category": custom_category,
            "category": custom_category or plaid_category,
            "plaid_primary_category": plaid_primary,
            "plaid_detailed_category": plaid_detailed,
        }
        if PLAID_SYNC_REVISIONS_ENABLED:
            if not isinstance(revision, int) or revision < 0:
                raise HTTPException(status_code=503, detail="Category revision is unavailable.")
            result["category_revision"] = revision
        data.append(result)

    return data


@app.get("/monthly-transactions")
def monthly_transactions(
    month: str,
    user: AuthenticatedUser = Depends(get_dashboard_user),
):
    rows = _read_dashboard_data(get_monthly_transactions, user, month)
    account_details = {}
    if any(
        row.get("account_id")
        and (
            not row.get("account_name")
            or not row.get("account_type")
            or not row.get("account_subtype")
        )
        for row in rows
    ):
        try:
            items = list_plaid_items(user.user_id)
        except (PlaidItemStoreError, SupabaseNotConfiguredError) as error:
            raise HTTPException(
                status_code=503,
                detail="Account details are currently unavailable.",
            ) from error
        for item in items:
            for account in item.get("accounts") or []:
                account_id = account.get("plaid_account_id")
                if account_id:
                    account_details[(item.get("id"), account_id)] = account

    transactions = []
    for row in rows:
        details = account_details.get((row.get("item_id"), row.get("account_id")), {})
        transaction = {
            **row,
            "account_name": (
                row.get("account_name")
                or details.get("official_name")
                or details.get("name")
            ),
            "account_type": row.get("account_type") or details.get("type"),
            "account_subtype": row.get("account_subtype") or details.get("subtype"),
        }
        transaction["classification_preview"] = (
            build_transaction_classification_preview(transaction)
        )
        transactions.append(transaction)
    return transactions


@app.get("/transaction-categories")
def transaction_categories(
    user: AuthenticatedUser = Depends(get_dashboard_user),
):
    """
    Returns all valid category options and their grouping:
    - Primary categories (e.g., FOOD_AND_DRINK)
    - Plaid detailed categories (e.g., FOOD_AND_DRINK_FAST_FOOD)
    - The mapping of detailed categories to their primary categories
    - Predefined OlliDash custom categories organized by group

    User-defined hierarchical categories (e.g., "Family > Child Support")
    are also valid but not listed here.
    """
    # Combine primary categories and all detailed categories
    all_categories = set(TRANSACTION_CATEGORIES)
    all_categories.update(_ALL_PLAID_DETAILED_CATEGORIES)

    return {
        "categories": sorted(list(all_categories)),
        "detailedByPrimary": PLAID_DETAILED_CATEGORIES_BY_PRIMARY,
        "customCategoriesByGroup": PREDEFINED_CUSTOM_CATEGORIES,
    }


def _revision_category_edit(user, transaction_id, item_id, category, expected_revision, operation_id):
    if not PLAID_SYNC_TOMBSTONES_ENABLED or DASHBOARD_PLAID_ENV not in {
        "sandbox", "development", "production"
    }:
        raise HTTPException(status_code=503, detail="Revision coordination is not fully configured.")
    if expected_revision is None or expected_revision < 0 or operation_id is None:
        raise HTTPException(status_code=422, detail="A category revision and operation ID are required.")
    if DASHBOARD_DATA_SOURCE not in {"sqlite", "supabase"}:
        raise HTTPException(status_code=503, detail="The dashboard data source is invalid.")
    try:
        revision = compare_and_set_supabase_category(
            user.access_token, str(operation_id), item_id, DASHBOARD_PLAID_ENV,
            transaction_id, expected_revision, category,
        )
        if DASHBOARD_DATA_SOURCE == "sqlite":
            reconcile_sqlite(user, DASHBOARD_PLAID_ENV)
        return revision
    except SupabaseCategoryConflictError as error:
        raise HTTPException(status_code=409, detail="The category changed; refresh and retry.") from error
    except (SupabaseNotConfiguredError, SupabaseWriteError, ReplicationError) as error:
        raise HTTPException(
            status_code=503, detail="The category edit or replication requires recovery."
        ) from error


@app.patch("/transactions/{transaction_id}/category")
async def set_transaction_category(
    transaction_id: str,
    request: Request,
    item_id: str,
    user: AuthenticatedUser = Depends(get_dashboard_user),
    expected_revision: Optional[int] = None,
    operation_id: Optional[UUID] = None,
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
    if not _is_valid_category(category):
        raise HTTPException(
            status_code=422,
            detail="Select a valid category: a primary category, Plaid detailed category, or user-defined category (format: 'Word > Word').",
        )

    if PLAID_SYNC_REVISIONS_ENABLED:
        revision = _revision_category_edit(
            user, transaction_id, item_id, category, expected_revision, operation_id
        )
        return {
            "transaction_id": transaction_id, "category": category,
            "custom_category": category, "category_revision": revision,
        }

    if DASHBOARD_DATA_SOURCE == "sqlite":
        if DASHBOARD_PLAID_ENV not in {"sandbox", "development", "production"}:
            raise HTTPException(
                status_code=503,
                detail="The dashboard environment is not supported.",
            )
        try:
            updated = update_transaction_category(
                transaction_id,
                item_id,
                category,
                environment=DASHBOARD_PLAID_ENV,
            )
        except ReplicaStaleError as error:
            raise HTTPException(
                status_code=503, detail="SQLite replication requires recovery."
            ) from error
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
    expected_revision: Optional[int] = None,
    operation_id: Optional[UUID] = None,
):
    if PLAID_SYNC_REVISIONS_ENABLED:
        revision = _revision_category_edit(
            user, transaction_id, item_id, None, expected_revision, operation_id
        )
        return {
            "transaction_id": transaction_id, "category": None,
            "custom_category": None, "category_revision": revision,
        }
    if DASHBOARD_DATA_SOURCE == "sqlite":
        if DASHBOARD_PLAID_ENV not in {"sandbox", "development", "production"}:
            raise HTTPException(
                status_code=503,
                detail="The dashboard environment is not supported.",
            )
        try:
            updated = reset_transaction_category(
                transaction_id,
                item_id,
                environment=DASHBOARD_PLAID_ENV,
            )
        except ReplicaStaleError as error:
            raise HTTPException(
                status_code=503, detail="SQLite replication requires recovery."
            ) from error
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


@app.patch("/transactions/{transaction_id}/type")
async def set_transaction_type(
    transaction_id: str,
    request: Request,
    item_id: str,
    user: AuthenticatedUser = Depends(get_dashboard_user),
    expected_revision: Optional[int] = None,
    operation_id: Optional[UUID] = None,
):
    """
    Override the auto-detected transaction type.
    Allowed types: Expense, Income, Transfer, Payment, Refund
    """
    try:
        data = await request.json()
    except ValueError as error:
        raise HTTPException(
            status_code=422,
            detail="A transaction type selection is required.",
        ) from error

    if not isinstance(data, dict):
        raise HTTPException(
            status_code=422,
            detail="A transaction type selection is required.",
        )

    transaction_type = data.get("type")
    allowed_types = ["Expense", "Income", "Transfer", "Payment", "Refund"]
    if transaction_type not in allowed_types:
        raise HTTPException(
            status_code=422,
            detail=f"Select a type from: {', '.join(allowed_types)}",
        )

    if PLAID_SYNC_REVISIONS_ENABLED:
        raise HTTPException(
            status_code=503,
            detail="Transaction type edits are not yet supported with revision checking.",
        )

    if DASHBOARD_DATA_SOURCE == "sqlite":
        if DASHBOARD_PLAID_ENV not in {"sandbox", "development", "production"}:
            raise HTTPException(
                status_code=503,
                detail="The dashboard environment is not supported.",
            )
        try:
            updated = update_transaction_type(
                transaction_id,
                item_id,
                transaction_type,
                environment=DASHBOARD_PLAID_ENV,
            )
        except ReplicaStaleError as error:
            raise HTTPException(
                status_code=503, detail="SQLite replication requires recovery."
            ) from error
    elif DASHBOARD_DATA_SOURCE == "supabase":
        try:
            updated = update_supabase_transaction_type(
                user.user_id,
                user.access_token,
                transaction_id,
                item_id,
                transaction_type,
            )
        except (SupabaseNotConfiguredError, SupabaseWriteError) as error:
            raise HTTPException(
                status_code=503,
                detail="The transaction type could not be updated.",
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
        "type": transaction_type,
        "custom_type": transaction_type,
    }


@app.delete("/transactions/{transaction_id}/type")
def reset_transaction_type_override(
    transaction_id: str,
    item_id: str,
    user: AuthenticatedUser = Depends(get_dashboard_user),
):
    """
    Reset transaction type to auto-detected.
    """
    if PLAID_SYNC_REVISIONS_ENABLED:
        raise HTTPException(
            status_code=503,
            detail="Transaction type edits are not yet supported with revision checking.",
        )

    if DASHBOARD_DATA_SOURCE == "sqlite":
        if DASHBOARD_PLAID_ENV not in {"sandbox", "development", "production"}:
            raise HTTPException(
                status_code=503,
                detail="The dashboard environment is not supported.",
            )
        try:
            updated = reset_transaction_type(
                transaction_id,
                item_id,
                environment=DASHBOARD_PLAID_ENV,
            )
        except ReplicaStaleError as error:
            raise HTTPException(
                status_code=503, detail="SQLite replication requires recovery."
            ) from error
    elif DASHBOARD_DATA_SOURCE == "supabase":
        try:
            updated = reset_supabase_transaction_type(
                user.user_id,
                user.access_token,
                transaction_id,
                item_id,
            )
        except (SupabaseNotConfiguredError, SupabaseWriteError) as error:
            raise HTTPException(
                status_code=503,
                detail="The transaction type could not be reset.",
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
        "type": None,
        "custom_type": None,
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


@app.post("/webhook/plaid")
async def handle_plaid_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
):
    """
    Receive and verify Plaid webhook notifications.

    Recognized webhook types and codes:
    - webhook_type: TRANSACTIONS
      webhook_code: SYNC_UPDATES_AVAILABLE

    This endpoint:
    1. Reads the raw request body
    2. Extracts the JWT from the Plaid-Verification header
    3. Retrieves or fetches Plaid's public verification key
    4. Verifies the JWT signature using the public key
    5. Validates the body hash
    6. Dispatches to webhook sync coordinator (Phase 2C)
    7. Returns a 202 Accepted response immediately

    Phase 2C: Background Synchronization
    After webhook verification and Item validation:
    - If PLAID_WEBHOOK_AUTO_SYNC_ENABLED=true, schedules background sync
    - Uses FastAPI BackgroundTasks (in-process, not durable)
    - Returns 202 immediately (sync runs asynchronously)
    - Logs all sync activity and errors
    
    IMPORTANT LIMITATIONS (Phase 2C):
    - BackgroundTasks runs in-process only
    - Tasks are lost if app crashes/restarts
    - In-memory locks not safe for multiple workers
    - Phase 2D will add durable queue for production

    Request headers:
        Plaid-Verification: JWT token for verification

    Response:
        202 Accepted: Webhook received and verified
        400 Bad Request: Malformed webhook or missing header
        401 Unauthorized: Invalid or missing signature
        503 Service Unavailable: Verification keys unavailable

    Webhook payload example:
    {
        "webhook_code": "SYNC_UPDATES_AVAILABLE",
        "webhook_type": "TRANSACTIONS",
        "item_id": "abc123def456",
        "environment": "sandbox",
        "new_transactions": 1,
        "timestamp": "2027-01-01T00:00:00.000Z"
    }
    """
    from app.settings import PLAID_WEBHOOK_AUTO_SYNC_ENABLED
    
    # Get raw request body
    raw_body = await request.body()

    # Get verification header (REQUIRED)
    verification_header = request.headers.get("Plaid-Verification")
    if not verification_header:
        logger.warning("Webhook missing Plaid-Verification header")
        raise HTTPException(
            status_code=400,
            detail="Missing Plaid-Verification header"
        )

    # In Phase 2B, we use empty verification_keys and rely on auto_fetch_keys=True
    # to retrieve keys from Plaid on demand. The keys are cached after retrieval.
    # This allows the webhook receiver to work without pre-populated keys.
    verification_keys = {}

    # Use the trusted server configuration for Plaid environment.
    # This ensures webhook verification uses the correct public keys for signature validation.
    webhook_environment = PLAID_ENV

    try:
        payload = verify_webhook_signature(
            raw_body,
            verification_header,
            verification_keys,
            environment=webhook_environment,
            auto_fetch_keys=True,
        )

        logger.info(
            "Plaid webhook received and verified",
            extra={
                "webhook_code": payload.get("webhook_code"),
                "webhook_type": payload.get("webhook_type"),
                "item_id": payload.get("item_id"),
            }
        )

        # Phase 2B: Dispatch webhook to transaction sync system
        try:
            dispatch_result = dispatch_sync_updates_available(
                payload,
                verified_environment=webhook_environment,
            )
            
            logger.info(
                "Webhook dispatched to sync system",
                extra={
                    "dispatch_status": dispatch_result.get("status"),
                    "item_id": dispatch_result.get("item_id"),
                    "user_id": dispatch_result.get("user_id"),
                    "reason": dispatch_result.get("reason", ""),
                }
            )
            
            # Phase 2C: Schedule background sync if dispatch was successful
            if dispatch_result.get("status") == "prepared" and PLAID_WEBHOOK_AUTO_SYNC_ENABLED:
                logger.info(
                    "Scheduling background sync",
                    extra={
                        "user_id": dispatch_result.get("user_id"),
                        "item_id": dispatch_result.get("item_id"),
                        "environment": dispatch_result.get("environment"),
                    }
                )
                # Schedule the background sync task
                # IMPORTANT: This runs in-process and is lost on app restart (Phase 2C limitation)
                background_tasks.add_task(
                    execute_background_sync,
                    user_id=dispatch_result.get("user_id"),
                    item_id=dispatch_result.get("item_id"),
                    environment=dispatch_result.get("environment"),
                    webhook_payload=payload,
                )
            elif dispatch_result.get("status") == "prepared" and not PLAID_WEBHOOK_AUTO_SYNC_ENABLED:
                logger.debug(
                    "Background sync disabled (feature flag)",
                    extra={
                        "user_id": dispatch_result.get("user_id"),
                        "item_id": dispatch_result.get("item_id"),
                    }
                )
                
        except (UserNotFoundError, ItemNotFoundError) as e:
            # Item owner not found or Item not available
            # This is not an error at this endpoint level—just log and acknowledge
            logger.warning(
                "Webhook dispatch failed: Item or user not found",
                extra={
                    "error": str(e),
                    "item_id": payload.get("item_id"),
                }
            )
        except SyncNotPreparedError as e:
            # Sync could not be prepared (token unavailable, etc.)
            # Still acknowledge the webhook
            logger.warning(
                "Webhook dispatch failed: Sync not prepared",
                extra={
                    "error": str(e),
                    "item_id": payload.get("item_id"),
                }
            )
        except WebhookDispatchError as e:
            # Generic dispatch error
            logger.error(
                "Webhook dispatch error",
                extra={
                    "error": str(e),
                    "item_id": payload.get("item_id"),
                }
            )

        return JSONResponse(
            status_code=202,
            content={"status": "received", "webhook_code": payload.get("webhook_code")}
        )

    except WebhookSignatureInvalidError as e:
        logger.warning(
            "Webhook signature verification failed",
            extra={"error": str(e)}
        )
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing webhook signature"
        )

    except WebhookBodyHashMismatchError as e:
        logger.warning(
            "Webhook body hash mismatch",
            extra={"error": str(e)}
        )
        raise HTTPException(
            status_code=400,
            detail="Webhook body hash mismatch"
        )

    except WebhookExpiredError as e:
        logger.warning(
            "Webhook JWT expired",
            extra={"error": str(e)}
        )
        raise HTTPException(
            status_code=401,
            detail="Webhook signature has expired"
        )

    except WebhookVerificationError as e:
        logger.error(
            "Webhook verification failed",
            extra={"error": str(e)}
        )
        raise HTTPException(
            status_code=503,
            detail="Webhook verification failed"
        )

    except Exception as e:
        logger.error(
            "Unexpected error during webhook processing",
            extra={"error": str(e), "error_type": type(e).__name__}
        )
        raise HTTPException(
            status_code=500,
            detail="Unexpected error processing webhook"
        )
