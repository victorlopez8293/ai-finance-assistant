BEGIN;

ALTER TABLE public.transactions
    ADD COLUMN plaid_removed boolean NOT NULL DEFAULT false;

DROP POLICY transactions_update_own_category ON public.transactions;
CREATE POLICY transactions_update_own_category
    ON public.transactions
    FOR UPDATE
    TO authenticated
    USING ((SELECT auth.uid()) = user_id AND NOT plaid_removed)
    WITH CHECK ((SELECT auth.uid()) = user_id AND NOT plaid_removed);

CREATE TABLE public.plaid_sync_batch_receipts (
    batch_id uuid PRIMARY KEY,
    user_id uuid NOT NULL,
    item_id uuid NOT NULL,
    environment text NOT NULL CHECK (environment IN ('sandbox', 'development', 'production')),
    payload_hash bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT pg_catalog.now(),
    FOREIGN KEY (item_id, user_id)
        REFERENCES public.plaid_items (id, user_id) ON DELETE CASCADE
);
ALTER TABLE public.plaid_sync_batch_receipts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.plaid_sync_batch_receipts FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT ON TABLE public.plaid_sync_batch_receipts TO service_role;

CREATE FUNCTION public.apply_plaid_sync_batch(
    p_batch_id uuid,
    p_user_id uuid,
    p_item_id uuid,
    p_environment text,
    p_expected_cursor text,
    p_next_cursor text,
    p_added jsonb,
    p_modified jsonb,
    p_removed jsonb
)
RETURNS text
LANGUAGE plpgsql
SET search_path = ''
AS $function$
DECLARE
    stored_cursor text;
    entry jsonb;
    account_uuid uuid;
    current_account_uuid uuid;
    posted_uuid uuid;
    inserted_uuid uuid;
    inserted_transactions uuid[] := ARRAY[]::uuid[];
    pending_override text;
    request_hash bytea;
    receipt public.plaid_sync_batch_receipts%ROWTYPE;
