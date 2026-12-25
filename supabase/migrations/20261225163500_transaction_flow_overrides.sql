BEGIN;

ALTER TABLE public.transactions
    ADD COLUMN custom_flow_type text;

ALTER TABLE public.transactions
    ADD CONSTRAINT transactions_custom_flow_type_allowed
    CHECK (
        custom_flow_type IS NULL
        OR custom_flow_type IN (
            'income',
            'expense',
            'refund',
            'payment',
            'transfer'
        )
    );

CREATE OR REPLACE FUNCTION public.get_sqlite_replica_snapshot(
    p_user_id uuid,
    p_environment text
)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SET search_path = ''
AS $function$
BEGIN
    IF p_user_id IS NULL OR p_environment IS NULL OR
       p_environment NOT IN ('sandbox', 'development', 'production')
    THEN
        RAISE EXCEPTION 'Invalid SQLite replica scope';
    END IF;

    RETURN (
        SELECT pg_catalog.jsonb_build_object(
            'user_id', p_user_id,
            'environment', p_environment,
            'revision', COALESCE((
                SELECT revision
                FROM public.transaction_scope_revisions
                WHERE user_id = p_user_id
                  AND environment = p_environment
            ), 0),
            'accounts', COALESCE((
                SELECT pg_catalog.jsonb_agg(
                    pg_catalog.jsonb_build_object(
                        'account_relationship_id', account.id,
                        'item_id', account.item_id,
                        'account_id', account.plaid_account_id,
                        'account_environment', account.environment,
                        'account_type', account.type,
                        'account_subtype', account.subtype,
                        'currency_code', account.currency_code
                    )
                    ORDER BY account.item_id, account.plaid_account_id
                )
                FROM public.accounts AS account
                WHERE account.user_id = p_user_id
                  AND account.environment = p_environment
                  AND EXISTS (
                      SELECT 1
                      FROM public.transactions AS transaction
                      JOIN public.plaid_items AS item
                        ON item.id = transaction.item_id
                       AND item.user_id = transaction.user_id
                      WHERE transaction.account_id = account.id
                        AND transaction.user_id = account.user_id
                        AND transaction.item_id = account.item_id
                        AND item.environment = p_environment
                  )
            ), '[]'::jsonb),
            'transactions', COALESCE(pg_catalog.jsonb_agg(
                pg_catalog.jsonb_build_object(
                    'item_id', item.id,
                    'transaction_id', transaction.plaid_transaction_id,
                    'account_relationship_id', account.id,
                    'account_id', account.plaid_account_id,
                    'account_environment', account.environment,
                    'merchant', transaction.merchant,
                    'amount', transaction.amount,
                    'transaction_currency_code', transaction.currency_code,
                    'date', transaction.transaction_date,
                    'category', transaction.category,
                    'custom_category', transaction.custom_category,
                    'custom_flow_type', transaction.custom_flow_type,
                    'category_revision', transaction.category_revision,
                    'excluded_from_dashboard', transaction.excluded_from_dashboard,
                    'pending', transaction.pending,
                    'plaid_removed', transaction.plaid_removed
                ) ORDER BY item.id, transaction.plaid_transaction_id
            ), '[]'::jsonb)
        )
        FROM public.transactions AS transaction
        JOIN public.plaid_items AS item
          ON item.id = transaction.item_id
         AND item.user_id = transaction.user_id
        JOIN public.accounts AS account
          ON account.id = transaction.account_id
         AND account.item_id = transaction.item_id
         AND account.user_id = transaction.user_id
        WHERE transaction.user_id = p_user_id
          AND item.environment = p_environment
    );
END;
$function$;

CREATE TRIGGER transactions_track_flow_revision
    BEFORE UPDATE OF custom_flow_type ON public.transactions
    FOR EACH ROW EXECUTE FUNCTION public.track_category_revision();

CREATE TABLE public.flow_edit_receipts (
    user_id uuid NOT NULL,
    operation_id uuid NOT NULL,
    item_id uuid NOT NULL,
    environment text NOT NULL,
    plaid_transaction_id text NOT NULL,
    expected_revision bigint NOT NULL,
    flow_type text,
    result_revision bigint NOT NULL,
    PRIMARY KEY (user_id, operation_id)
);
ALTER TABLE public.flow_edit_receipts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.flow_edit_receipts FROM PUBLIC, anon, authenticated;

