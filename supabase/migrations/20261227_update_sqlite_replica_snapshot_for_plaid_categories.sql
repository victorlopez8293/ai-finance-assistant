BEGIN;

-- Update get_sqlite_replica_snapshot to include Plaid category information
-- This allows SQLite to replicate both the Plaid categorization and user overrides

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
       p_environment NOT IN ('sandbox', 'development', 'production') THEN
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
                    'category_revision', transaction.category_revision,
                    'plaid_primary_category', transaction.plaid_primary_category,
                    'plaid_detailed_category', transaction.plaid_detailed_category,
                    'excluded_from_dashboard', transaction.excluded_from_dashboard,
                    'pending', transaction.pending,
                    'plaid_removed', transaction.plaid_removed
                )
                ORDER BY item.id, transaction.plaid_transaction_id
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

REVOKE ALL ON FUNCTION public.get_sqlite_replica_snapshot(uuid, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.get_sqlite_replica_snapshot(uuid, text)
    TO service_role;

COMMIT;