BEGIN
    IF p_batch_id IS NULL OR p_user_id IS NULL OR p_item_id IS NULL
       OR p_environment IS NULL
       OR p_environment NOT IN ('sandbox', 'development', 'production')
       OR p_next_cursor IS NULL OR p_next_cursor = ''
       OR pg_catalog.jsonb_typeof(p_added) IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_typeof(p_modified) IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_typeof(p_removed) IS DISTINCT FROM 'array'
    THEN
        RAISE EXCEPTION 'Invalid Plaid sync batch';
    END IF;

    SELECT item.sync_cursor INTO stored_cursor
    FROM public.plaid_items AS item
    WHERE item.id = p_item_id AND item.user_id = p_user_id
      AND item.environment = p_environment AND item.status = 'active'
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Plaid Item not found or not active';
    END IF;
    request_hash := pg_catalog.sha256(pg_catalog.convert_to(
        pg_catalog.jsonb_build_object(
            'user_id', p_user_id, 'item_id', p_item_id, 'environment', p_environment,
            'expected_cursor', p_expected_cursor, 'next_cursor', p_next_cursor,
            'added', p_added, 'modified', p_modified, 'removed', p_removed
        )::text, 'UTF8'));
    SELECT * INTO receipt
    FROM public.plaid_sync_batch_receipts
    WHERE batch_id = p_batch_id;
    IF FOUND THEN
        IF receipt.user_id IS DISTINCT FROM p_user_id
           OR receipt.item_id IS DISTINCT FROM p_item_id
           OR receipt.environment IS DISTINCT FROM p_environment
           OR receipt.payload_hash IS DISTINCT FROM request_hash
        THEN
            RAISE EXCEPTION 'Plaid sync batch ID conflict';
        END IF;
        RETURN 'applied';
    END IF;
    IF stored_cursor IS DISTINCT FROM p_expected_cursor THEN
        RAISE EXCEPTION 'Plaid sync cursor conflict' USING ERRCODE = '40001';
    END IF;
    IF p_next_cursor IS NOT DISTINCT FROM p_expected_cursor
       AND (pg_catalog.jsonb_array_length(p_added) > 0
            OR pg_catalog.jsonb_array_length(p_modified) > 0
            OR pg_catalog.jsonb_array_length(p_removed) > 0)
    THEN
        RAISE EXCEPTION 'Nonempty Plaid sync batch did not advance its cursor';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM pg_catalog.jsonb_array_elements(p_removed) AS removed(value)
        WHERE pg_catalog.jsonb_typeof(removed.value) IS DISTINCT FROM 'object'
           OR pg_catalog.jsonb_typeof(removed.value->'transaction_id') IS DISTINCT FROM 'string'
           OR removed.value->>'transaction_id' = ''
    ) THEN
        RAISE EXCEPTION 'Invalid removed Plaid transaction';
    END IF;

    PERFORM transaction.id
    FROM public.transactions AS transaction
    WHERE transaction.user_id = p_user_id AND transaction.item_id = p_item_id
      AND (
          transaction.plaid_transaction_id IN (
              SELECT value->>'transaction_id'
              FROM pg_catalog.jsonb_array_elements(p_added || p_modified || p_removed)
          )
          OR transaction.plaid_transaction_id IN (
              SELECT value->>'pending_transaction_id'
              FROM pg_catalog.jsonb_array_elements(p_added)
          )
      )
    ORDER BY transaction.id
    FOR UPDATE;

    FOR entry IN
        SELECT value FROM pg_catalog.jsonb_array_elements(p_added || p_modified)
    LOOP
        IF pg_catalog.jsonb_typeof(entry) IS DISTINCT FROM 'object'
           OR pg_catalog.jsonb_typeof(entry->'transaction_id') IS DISTINCT FROM 'string'
           OR entry->>'transaction_id' = ''
           OR pg_catalog.jsonb_typeof(entry->'account_id') IS DISTINCT FROM 'string'
           OR entry->>'account_id' = ''
           OR pg_catalog.jsonb_typeof(entry->'amount') IS DISTINCT FROM 'number'
           OR pg_catalog.jsonb_typeof(entry->'date') IS DISTINCT FROM 'string'
           OR pg_catalog.jsonb_typeof(entry->'pending') IS DISTINCT FROM 'boolean'
        THEN
            RAISE EXCEPTION 'Invalid added or modified Plaid transaction';
        END IF;

        SELECT account.id INTO account_uuid
        FROM public.accounts AS account
        WHERE account.user_id = p_user_id AND account.item_id = p_item_id
          AND account.environment = p_environment
          AND account.plaid_account_id = entry->>'account_id';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Plaid transaction account not found for Item';
        END IF;

        SELECT transaction.account_id INTO current_account_uuid
        FROM public.transactions AS transaction
        WHERE transaction.user_id = p_user_id AND transaction.item_id = p_item_id
          AND transaction.plaid_transaction_id = entry->>'transaction_id';
        IF FOUND AND current_account_uuid <> account_uuid THEN
            RAISE EXCEPTION 'Plaid transaction account changed';
        END IF;

        INSERT INTO public.transactions (
            user_id, item_id, account_id, plaid_transaction_id, merchant, amount,
            currency_code, transaction_date, category, pending, plaid_removed
        ) VALUES (
            p_user_id, p_item_id, account_uuid, entry->>'transaction_id',
            entry->>'merchant_name', (entry->>'amount')::numeric,
            entry->>'iso_currency_code', (entry->>'date')::date,
            COALESCE(entry->'personal_finance_category'->>'primary', 'Unknown'),
            (entry->>'pending')::boolean, false
        )
        ON CONFLICT (item_id, plaid_transaction_id) DO NOTHING
        RETURNING id INTO inserted_uuid;
        IF FOUND THEN
            inserted_transactions := pg_catalog.array_append(inserted_transactions, inserted_uuid);
        ELSE
            UPDATE public.transactions AS existing
            SET merchant = entry->>'merchant_name',
                amount = (entry->>'amount')::numeric,
                currency_code = entry->>'iso_currency_code',
                transaction_date = (entry->>'date')::date,
                category = COALESCE(entry->'personal_finance_category'->>'primary', 'Unknown'),
                pending = (entry->>'pending')::boolean,
                plaid_removed = false,
                updated_at = pg_catalog.now()
            WHERE existing.user_id = p_user_id
              AND existing.item_id = p_item_id
              AND existing.plaid_transaction_id = entry->>'transaction_id'
              AND existing.account_id = account_uuid;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Plaid transaction account or ownership changed';
            END IF;
        END IF;
    END LOOP;

    IF EXISTS (
        SELECT 1
        FROM pg_catalog.jsonb_array_elements(p_added) AS added(value)
        WHERE added.value->>'pending_transaction_id' IS NOT NULL
          AND added.value->>'pending_transaction_id' <> ''
        GROUP BY added.value->>'pending_transaction_id'
        HAVING pg_catalog.count(DISTINCT added.value->>'transaction_id') > 1
    ) OR EXISTS (
        SELECT 1
        FROM pg_catalog.jsonb_array_elements(p_added) AS added(value)
        WHERE added.value->>'pending_transaction_id' IS NOT NULL
          AND added.value->>'pending_transaction_id' <> ''
        GROUP BY added.value->>'transaction_id'
        HAVING pg_catalog.count(DISTINCT added.value->>'pending_transaction_id') > 1
    ) THEN
        RAISE EXCEPTION 'Ambiguous pending-to-posted Plaid transaction';
    END IF;

    FOR entry IN SELECT value FROM pg_catalog.jsonb_array_elements(p_added)
    LOOP
        IF (entry->>'pending')::boolean = false
           AND entry->>'pending_transaction_id' IS NOT NULL
           AND entry->>'pending_transaction_id' <> entry->>'transaction_id'
           AND EXISTS (
               SELECT 1 FROM pg_catalog.jsonb_array_elements(p_removed) AS removed(value)
               WHERE removed.value->>'transaction_id' = entry->>'pending_transaction_id'
           )
        THEN
            SELECT pending.custom_category, posted.id
            INTO pending_override, posted_uuid
            FROM public.transactions AS pending
            JOIN public.transactions AS posted
              ON posted.user_id = pending.user_id AND posted.item_id = pending.item_id
             AND posted.account_id = pending.account_id
            WHERE pending.user_id = p_user_id AND pending.item_id = p_item_id
              AND pending.plaid_transaction_id = entry->>'pending_transaction_id'
              AND pending.pending AND NOT pending.plaid_removed
              AND posted.plaid_transaction_id = entry->>'transaction_id'
              AND posted.id = ANY(inserted_transactions)
              AND posted.custom_category IS NULL;
            IF FOUND AND pending_override IS NOT NULL THEN
                UPDATE public.transactions SET custom_category = pending_override
                WHERE id = posted_uuid AND custom_category IS NULL;
            END IF;
        END IF;
    END LOOP;

    UPDATE public.transactions AS transaction
    SET plaid_removed = true, updated_at = pg_catalog.now()
    WHERE transaction.user_id = p_user_id AND transaction.item_id = p_item_id
      AND transaction.plaid_transaction_id IN (
          SELECT value->>'transaction_id'
          FROM pg_catalog.jsonb_array_elements(p_removed)
      );

    UPDATE public.plaid_items
    SET sync_cursor = p_next_cursor,
        last_successful_sync_at = pg_catalog.now(),
        updated_at = pg_catalog.now()
    WHERE id = p_item_id AND user_id = p_user_id AND environment = p_environment;
    INSERT INTO public.plaid_sync_batch_receipts
        (batch_id, user_id, item_id, environment, payload_hash)
    VALUES (p_batch_id, p_user_id, p_item_id, p_environment, request_hash);
    RETURN 'applied';
