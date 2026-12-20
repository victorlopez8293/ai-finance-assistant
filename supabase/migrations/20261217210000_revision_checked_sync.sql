BEGIN;

CREATE TABLE public.transaction_scope_revisions (
    user_id uuid NOT NULL,
    environment text NOT NULL CHECK (environment IN ('sandbox', 'development', 'production')),
    revision bigint NOT NULL CHECK (revision > 0),
    PRIMARY KEY (user_id, environment)
);
ALTER TABLE public.transaction_scope_revisions ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.transaction_scope_revisions FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.transaction_scope_revisions TO service_role;

ALTER TABLE public.transactions
    ADD COLUMN category_revision bigint NOT NULL DEFAULT 0;

CREATE TABLE public.category_edit_receipts (
    user_id uuid NOT NULL,
    operation_id uuid NOT NULL,
    item_id uuid NOT NULL,
    environment text NOT NULL,
    plaid_transaction_id text NOT NULL,
    expected_revision bigint NOT NULL,
    category text,
    result_revision bigint NOT NULL,
    PRIMARY KEY (user_id, operation_id)
);
ALTER TABLE public.category_edit_receipts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.category_edit_receipts FROM PUBLIC, anon, authenticated;

CREATE FUNCTION public.bump_transaction_scope(p_user_id uuid, p_environment text)
RETURNS void
LANGUAGE sql
SECURITY DEFINER
SET search_path = ''
AS $function$
    INSERT INTO public.transaction_scope_revisions (user_id, environment, revision)
    VALUES (p_user_id, p_environment, 1)
    ON CONFLICT (user_id, environment) DO UPDATE
    SET revision = public.transaction_scope_revisions.revision + 1;
$function$;
REVOKE ALL ON FUNCTION public.bump_transaction_scope(uuid, text)
    FROM PUBLIC, anon, authenticated;

CREATE FUNCTION public.track_transaction_revision()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $function$
DECLARE
    scope_environment text;
BEGIN
    IF TG_OP = 'UPDATE' AND (OLD.user_id, OLD.item_id) IS DISTINCT FROM
        (NEW.user_id, NEW.item_id) THEN
        SELECT environment INTO scope_environment FROM public.plaid_items
        WHERE id = OLD.item_id AND user_id = OLD.user_id;
        IF FOUND THEN
            PERFORM public.bump_transaction_scope(OLD.user_id, scope_environment);
        END IF;
    END IF;
    IF TG_OP = 'DELETE' THEN
        SELECT environment INTO scope_environment FROM public.plaid_items
        WHERE id = OLD.item_id AND user_id = OLD.user_id;
        IF FOUND THEN
            PERFORM public.bump_transaction_scope(OLD.user_id, scope_environment);
        END IF;
        RETURN OLD;
    END IF;
    SELECT environment INTO scope_environment FROM public.plaid_items
    WHERE id = NEW.item_id AND user_id = NEW.user_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Transaction Item scope not found';
    END IF;
    PERFORM public.bump_transaction_scope(NEW.user_id, scope_environment);
    RETURN NEW;
END;
$function$;
REVOKE ALL ON FUNCTION public.track_transaction_revision() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER transactions_track_scope_revision
    AFTER INSERT OR UPDATE OR DELETE ON public.transactions
    FOR EACH ROW EXECUTE FUNCTION public.track_transaction_revision();

CREATE FUNCTION public.track_category_revision()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = ''
AS $function$
BEGIN
    NEW.category_revision := OLD.category_revision + 1;
    RETURN NEW;
END;
$function$;
REVOKE ALL ON FUNCTION public.track_category_revision() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER transactions_track_category_revision
    BEFORE UPDATE OF custom_category ON public.transactions
    FOR EACH ROW EXECUTE FUNCTION public.track_category_revision();

CREATE FUNCTION public.track_item_scope_revision()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $function$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM public.bump_transaction_scope(OLD.user_id, OLD.environment);
        RETURN OLD;
    END IF;
    IF (OLD.user_id, OLD.environment) IS DISTINCT FROM (NEW.user_id, NEW.environment) THEN
        PERFORM public.bump_transaction_scope(OLD.user_id, OLD.environment);
    END IF;
    PERFORM public.bump_transaction_scope(NEW.user_id, NEW.environment);
    RETURN NEW;
END;
$function$;
REVOKE ALL ON FUNCTION public.track_item_scope_revision() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER plaid_items_track_scope_revision
    AFTER UPDATE OR DELETE ON public.plaid_items
    FOR EACH ROW EXECUTE FUNCTION public.track_item_scope_revision();

CREATE FUNCTION public.track_account_scope_revision()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $function$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM public.bump_transaction_scope(OLD.user_id, OLD.environment);
        RETURN OLD;
    END IF;
    IF TG_OP = 'UPDATE' AND
       (OLD.user_id, OLD.environment) IS DISTINCT FROM (NEW.user_id, NEW.environment) THEN
        PERFORM public.bump_transaction_scope(OLD.user_id, OLD.environment);
    END IF;
    PERFORM public.bump_transaction_scope(NEW.user_id, NEW.environment);
    RETURN NEW;