CREATE FUNCTION public.transaction_has_unique_flow_pair(
    p_user_id uuid,
    p_target_id uuid,
    p_environment text
)
RETURNS boolean
LANGUAGE sql
STABLE
SET search_path = ''
AS $function$
    WITH scoped AS (
        SELECT
            transaction.id,
            transaction.item_id,
            transaction.account_id,
            transaction.amount,
            transaction.transaction_date,
            transaction.category,
            transaction.merchant,
            account.type AS account_type,
            account.subtype AS account_subtype,
            (
                lower(COALESCE(transaction.merchant, ''))
                LIKE '%child support%'
                OR lower(COALESCE(transaction.merchant, '')) LIKE '%pennymac%'
                OR lower(COALESCE(transaction.merchant, '')) LIKE '%mortgage%'
            ) AS preserved_expense,
            (
                transaction.category = 'LOAN_PAYMENTS'
                OR lower(COALESCE(transaction.merchant, '')) ~
                   '(card payment|credit card payment|payment thank you|autopay|automatic payment)'
            ) AS payment_candidate,
            (
                transaction.category IN ('TRANSFER_IN', 'TRANSFER_OUT')
                OR lower(COALESCE(transaction.merchant, '')) ~
                   '(brokerage|investment)?[[:space:]]*contribution'
            ) AS transfer_candidate
        FROM public.transactions AS transaction
        JOIN public.plaid_items AS item
          ON item.id = transaction.item_id
         AND item.user_id = transaction.user_id
        JOIN public.accounts AS account
          ON account.id = transaction.account_id
         AND account.item_id = transaction.item_id
         AND account.user_id = transaction.user_id
        WHERE transaction.user_id = p_user_id
          AND item.environment = p_environment
          AND NOT transaction.pending
          AND NOT transaction.plaid_removed
    ),
    payment_edges AS (
        SELECT
            'payment'::text AS kind,
            payment_credit.id AS left_id,
            payment_asset.id AS right_id
        FROM scoped AS payment_credit
        JOIN scoped AS payment_asset
          ON payment_asset.id <> payment_credit.id
         AND payment_asset.amount = -payment_credit.amount
         AND pg_catalog.abs(
             payment_asset.transaction_date - payment_credit.transaction_date
         ) <= 3
         AND payment_asset.account_id <> payment_credit.account_id
        WHERE payment_credit.payment_candidate
          AND NOT payment_credit.preserved_expense
          AND payment_credit.account_type = 'credit'
          AND pg_catalog.replace(
              lower(COALESCE(payment_credit.account_subtype, '')),
              '_',
              ' '
          ) = 'credit card'
          AND payment_credit.amount < 0
          AND payment_asset.payment_candidate
          AND NOT payment_asset.preserved_expense
          AND payment_asset.account_type IN ('depository', 'investment')
          AND payment_asset.amount > 0
    ),
    transfer_edges AS (
        SELECT
            'transfer'::text AS kind,
            transfer_out.id AS left_id,
            transfer_in.id AS right_id
        FROM scoped AS transfer_out
        JOIN scoped AS transfer_in
          ON transfer_in.id <> transfer_out.id
         AND transfer_in.amount = -transfer_out.amount
         AND pg_catalog.abs(
             transfer_in.transaction_date - transfer_out.transaction_date
         ) <= 3
         AND transfer_in.account_id <> transfer_out.account_id
        WHERE transfer_out.transfer_candidate
          AND transfer_out.amount > 0
          AND transfer_in.transfer_candidate
          AND transfer_in.amount < 0
    ),
    edges AS (
        SELECT * FROM payment_edges
        UNION ALL
        SELECT * FROM transfer_edges
    )
    SELECT EXISTS (
        SELECT 1
        FROM edges AS selected
        WHERE selected.left_id = p_target_id
           OR selected.right_id = p_target_id
        GROUP BY selected.kind, selected.left_id, selected.right_id
        HAVING pg_catalog.count(*) = 1
           AND (
               SELECT pg_catalog.count(*)
               FROM edges AS left_option
               WHERE left_option.kind = selected.kind
                 AND left_option.left_id = selected.left_id
           ) = 1
           AND (
               SELECT pg_catalog.count(*)
               FROM edges AS right_reference
               WHERE right_reference.kind = selected.kind
                 AND right_reference.right_id = selected.right_id
           ) = 1
    );
$function$;