END;
$function$;

REVOKE ALL ON FUNCTION public.apply_plaid_sync_batch(
    uuid, uuid, uuid, text, text, text, jsonb, jsonb, jsonb
) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.apply_plaid_sync_batch(
    uuid, uuid, uuid, text, text, text, jsonb, jsonb, jsonb
) TO service_role;

CREATE FUNCTION public.get_sqlite_replica_snapshot(p_user_id uuid, p_environment text)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SET search_path = ''
AS $function$
BEGIN
    IF p_user_id IS NULL OR p_environment IS NULL
       OR p_environment NOT IN ('sandbox', 'development', 'production') THEN
        RAISE EXCEPTION 'Invalid SQLite replica scope';
    END IF;
    RETURN (
        SELECT pg_catalog.jsonb_build_object(
            'user_id', p_user_id,
            'environment', p_environment,
            'transactions', COALESCE(pg_catalog.jsonb_agg(
                pg_catalog.jsonb_build_object(
                    'item_id', item.id,
                    'transaction_id', transaction.plaid_transaction_id,
                    'account_id', account.plaid_account_id,
                    'account_environment', account.environment,
                    'merchant', transaction.merchant,
                    'amount', transaction.amount,
                    'date', transaction.transaction_date,
                    'category', transaction.category,
                    'custom_category', transaction.custom_category,
                    'excluded_from_dashboard', transaction.excluded_from_dashboard,
                    'pending', transaction.pending,
                    'plaid_removed', transaction.plaid_removed
                ) ORDER BY item.id, transaction.plaid_transaction_id
            ), '[]'::jsonb)
        )
        FROM public.transactions AS transaction
        JOIN public.plaid_items AS item
          ON item.id = transaction.item_id AND item.user_id = transaction.user_id
        JOIN public.accounts AS account
          ON account.id = transaction.account_id AND account.item_id = transaction.item_id
         AND account.user_id = transaction.user_id
        WHERE transaction.user_id = p_user_id AND item.environment = p_environment
    );
END;
$function$;
REVOKE ALL ON FUNCTION public.get_sqlite_replica_snapshot(uuid, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.get_sqlite_replica_snapshot(uuid, text)
    TO service_role;

COMMIT;
