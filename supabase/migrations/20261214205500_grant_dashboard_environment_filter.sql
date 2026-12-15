BEGIN;

GRANT SELECT (environment)
ON TABLE public.plaid_items
TO authenticated;

COMMIT;
