BEGIN;

ALTER TABLE public.transactions
    ADD COLUMN custom_category text;

ALTER TABLE public.transactions
    ADD CONSTRAINT transactions_custom_category_allowed
    CHECK (
        custom_category IS NULL
        OR custom_category IN (
            'BANK_FEES',
            'ENTERTAINMENT',
            'FOOD_AND_DRINK',
            'GENERAL_MERCHANDISE',
            'GENERAL_SERVICES',
            'GOVERNMENT_AND_NON_PROFIT',
            'HOME_IMPROVEMENT',
            'INCOME',
            'LOAN_PAYMENTS',
            'MEDICAL',
            'PERSONAL_CARE',
            'RENT_AND_UTILITIES',
            'TRANSPORTATION',
            'TRAVEL',
            'TRANSFER_IN',
            'TRANSFER_OUT',
            'Unknown'
        )
    );

GRANT UPDATE (custom_category)
ON TABLE public.transactions
TO authenticated;

CREATE POLICY transactions_update_own_category
    ON public.transactions
    FOR UPDATE
    TO authenticated
    USING ((SELECT auth.uid()) = user_id)
    WITH CHECK ((SELECT auth.uid()) = user_id);

COMMIT;
