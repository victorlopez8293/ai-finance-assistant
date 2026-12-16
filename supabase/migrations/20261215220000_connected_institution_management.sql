BEGIN;

ALTER TABLE public.accounts
    ADD COLUMN environment text,
    ADD COLUMN persistent_account_id text;

UPDATE public.accounts AS account
SET environment = item.environment
FROM public.plaid_items AS item
WHERE account.item_id = item.id
  AND account.user_id = item.user_id;

UPDATE public.accounts
SET environment = 'sandbox'
WHERE environment IS NULL;

ALTER TABLE public.accounts
    ALTER COLUMN environment SET DEFAULT 'sandbox',
    ALTER COLUMN environment SET NOT NULL,
    ADD CONSTRAINT accounts_environment_check
        CHECK (environment IN ('sandbox', 'development', 'production'));

CREATE OR REPLACE FUNCTION public.set_plaid_account_environment()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = ''
AS $function$
DECLARE
    item_environment text;
BEGIN
    SELECT item.environment
    INTO item_environment
    FROM public.plaid_items AS item
    WHERE item.id = NEW.item_id
      AND item.user_id = NEW.user_id;

    IF item_environment IS NULL THEN
        RAISE EXCEPTION 'Plaid Item environment could not be resolved';
    END IF;

    NEW.environment := item_environment;
    RETURN NEW;
END;
$function$;

CREATE TRIGGER accounts_set_plaid_item_environment
    BEFORE INSERT OR UPDATE ON public.accounts
    FOR EACH ROW
    EXECUTE FUNCTION public.set_plaid_account_environment();

CREATE UNIQUE INDEX accounts_user_environment_persistent_active_idx
    ON public.accounts (user_id, environment, persistent_account_id)
    WHERE persistent_account_id IS NOT NULL AND is_active;

ALTER TABLE public.transactions
    ADD COLUMN excluded_from_dashboard boolean NOT NULL DEFAULT false;

CREATE OR REPLACE FUNCTION public.store_plaid_item_with_secret_v2(
    p_user_id uuid,
    p_plaid_item_id text,
    p_environment text,
    p_access_token_ciphertext text,
    p_key_version smallint,
    p_institution_id text,
    p_institution_name text,
    p_status text
)
RETURNS uuid
LANGUAGE plpgsql
SET search_path = ''
AS $function$
DECLARE
    stored_item_id uuid;
BEGIN
    IF p_status NOT IN ('active', 'duplicate_cleanup_required') THEN
        RAISE EXCEPTION 'Unsupported Plaid Item status';
    END IF;

    INSERT INTO public.plaid_items (
        user_id,
        plaid_item_id,
        institution_id,
        institution_name,
        environment,
        status
    )
    VALUES (
        p_user_id,
        p_plaid_item_id,
        p_institution_id,
        p_institution_name,
        p_environment,
        p_status
    )
    ON CONFLICT (user_id, environment, plaid_item_id)
    DO UPDATE SET
        institution_id = COALESCE(
            EXCLUDED.institution_id,
            public.plaid_items.institution_id
        ),
        institution_name = COALESCE(
            EXCLUDED.institution_name,
            public.plaid_items.institution_name
        ),
        status = EXCLUDED.status,
        updated_at = pg_catalog.now()
    RETURNING id INTO stored_item_id;

    INSERT INTO public.plaid_item_secrets (
        item_id,
        user_id,
        access_token_ciphertext,
        key_version
    )
    VALUES (
        stored_item_id,
        p_user_id,
        p_access_token_ciphertext,
        p_key_version
    )
    ON CONFLICT (item_id)
    DO UPDATE SET
        access_token_ciphertext = EXCLUDED.access_token_ciphertext,
        key_version = EXCLUDED.key_version,
        updated_at = pg_catalog.now();

    RETURN stored_item_id;
END;
$function$;

REVOKE ALL ON FUNCTION public.store_plaid_item_with_secret_v2(
    uuid,
    text,
    text,
    text,
    smallint,
    text,
    text,
    text
) FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.store_plaid_item_with_secret_v2(
    uuid,
    text,
    text,
    text,
    smallint,
    text,
    text,
    text
) TO service_role;

CREATE OR REPLACE FUNCTION public.finalize_plaid_item_disconnect(
    p_user_id uuid,
    p_item_id uuid
)
RETURNS boolean
LANGUAGE plpgsql
SET search_path = ''
AS $function$
BEGIN
    UPDATE public.plaid_items
    SET status = 'disconnected',
        updated_at = pg_catalog.now()
    WHERE id = p_item_id
      AND user_id = p_user_id;

    IF NOT FOUND THEN
        RETURN false;
    END IF;

    UPDATE public.accounts
    SET is_active = false,
        updated_at = pg_catalog.now()
    WHERE item_id = p_item_id
      AND user_id = p_user_id;

    DELETE FROM public.plaid_item_secrets
    WHERE item_id = p_item_id
      AND user_id = p_user_id;

    RETURN true;
END;
$function$;

REVOKE ALL ON FUNCTION public.finalize_plaid_item_disconnect(
    uuid,
    uuid
) FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.finalize_plaid_item_disconnect(
    uuid,
    uuid
) TO service_role;

COMMIT;
