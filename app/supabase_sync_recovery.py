from uuid import UUID

from app.auth import AuthenticatedUser
from app.supabase_client import (
    SupabaseWriteError,
    _execute,
    get_supabase_client,
    normalize_transaction_batch,
)


def _scope(user, item_id, environment):
    if not isinstance(user, AuthenticatedUser) or not user.access_token:
        raise SupabaseWriteError("An authenticated sync owner is required.")
    try:
        owner = str(UUID(user.user_id))
        item = str(UUID(item_id))
    except (TypeError, ValueError, AttributeError) as error:
        raise SupabaseWriteError("A valid sync owner and Item are required.") from error
    if environment not in {"sandbox", "development", "production"}:
        raise SupabaseWriteError("A valid sync environment is required.")
    return owner, item


def _batch_id(batch_id):
    try:
        return str(UUID(batch_id))
    except (TypeError, ValueError, AttributeError) as error:
        raise SupabaseWriteError("A valid sync batch ID is required.") from error


def prepare_supabase_recovery(user, item_id, environment, batch_id, expected_cursor, batch):
    owner, item = _scope(user, item_id, environment)
    batch_id = _batch_id(batch_id)
    normalized = normalize_transaction_batch(batch)
    response = _execute(
        get_supabase_client().rpc("prepare_plaid_sync_recovery", {
            "p_batch_id": batch_id, "p_user_id": owner, "p_item_id": item,
            "p_environment": environment, "p_expected_cursor": expected_cursor,
            "p_next_cursor": normalized["next_cursor"], "p_added": normalized["added"],
            "p_modified": normalized["modified"], "p_removed": normalized["removed"],
        }),
        "sync recovery preparation",
    )
    if not isinstance(response.data, str) or response.data not in {"prepared", "applied"}:
        raise SupabaseWriteError("Supabase returned an invalid sync recovery state.")
    return response.data


def apply_supabase_recovery(user, item_id, environment, batch_id):
    owner, item = _scope(user, item_id, environment)
    response = _execute(
        get_supabase_client().rpc("apply_plaid_sync_recovery", {
            "p_batch_id": _batch_id(batch_id), "p_user_id": owner,
            "p_item_id": item, "p_environment": environment,
        }),
        "sync recovery application",
    )
    if response.data != "applied":
        raise SupabaseWriteError("Supabase returned an invalid sync recovery result.")


def find_pending_supabase_recovery(user, item_id, environment):
    owner, item = _scope(user, item_id, environment)
    response = _execute(
        get_supabase_client().table("plaid_sync_pending_batches")
        .select("batch_id").eq("user_id", owner).eq("item_id", item)
        .eq("environment", environment).eq("state", "prepared").limit(2),
        "pending sync recovery lookup",
    )
    if not isinstance(response.data, list) or len(response.data) > 1:
        raise SupabaseWriteError("Supabase returned invalid pending sync recovery data.")
    if not response.data:
        return None
    row = response.data[0]
    if not isinstance(row, dict):
        raise SupabaseWriteError("Supabase returned invalid pending sync recovery data.")
    return _batch_id(row.get("batch_id"))