END;
$function$;
REVOKE ALL ON FUNCTION public.track_account_scope_revision() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER accounts_track_scope_revision
    AFTER INSERT OR UPDATE OR DELETE ON public.accounts
    FOR EACH ROW EXECUTE FUNCTION public.track_account_scope_revision();

CREATE FUNCTION public.get_transaction_scope_revision(p_user_id uuid, p_environment text)
RETURNS bigint
LANGUAGE plpgsql
STABLE
SET search_path = ''
AS $function$
BEGIN
    IF p_user_id IS NULL OR p_environment IS NULL OR
       p_environment NOT IN ('sandbox', 'development', 'production') THEN
        RAISE EXCEPTION 'Invalid transaction revision scope';
    END IF;
    RETURN COALESCE((
        SELECT revision FROM public.transaction_scope_revisions
        WHERE user_id = p_user_id AND environment = p_environment
    ), 0);
END;
$function$;
REVOKE ALL ON FUNCTION public.get_transaction_scope_revision(uuid, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.get_transaction_scope_revision(uuid, text) TO service_role;

CREATE OR REPLACE FUNCTION public.get_sqlite_replica_snapshot(p_user_id uuid, p_environment text)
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
            'user_id', p_user_id, 'environment', p_environment,
            'revision', COALESCE((
                SELECT revision FROM public.transaction_scope_revisions
                WHERE user_id = p_user_id AND environment = p_environment
            ), 0),
            'transactions', COALESCE(pg_catalog.jsonb_agg(
                pg_catalog.jsonb_build_object(
                    'item_id', item.id, 'transaction_id', transaction.plaid_transaction_id,
                    'account_id', account.plaid_account_id,
                    'account_environment', account.environment,
                    'merchant', transaction.merchant, 'amount', transaction.amount,
                    'date', transaction.transaction_date, 'category', transaction.category,
                    'custom_category', transaction.custom_category,
                    'category_revision', transaction.category_revision,
                    'excluded_from_dashboard', transaction.excluded_from_dashboard,
                    'pending', transaction.pending, 'plaid_removed', transaction.plaid_removed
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

REVOKE UPDATE (custom_category) ON public.transactions FROM authenticated;

CREATE FUNCTION public.compare_and_set_transaction_category(
    p_operation_id uuid,
    p_item_id uuid,
    p_environment text,
    p_transaction_id text,
    p_expected_revision bigint,
    p_category text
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
    receipt public.category_edit_receipts%ROWTYPE;
BEGIN
    IF owner_id IS NULL OR p_operation_id IS NULL OR p_item_id IS NULL OR
       p_environment IS NULL OR p_environment NOT IN ('sandbox', 'development', 'production') OR
       p_transaction_id IS NULL OR p_transaction_id = '' OR
       p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'Invalid category edit';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended(owner_id::text || ':' || p_operation_id::text, 0)
    );
    SELECT * INTO receipt FROM public.category_edit_receipts
    WHERE user_id = owner_id AND operation_id = p_operation_id;
    IF FOUND THEN
        IF receipt.item_id IS DISTINCT FROM p_item_id OR
           receipt.environment IS DISTINCT FROM p_environment OR
           receipt.plaid_transaction_id IS DISTINCT FROM p_transaction_id OR
           receipt.expected_revision IS DISTINCT FROM p_expected_revision OR
           receipt.category IS DISTINCT FROM p_category THEN
            RAISE EXCEPTION 'Category operation ID conflict';
        END IF;
        RETURN pg_catalog.jsonb_build_object('category_revision', receipt.result_revision);
    END IF;
    PERFORM 1 FROM public.plaid_items
    WHERE id = p_item_id AND user_id = owner_id AND environment = p_environment
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Category transaction not found';
    END IF;
    SELECT transaction.id, transaction.category_revision INTO target_id, current_revision
    FROM public.transactions AS transaction
    WHERE transaction.user_id = owner_id AND transaction.item_id = p_item_id
      AND transaction.plaid_transaction_id = p_transaction_id AND NOT transaction.plaid_removed
    FOR UPDATE OF transaction;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Category transaction not found';
    END IF;
    IF current_revision <> p_expected_revision THEN
        RAISE EXCEPTION 'Category revision conflict' USING ERRCODE = '40001';
    END IF;
    UPDATE public.transactions SET custom_category = p_category
    WHERE id = target_id
    RETURNING category_revision INTO current_revision;
    INSERT INTO public.category_edit_receipts (
        user_id, operation_id, item_id, environment, plaid_transaction_id,
        expected_revision, category, result_revision
    ) VALUES (
        owner_id, p_operation_id, p_item_id, p_environment, p_transaction_id,
        p_expected_revision, p_category, current_revision
    );
    RETURN pg_catalog.jsonb_build_object('category_revision', current_revision);
END;
$function$;
REVOKE ALL ON FUNCTION public.compare_and_set_transaction_category(uuid, uuid, text, text, bigint, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.compare_and_set_transaction_category(uuid, uuid, text, text, bigint, text)
    TO authenticated;

COMMIT;
