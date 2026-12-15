BEGIN;

ALTER TABLE public.plaid_items
    ADD COLUMN environment text NOT NULL DEFAULT 'sandbox';

ALTER TABLE public.plaid_items
    ADD CONSTRAINT plaid_items_environment_check
        CHECK (environment IN ('sandbox', 'development', 'production'));

ALTER TABLE public.plaid_items
    DROP CONSTRAINT plaid_items_user_plaid_item_unique;

ALTER TABLE public.plaid_items
    ADD CONSTRAINT plaid_items_user_environment_plaid_item_unique
        UNIQUE (user_id, environment, plaid_item_id);

DROP INDEX public.plaid_items_user_status_idx;

CREATE INDEX plaid_items_user_environment_status_idx
    ON public.plaid_items (user_id, environment, status);

CREATE TABLE public.plaid_item_secrets (
    item_id uuid PRIMARY KEY,
    user_id uuid NOT NULL,
    access_token_ciphertext text NOT NULL,
    key_version smallint NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT pg_catalog.now(),
    updated_at timestamptz NOT NULL DEFAULT pg_catalog.now(),
    CONSTRAINT plaid_item_secrets_nonempty_ciphertext
        CHECK (pg_catalog.length(access_token_ciphertext) > 0),
    CONSTRAINT plaid_item_secrets_positive_key_version
        CHECK (key_version > 0),
    CONSTRAINT plaid_item_secrets_item_owner_fk
        FOREIGN KEY (item_id, user_id)
        REFERENCES public.plaid_items (id, user_id)
        ON DELETE CASCADE
);

ALTER TABLE public.plaid_item_secrets ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.plaid_item_secrets
    FROM PUBLIC, anon, authenticated;

GRANT ALL ON TABLE public.plaid_item_secrets TO service_role;

UPDATE public.plaid_items AS item
SET status = 'reauth_required',
    updated_at = pg_catalog.now()
WHERE NOT EXISTS (
    SELECT 1
    FROM public.plaid_item_secrets AS secret
    WHERE secret.item_id = item.id
);

CREATE FUNCTION public.store_plaid_item_with_secret(
    p_user_id uuid,
    p_plaid_item_id text,
    p_environment text,
    p_access_token_ciphertext text,
    p_key_version smallint
)
RETURNS uuid
LANGUAGE plpgsql
SET search_path = ''
AS $function$
DECLARE
    stored_item_id uuid;
BEGIN
    INSERT INTO public.plaid_items (
        user_id,
        plaid_item_id,
        environment,
        status
    )
    VALUES (
        p_user_id,
        p_plaid_item_id,
        p_environment,
        'active'
    )
    ON CONFLICT (user_id, environment, plaid_item_id)
    DO UPDATE SET
        status = 'active',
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

REVOKE ALL ON FUNCTION public.store_plaid_item_with_secret(
    uuid,
    text,
    text,
    text,
    smallint
) FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.store_plaid_item_with_secret(
    uuid,
    text,
    text,
    text,
    smallint
) TO service_role;

COMMIT;
