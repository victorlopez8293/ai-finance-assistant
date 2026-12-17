\set ON_ERROR_STOP on

BEGIN;

DO $test$
DECLARE
    owner_id uuid := gen_random_uuid();
    other_user_id uuid := gen_random_uuid();
    empty_item uuid := gen_random_uuid();
    history_item uuid := gen_random_uuid();
    active_item uuid := gen_random_uuid();
    token_item uuid := gen_random_uuid();
    history_account uuid := gen_random_uuid();
    history_transaction uuid := gen_random_uuid();
    original_transaction jsonb;
BEGIN
    INSERT INTO auth.users (id) VALUES (owner_id), (other_user_id);

    INSERT INTO public.plaid_items (id, user_id, plaid_item_id, status)
    VALUES
        (empty_item, owner_id, 'archive-test-empty-' || empty_item, 'reauth_required'),
        (history_item, owner_id, 'archive-test-history-' || history_item, 'reauth_required'),
        (active_item, owner_id, 'archive-test-active-' || active_item, 'active'),
        (token_item, owner_id, 'archive-test-token-' || token_item, 'reauth_required');

    INSERT INTO public.accounts (id, user_id, item_id, plaid_account_id, name, mask, type)
    VALUES
        (gen_random_uuid(), owner_id, empty_item, 'empty', 'Empty', '0000', 'depository'),
        (history_account, owner_id, history_item, 'history', 'History', '0000', 'depository'),
        (gen_random_uuid(), owner_id, active_item, 'active', 'Active', '5450', 'depository'),
        (gen_random_uuid(), owner_id, token_item, 'token', 'Token', '1234', 'depository');

    INSERT INTO public.plaid_item_secrets (item_id, user_id, access_token_ciphertext)
    VALUES (token_item, owner_id, 'synthetic-ciphertext');

    INSERT INTO public.transactions (
        id, user_id, item_id, account_id, plaid_transaction_id,
        amount, transaction_date, category, excluded_from_dashboard
    ) VALUES (
        history_transaction, owner_id, history_item, history_account, 'synthetic-transaction',
        8.00, DATE '2026-10-16', 'Custom category', true
    );
    SELECT to_jsonb(t) INTO original_transaction
    FROM public.transactions AS t WHERE t.id = history_transaction;

    IF public.archive_plaid_item_without_secret(other_user_id, empty_item) <> 'not_found'
       OR public.archive_plaid_item_without_secret(owner_id, active_item) <> 'not_eligible'
       OR public.archive_plaid_item_without_secret(owner_id, token_item) <> 'token_present'
    THEN
        RAISE EXCEPTION 'Ownership, active item, or stored-token protection failed';
    END IF;

    IF public.archive_plaid_item_without_secret(owner_id, empty_item) <> 'archived' THEN
        RAISE EXCEPTION 'Empty item archive failed';
    END IF;
    IF public.archive_plaid_item_without_secret(owner_id, history_item) <> 'archived' THEN
        RAISE EXCEPTION 'Item with history archive failed';
    END IF;
    IF public.archive_plaid_item_without_secret(owner_id, history_item) <> 'already_archived' THEN
        RAISE EXCEPTION 'Repeat archive failed';
    END IF;

    IF (SELECT count(*) FROM public.plaid_items
        WHERE id IN (empty_item, history_item) AND status = 'archived_local_only') <> 2
       OR (SELECT count(*) FROM public.accounts
           WHERE item_id IN (empty_item, history_item) AND NOT is_active) <> 2
       OR (SELECT status FROM public.plaid_items WHERE id = active_item) <> 'active'
       OR (SELECT status FROM public.plaid_items WHERE id = token_item) <> 'reauth_required'
       OR (SELECT count(*) FROM public.accounts
           WHERE item_id IN (active_item, token_item) AND is_active) <> 2
       OR NOT EXISTS (
           SELECT 1 FROM public.transactions AS t
           WHERE t.id = history_transaction AND to_jsonb(t) = original_transaction
       )
    THEN
        RAISE EXCEPTION 'Archive changed protected items or financial history';
    END IF;

    IF pg_catalog.has_function_privilege(
           'anon', 'public.archive_plaid_item_without_secret(uuid,uuid)', 'EXECUTE'
       ) OR pg_catalog.has_function_privilege(
           'authenticated', 'public.archive_plaid_item_without_secret(uuid,uuid)', 'EXECUTE'
       ) OR NOT pg_catalog.has_function_privilege(
           'service_role', 'public.archive_plaid_item_without_secret(uuid,uuid)', 'EXECUTE'
       )
    THEN
        RAISE EXCEPTION 'Archive function privileges are incorrect';
    END IF;
END;
$test$;

ROLLBACK;
