BEGIN;

CREATE FUNCTION public.archive_plaid_item_without_secret(
    p_user_id uuid,
    p_item_id uuid
)
RETURNS text
LANGUAGE plpgsql
SET search_path = ''
AS $function$
DECLARE
    item_status text;
BEGIN
    SELECT item.status
    INTO item_status
    FROM public.plaid_items AS item
    WHERE item.id = p_item_id
      AND item.user_id = p_user_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN 'not_found';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM public.plaid_item_secrets AS secret
        WHERE secret.item_id = p_item_id
          AND secret.user_id = p_user_id
    ) THEN
        RETURN 'token_present';
    END IF;

    IF item_status = 'archived_local_only' THEN
        RETURN 'already_archived';
    END IF;

    IF item_status <> 'reauth_required' THEN
        RETURN 'not_eligible';
    END IF;

    UPDATE public.plaid_items
    SET status = 'archived_local_only',
        updated_at = pg_catalog.now()
    WHERE id = p_item_id
      AND user_id = p_user_id;

    UPDATE public.accounts
    SET is_active = false,
        updated_at = pg_catalog.now()
    WHERE item_id = p_item_id
      AND user_id = p_user_id;

    RETURN 'archived';
END;
$function$;

REVOKE ALL ON FUNCTION public.archive_plaid_item_without_secret(uuid, uuid)
    FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.archive_plaid_item_without_secret(uuid, uuid)
    TO service_role;

COMMIT;
