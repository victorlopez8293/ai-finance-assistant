import json

from plaid.exceptions import ApiException


_MUTATION_ERROR = "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"
_MAX_MUTATION_RETRIES = 2


class InvalidSyncPageError(ValueError):
    pass


def _is_pagination_mutation(error):
    try:
        body = json.loads(error.body or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(body, dict) and body.get("error_code") == _MUTATION_ERROR


def collect_transaction_updates(fetch_page, access_token, environment, cursor=None):
    """Fetch a complete update without changing storage or persisting its cursor."""
    if cursor is not None and not isinstance(cursor, str):
        raise ValueError("The sync cursor must be a string or None.")

    for attempt in range(_MAX_MUTATION_RETRIES + 1):
        current_cursor = cursor
        seen_cursors = {cursor} if cursor else set()
        updates = {"added": [], "modified": [], "removed": []}

        while True:
            try:
                page = fetch_page(access_token, environment, cursor=current_cursor)
            except ApiException as error:
                if _is_pagination_mutation(error) and attempt < _MAX_MUTATION_RETRIES:
                    break
                raise

            if not isinstance(page, dict):
                raise InvalidSyncPageError("Plaid returned an invalid sync page.")
            has_more = page.get("has_more")
            next_cursor = page.get("next_cursor")
            if not isinstance(has_more, bool) or not isinstance(next_cursor, str):
                raise InvalidSyncPageError("Plaid returned invalid sync pagination.")
            for kind in updates:
                entries = page.get(kind)
                if not isinstance(entries, list) or any(
                    not isinstance(entry, dict)
                    or not isinstance(entry.get("transaction_id"), str)
                    or not entry["transaction_id"]
                    or (
                        kind != "removed"
                        and (
                            not isinstance(entry.get("account_id"), str)
                            or not entry["account_id"]
                        )
                    )
                    for entry in entries
                ):
                    raise InvalidSyncPageError("Plaid returned invalid transaction updates.")
                updates[kind].extend(entries)

            if not next_cursor and (
                has_more or current_cursor or any(updates.values())
            ):
                raise InvalidSyncPageError("Plaid returned an invalid sync cursor.")
            if not has_more:
                return {**updates, "next_cursor": next_cursor}
            if next_cursor in seen_cursors:
                raise InvalidSyncPageError("Plaid returned a repeated sync cursor.")
            seen_cursors.add(next_cursor)
            current_cursor = next_cursor


def plan_pending_category_transfers(
    updates, existing_transactions, *, user_id, item_id, environment
):
    """Propose transfers using Plaid account IDs; revalidate during commit."""
    if not all(isinstance(value, str) and value for value in (user_id, item_id, environment)):
        raise ValueError("A user, item, and environment are required.")

    existing = {}
    for row in existing_transactions:
        if (
            row.get("user_id") != user_id
            or row.get("item_id") != item_id
            or row.get("environment") != environment
        ):
            continue
        transaction_id = row["transaction_id"]
        if transaction_id in existing:
            raise ValueError("Duplicate stored transaction identity.")
        existing[transaction_id] = row

    removed_ids = {row["transaction_id"] for row in updates["removed"]}
    transfers = []
    linked_pending_ids = set()
    linked_posted_ids = set()
    for posted in updates["added"]:
        posted_id = posted["transaction_id"]
        pending_id = posted.get("pending_transaction_id")
        if (
            not pending_id
            or pending_id == posted_id
            or pending_id not in removed_ids
            or posted.get("pending") is not False
        ):
            continue
        if pending_id in linked_pending_ids or posted_id in linked_posted_ids:
            raise ValueError("Ambiguous pending-to-posted transaction identity.")
        linked_pending_ids.add(pending_id)
        linked_posted_ids.add(posted_id)
        pending = existing.get(pending_id)
        destination = existing.get(posted_id)
        if (
            not pending
            or pending.get("pending") is not True
            or not pending.get("account_id")
            or pending.get("account_id") != posted.get("account_id")
            or not pending.get("custom_category")
            or destination is not None
        ):
            continue
        transfers.append({
            "transaction_id": posted_id,
            "pending_transaction_id": pending_id,
            "account_id": posted["account_id"],
            "custom_category": pending["custom_category"],
        })
    return transfers
