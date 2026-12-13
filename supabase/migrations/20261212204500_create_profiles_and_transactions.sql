BEGIN;

CREATE TABLE public.profiles (
    user_id uuid PRIMARY KEY REFERENCES auth.users (id) ON DELETE CASCADE,
    display_name text,
    onboarding_complete boolean NOT NULL DEFAULT false,
    preferences jsonb NOT NULL DEFAULT '{}'::jsonb,
    sync_settings jsonb NOT NULL DEFAULT '{}'::jsonb,
    subscription_status text NOT NULL DEFAULT 'free',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT profiles_preferences_object
        CHECK (jsonb_typeof(preferences) = 'object'),
    CONSTRAINT profiles_sync_settings_object
        CHECK (jsonb_typeof(sync_settings) = 'object')
);

CREATE TABLE public.plaid_items (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES auth.users (id) ON DELETE CASCADE,
    plaid_item_id text NOT NULL,
    institution_id text,
    institution_name text,
    status text NOT NULL DEFAULT 'active',
    sync_cursor text,
    last_successful_sync_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT plaid_items_user_plaid_item_unique
        UNIQUE (user_id, plaid_item_id),
    CONSTRAINT plaid_items_id_user_unique
        UNIQUE (id, user_id)
);

CREATE TABLE public.accounts (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES auth.users (id) ON DELETE CASCADE,
    item_id uuid NOT NULL,
    plaid_account_id text NOT NULL,
    name text NOT NULL,
    official_name text,
    mask text,
    type text NOT NULL,
    subtype text,
    currency_code text,
    is_active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT accounts_item_owner_fk
        FOREIGN KEY (item_id, user_id)
        REFERENCES public.plaid_items (id, user_id)
        ON DELETE CASCADE,
    CONSTRAINT accounts_item_plaid_account_unique
        UNIQUE (item_id, plaid_account_id),
    CONSTRAINT accounts_id_item_user_unique
        UNIQUE (id, item_id, user_id)
);

CREATE TABLE public.transactions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES auth.users (id) ON DELETE CASCADE,
    item_id uuid NOT NULL,
    account_id uuid NOT NULL,
    plaid_transaction_id text NOT NULL,
    merchant text,
    amount numeric(14, 2) NOT NULL,
    currency_code text,
    transaction_date date NOT NULL,
    category text NOT NULL DEFAULT 'Unknown',
    pending boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT transactions_item_owner_fk
        FOREIGN KEY (item_id, user_id)
        REFERENCES public.plaid_items (id, user_id)
        ON DELETE CASCADE,
    CONSTRAINT transactions_account_item_owner_fk
        FOREIGN KEY (account_id, item_id, user_id)
        REFERENCES public.accounts (id, item_id, user_id)
        ON DELETE CASCADE,
    CONSTRAINT transactions_item_plaid_id_unique
        UNIQUE (item_id, plaid_transaction_id)
);

CREATE INDEX transactions_user_date_idx
    ON public.transactions (user_id, transaction_date DESC);

CREATE INDEX transactions_user_category_date_idx
    ON public.transactions (user_id, category, transaction_date DESC);

CREATE INDEX transactions_account_date_idx
    ON public.transactions (account_id, transaction_date DESC);

CREATE INDEX accounts_user_item_idx
    ON public.accounts (user_id, item_id);

CREATE INDEX plaid_items_user_status_idx
    ON public.plaid_items (user_id, status);

ALTER TABLE public.profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.plaid_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.accounts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.transactions ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.profiles FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.plaid_items FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.accounts FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.transactions FROM PUBLIC, anon, authenticated;

GRANT SELECT ON TABLE public.profiles TO authenticated;
GRANT INSERT (
    user_id,
    display_name,
    onboarding_complete,
    preferences,
    sync_settings
) ON TABLE public.profiles TO authenticated;
GRANT UPDATE (
    display_name,
    onboarding_complete,
    preferences,
    sync_settings
) ON TABLE public.profiles TO authenticated;

GRANT SELECT (
    id,
    user_id,
    plaid_item_id,
    institution_id,
    institution_name,
    status,
    last_successful_sync_at,
    created_at,
    updated_at
) ON TABLE public.plaid_items TO authenticated;
GRANT SELECT ON TABLE public.accounts TO authenticated;
GRANT SELECT ON TABLE public.transactions TO authenticated;
GRANT ALL ON TABLE
    public.profiles,
    public.plaid_items,
    public.accounts,
    public.transactions
TO service_role;

CREATE POLICY profiles_select_own
    ON public.profiles
    FOR SELECT
    TO authenticated
    USING ((SELECT auth.uid()) = user_id);

CREATE POLICY profiles_insert_own
    ON public.profiles
    FOR INSERT
    TO authenticated
    WITH CHECK ((SELECT auth.uid()) = user_id);

CREATE POLICY profiles_update_own
    ON public.profiles
    FOR UPDATE
    TO authenticated
    USING ((SELECT auth.uid()) = user_id)
    WITH CHECK ((SELECT auth.uid()) = user_id);

CREATE POLICY plaid_items_select_own
    ON public.plaid_items
    FOR SELECT
    TO authenticated
    USING ((SELECT auth.uid()) = user_id);

CREATE POLICY accounts_select_own
    ON public.accounts
    FOR SELECT
    TO authenticated
    USING ((SELECT auth.uid()) = user_id);

CREATE POLICY transactions_select_own
    ON public.transactions
    FOR SELECT
    TO authenticated
    USING ((SELECT auth.uid()) = user_id);

COMMIT;