REVOKE ALL ON FUNCTION public.transaction_has_unique_flow_pair(uuid, uuid, text)
    FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION public.compare_and_set_transaction_flow(
    p_operation_id uuid,
    p_item_id uuid,
    p_environment text,
    p_transaction_id text,
    p_expected_revision bigint,
    p_flow_type text
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $function$
DECLARE
    owner_id uuid := auth.uid();
    target_id uuid;
    current_revision bigint;
    transaction_amount numeric;
    account_type text;
    receipt public.flow_edit_receipts%ROWTYPE;
BEGIN
    IF owner_id IS NULL OR p_operation_id IS NULL OR p_item_id IS NULL OR
       p_environment IS NULL OR p_environment NOT IN ('sandbox', 'development', 'production') OR
       p_transaction_id IS NULL OR p_transaction_id = '' OR
       p_expected_revision IS NULL OR p_expected_revision < 0 OR
       (p_flow_type IS NOT NULL AND p_flow_type NOT IN (
           'income', 'expense', 'refund', 'payment', 'transfer'
       ))
    THEN
        RAISE EXCEPTION 'Invalid flow edit';
    END IF;

    PERFORM pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended(owner_id::text || ':' || p_operation_id::text, 0)
    );
    SELECT * INTO receipt
    FROM public.flow_edit_receipts
    WHERE user_id = owner_id AND operation_id = p_operation_id;
    IF FOUND THEN
        IF receipt.item_id IS DISTINCT FROM p_item_id OR
           receipt.environment IS DISTINCT FROM p_environment OR
           receipt.plaid_transaction_id IS DISTINCT FROM p_transaction_id OR
           receipt.expected_revision IS DISTINCT FROM p_expected_revision OR
           receipt.flow_type IS DISTINCT FROM p_flow_type
        THEN
            RAISE EXCEPTION 'Flow operation ID conflict';
        END IF;
        RETURN pg_catalog.jsonb_build_object('category_revision', receipt.result_revision);
    END IF;

    PERFORM 1 FROM public.plaid_items
    WHERE id = p_item_id AND user_id = owner_id AND environment = p_environment
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Flow transaction not found';
    END IF;

    SELECT
        transaction.id,
        transaction.category_revision,
        transaction.amount,
        account.type
    INTO
        target_id,
        current_revision,
        transaction_amount,
        account_type
    FROM public.transactions AS transaction
    JOIN public.accounts AS account
      ON account.id = transaction.account_id
     AND account.item_id = transaction.item_id
     AND account.user_id = transaction.user_id
    WHERE transaction.user_id = owner_id
      AND transaction.item_id = p_item_id
      AND transaction.plaid_transaction_id = p_transaction_id
      AND NOT transaction.plaid_removed
    FOR UPDATE OF transaction;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Flow transaction not found';
    END IF;
    IF current_revision <> p_expected_revision THEN
        RAISE EXCEPTION 'Flow revision conflict' USING ERRCODE = '40001';
    END IF;

    IF p_flow_type IN ('income', 'expense', 'refund')
       AND public.transaction_has_unique_flow_pair(
           owner_id,
           target_id,
           p_environment
       )
    THEN
        RAISE EXCEPTION 'Flow correction is blocked for a matched transaction';
    END IF;

    IF p_flow_type IS NOT NULL AND (
        transaction_amount = 0 OR
        (p_flow_type = 'income' AND NOT (
            transaction_amount < 0 AND account_type = 'depository'
        )) OR
        (p_flow_type = 'expense' AND NOT (
            transaction_amount > 0 AND account_type IN ('depository', 'investment', 'credit', 'loan')
        )) OR
        (p_flow_type = 'refund' AND NOT (
            transaction_amount < 0 AND account_type IN ('depository', 'investment', 'credit', 'loan')
        )) OR
        (p_flow_type = 'payment' AND NOT (
            (transaction_amount > 0 AND account_type IN ('depository', 'investment')) OR
            (transaction_amount < 0 AND account_type IN ('credit', 'loan'))
        )) OR
        (p_flow_type = 'transfer' AND account_type NOT IN (
            'depository', 'investment', 'credit', 'loan'
        ))
    ) THEN
        RAISE EXCEPTION 'Flow correction is incompatible with transaction direction or account';
    END IF;

    UPDATE public.transactions SET custom_flow_type = p_flow_type
    WHERE id = target_id
    RETURNING category_revision INTO current_revision;
    INSERT INTO public.flow_edit_receipts (
        user_id, operation_id, item_id, environment, plaid_transaction_id,
        expected_revision, flow_type, result_revision
    ) VALUES (
        owner_id, p_operation_id, p_item_id, p_environment, p_transaction_id,
        p_expected_revision, p_flow_type, current_revision
    );
    RETURN pg_catalog.jsonb_build_object('category_revision', current_revision);
