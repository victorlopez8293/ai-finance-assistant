BEGIN;

CREATE TABLE public.plaid_sync_pending_batches (
    batch_id uuid PRIMARY KEY,
    user_id uuid NOT NULL,
    item_id uuid NOT NULL,
    environment text NOT NULL CHECK (environment IN ('sandbox', 'development', 'production')),
    expected_cursor text,
    next_cursor text NOT NULL,
    added jsonb NOT NULL,
    modified jsonb NOT NULL,
    removed jsonb NOT NULL,
    state text NOT NULL CHECK (state IN ('prepared', 'applied')),
    FOREIGN KEY (item_id, user_id)
        REFERENCES public.plaid_items (id, user_id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX plaid_sync_one_prepared_batch_per_item
    ON public.plaid_sync_pending_batches (item_id)
    WHERE state = 'prepared';
ALTER TABLE public.plaid_sync_pending_batches ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.plaid_sync_pending_batches FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON public.plaid_sync_pending_batches TO service_role;

CREATE FUNCTION public.prepare_plaid_sync_recovery(
    p_batch_id uuid, p_user_id uuid, p_item_id uuid, p_environment text,
    p_expected_cursor text, p_next_cursor text, p_added jsonb, p_modified jsonb, p_removed jsonb
)
RETURNS text
LANGUAGE plpgsql
SET search_path = ''
AS $function$
DECLARE
    stored_cursor text;
    existing public.plaid_sync_pending_batches%ROWTYPE;
BEGIN
    IF p_batch_id IS NULL OR p_user_id IS NULL OR p_item_id IS NULL OR
       p_environment IS NULL OR p_environment NOT IN ('sandbox', 'development', 'production') OR
       p_next_cursor IS NULL OR p_next_cursor = '' OR
       pg_catalog.jsonb_typeof(p_added) IS DISTINCT FROM 'array' OR
       pg_catalog.jsonb_typeof(p_modified) IS DISTINCT FROM 'array' OR
       pg_catalog.jsonb_typeof(p_removed) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'Invalid sync recovery batch';
    END IF;
    SELECT sync_cursor INTO stored_cursor FROM public.plaid_items
    WHERE id = p_item_id AND user_id = p_user_id AND environment = p_environment
      AND status = 'active'
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Plaid Item not found or not active';
    END IF;
    SELECT * INTO existing FROM public.plaid_sync_pending_batches WHERE batch_id = p_batch_id;
    IF FOUND THEN
        IF (existing.user_id, existing.item_id, existing.environment, existing.expected_cursor,
            existing.next_cursor, existing.added, existing.modified, existing.removed)
           IS DISTINCT FROM
           (p_user_id, p_item_id, p_environment, p_expected_cursor,
            p_next_cursor, p_added, p_modified, p_removed) THEN
            RAISE EXCEPTION 'Sync recovery batch ID conflict';
        END IF;
        RETURN existing.state;
    END IF;
    IF stored_cursor IS DISTINCT FROM p_expected_cursor THEN
        RAISE EXCEPTION 'Plaid sync cursor conflict' USING ERRCODE = '40001';
    END IF;
    INSERT INTO public.plaid_sync_pending_batches (
        batch_id, user_id, item_id, environment, expected_cursor, next_cursor,
        added, modified, removed, state
    ) VALUES (
        p_batch_id, p_user_id, p_item_id, p_environment, p_expected_cursor, p_next_cursor,
        p_added, p_modified, p_removed, 'prepared'
    );
    RETURN 'prepared';
END;
$function$;
REVOKE ALL ON FUNCTION public.prepare_plaid_sync_recovery(uuid, uuid, uuid, text, text, text, jsonb, jsonb, jsonb)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.prepare_plaid_sync_recovery(uuid, uuid, uuid, text, text, text, jsonb, jsonb, jsonb)
    TO service_role;

CREATE FUNCTION public.apply_plaid_sync_recovery(
    p_batch_id uuid, p_user_id uuid, p_item_id uuid, p_environment text
)
RETURNS text
LANGUAGE plpgsql
SET search_path = ''
AS $function$
DECLARE
    batch public.plaid_sync_pending_batches%ROWTYPE;
BEGIN
    PERFORM 1 FROM public.plaid_items
    WHERE id = p_item_id AND user_id = p_user_id AND environment = p_environment
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Plaid Item not found';
    END IF;
    SELECT * INTO batch FROM public.plaid_sync_pending_batches
    WHERE batch_id = p_batch_id AND user_id = p_user_id
      AND item_id = p_item_id AND environment = p_environment
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Sync recovery batch not found';
    END IF;
    IF batch.state = 'applied' THEN
        RETURN 'applied';
    END IF;
    PERFORM public.apply_plaid_sync_batch(
        batch.batch_id, batch.user_id, batch.item_id, batch.environment,
        batch.expected_cursor, batch.next_cursor, batch.added, batch.modified, batch.removed
    );
    UPDATE public.plaid_sync_pending_batches SET state = 'applied'
    WHERE batch_id = batch.batch_id;
    RETURN 'applied';
END;
$function$;
REVOKE ALL ON FUNCTION public.apply_plaid_sync_recovery(uuid, uuid, uuid, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.apply_plaid_sync_recovery(uuid, uuid, uuid, text) TO service_role;

COMMIT;