END;
$function$;

REVOKE ALL ON FUNCTION public.compare_and_set_transaction_flow(
    uuid, uuid, text, text, bigint, text
) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.compare_and_set_transaction_flow(
    uuid, uuid, text, text, bigint, text
) TO authenticated;

ALTER FUNCTION public.apply_plaid_sync_batch(
    uuid, uuid, uuid, text, text, text, jsonb, jsonb, jsonb
) RENAME TO apply_plaid_sync_batch_without_flow_overrides;

REVOKE ALL ON FUNCTION public.apply_plaid_sync_batch_without_flow_overrides(
    uuid, uuid, uuid, text, text, text, jsonb, jsonb, jsonb
) FROM PUBLIC, anon, authenticated, service_role;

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
SECURITY DEFINER
SET search_path = ''
AS $function$
DECLARE
    entry jsonb;
    existing_posted_ids text[] := ARRAY[]::text[];
    pending_flow_type text;
    pending_account_id uuid;
    posted_id uuid;
    posted_account_id uuid;
    result text;
BEGIN
    IF pg_catalog.jsonb_typeof(p_added) = 'array' THEN
        SELECT COALESCE(pg_catalog.array_agg(value->>'transaction_id'), ARRAY[]::text[])
        INTO existing_posted_ids
        FROM pg_catalog.jsonb_array_elements(p_added) AS value
        WHERE EXISTS (
            SELECT 1
            FROM public.transactions AS transaction
            WHERE transaction.user_id = p_user_id
              AND transaction.item_id = p_item_id
              AND transaction.plaid_transaction_id = value->>'transaction_id'
        );
    END IF;

    result := public.apply_plaid_sync_batch_without_flow_overrides(
        p_batch_id,
        p_user_id,
        p_item_id,
        p_environment,
        p_expected_cursor,
        p_next_cursor,
        p_added,
        p_modified,
        p_removed
    );

    IF pg_catalog.jsonb_typeof(p_added) = 'array' THEN
        FOR entry IN SELECT value FROM pg_catalog.jsonb_array_elements(p_added) AS value
        LOOP
            IF (entry->>'pending')::boolean = false
               AND entry->>'pending_transaction_id' IS NOT NULL
               AND entry->>'pending_transaction_id' <> ''
               AND entry->>'pending_transaction_id' <> entry->>'transaction_id'
               AND entry->>'transaction_id' <> ALL(existing_posted_ids)
               AND EXISTS (
                   SELECT 1
                   FROM pg_catalog.jsonb_array_elements(p_removed) AS removed(value)
                   WHERE removed.value->>'transaction_id' = entry->>'pending_transaction_id'
               )
            THEN
                SELECT
                    pending.custom_flow_type,
                    pending.account_id,
                    posted.id,
                    posted.account_id
                INTO
                    pending_flow_type,
                    pending_account_id,
                    posted_id,
                    posted_account_id
                FROM public.transactions AS pending
                JOIN public.transactions AS posted
                  ON posted.user_id = pending.user_id
                 AND posted.item_id = pending.item_id
                WHERE pending.user_id = p_user_id
                  AND pending.item_id = p_item_id
                  AND pending.plaid_transaction_id = entry->>'pending_transaction_id'
                  AND pending.pending
                  AND pending.plaid_removed
                  AND posted.plaid_transaction_id = entry->>'transaction_id'
                  AND posted.custom_flow_type IS NULL;
                IF FOUND
                   AND pending_flow_type IS NOT NULL
                   AND pending_account_id = posted_account_id
                THEN
                    UPDATE public.transactions
                    SET custom_flow_type = pending_flow_type
                    WHERE id = posted_id
                      AND custom_flow_type IS NULL;
                END IF;
            END IF;
        END LOOP;
    END IF;

    RETURN result;
END;
$function$;

REVOKE ALL ON FUNCTION public.apply_plaid_sync_batch(
    uuid, uuid, uuid, text, text, text, jsonb, jsonb, jsonb
) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.apply_plaid_sync_batch(
    uuid, uuid, uuid, text, text, text, jsonb, jsonb, jsonb
) TO service_role;

COMMIT;
