import unittest
from decimal import Decimal

from app.transaction_classifier import (
    ClassificationEvidence,
    classify_transaction,
    classify_transaction_batch,
)


class TransactionClassifierTests(unittest.TestCase):
    def classify(self, **overrides):
        values = {
            "amount": Decimal("25.00"),
            "plaid_category": "FOOD_AND_DRINK",
            "account_type": "depository",
            "account_subtype": "checking",
        }
        values.update(overrides)
        return classify_transaction(**values)

    def evidence(
        self,
        kind,
        *,
        source="plaid_metadata",
        confidence="high",
        counterpart_unique=False,
        counterpart_same_user=False,
        original_transaction_linked=False,
    ):
        return ClassificationEvidence(
            kind=kind,
            source=source,
            confidence=confidence,
            counterpart_unique=counterpart_unique,
            counterpart_same_user=counterpart_same_user,
            original_transaction_linked=original_transaction_linked,
        )

    def test_checking_purchase_is_expense_with_verified_evidence(self):
        result = self.classify(evidence=self.evidence("expense"))

        self.assertEqual(result.flow_type, "expense")
        self.assertEqual(result.balance_sheet_side, "asset")
        self.assertEqual(result.balance_sheet_effect, "asset_decrease")
        self.assertTrue(result.included_in_spending)
        self.assertFalse(result.needs_review)

    def test_unknown_checking_withdrawal_needs_review(self):
        result = self.classify()

        self.assertEqual(result.flow_type, "ambiguous")
        self.assertEqual(result.candidate_flow_type, "expense")
        self.assertEqual(result.reason_code, "INSUFFICIENT_CLASSIFICATION_EVIDENCE")
        self.assertTrue(result.needs_review)
        self.assertFalse(result.included_in_spending)

    def test_unknown_checking_deposit_needs_review(self):
        result = self.classify(amount=-50, plaid_category="Unknown")

        self.assertEqual(result.flow_type, "ambiguous")
        self.assertIsNone(result.candidate_flow_type)
        self.assertTrue(result.needs_review)
        self.assertFalse(result.included_in_income)
        self.assertFalse(result.included_in_refunds)

    def test_checking_to_savings_requires_unique_same_user_match(self):
        evidence = self.evidence(
            "transfer",
            source="matched_ledger",
            counterpart_unique=True,
            counterpart_same_user=True,
        )
        outflow = self.classify(
            amount=100,
            plaid_category="TRANSFER_OUT",
            account_subtype="checking",
            evidence=evidence,
        )
        inflow = self.classify(
            amount=-100,
            plaid_category="TRANSFER_IN",
            account_subtype="savings",
            evidence=evidence,
        )

        self.assertEqual(outflow.flow_type, "transfer")
        self.assertEqual(inflow.flow_type, "transfer")
        self.assertFalse(outflow.included_in_spending)
        self.assertFalse(inflow.included_in_income)

    def test_checking_to_credit_card_payment_avoids_duplicate_spending(self):
        evidence = self.evidence(
            "payment",
            source="matched_ledger",
            counterpart_unique=True,
            counterpart_same_user=True,
        )
        checking = self.classify(
            amount=300,
            plaid_category="LOAN_PAYMENTS",
            evidence=evidence,
        )
        credit_card = self.classify(
            amount=-300,
            plaid_category="LOAN_PAYMENTS",
            account_type="credit",
            account_subtype="credit card",
            evidence=evidence,
        )

        self.assertEqual(checking.flow_type, "payment")
        self.assertEqual(credit_card.flow_type, "payment")
        self.assertFalse(checking.included_in_spending)
        self.assertFalse(credit_card.included_in_refunds)

    def test_credit_card_purchase_is_expense_with_verified_evidence(self):
        result = self.classify(
            account_type="credit",
            account_subtype="credit card",
            amount=64.54,
            evidence=self.evidence("expense"),
        )

        self.assertEqual(result.flow_type, "expense")
        self.assertEqual(result.balance_sheet_side, "liability")
        self.assertEqual(result.balance_sheet_effect, "liability_increase")
        self.assertTrue(result.included_in_spending)

    def test_credit_card_payment_received_requires_payment_evidence(self):
        result = self.classify(
            account_type="credit",
            account_subtype="credit card",
            amount=-300,
            plaid_category="LOAN_PAYMENTS",
            evidence=self.evidence(
                "payment",
                source="matched_ledger",
                counterpart_unique=True,
                counterpart_same_user=True,
            ),
        )

        self.assertEqual(result.flow_type, "payment")
        self.assertFalse(result.included_in_refunds)

    def test_unmatched_credit_card_payment_candidate_needs_review(self):
        result = self.classify(
            account_type="credit",
            account_subtype="credit card",
            amount=-300,
            plaid_category="LOAN_PAYMENTS",
        )

        self.assertEqual(result.flow_type, "ambiguous")
        self.assertEqual(result.candidate_flow_type, "payment")
        self.assertTrue(result.needs_review)
        self.assertFalse(result.included_in_refunds)

    def test_unique_robinhood_card_payment_pair_is_spending_neutral(self):
        payment = {
            "id": "card-payment",
            "item_id": "robinhood",
            "account_id": "robinhood-card",
            "amount": -300,
            "date": "2026-12-12",
            "merchant": None,
            "plaid_category": "LOAN_PAYMENTS",
            "account_type": "credit",
            "account_subtype": "credit card",
            "pending": False,
        }
        counterpart = {
            "id": "bank-payment",
            "item_id": "bank",
            "account_id": "checking",
            "amount": 300,
            "date": "2026-12-12",
            "merchant": "ROBINHOOD PAYMENT",
            "plaid_category": "LOAN_PAYMENTS",
            "account_type": "depository",
            "account_subtype": "checking",
            "pending": False,
        }

        card_result, bank_result = classify_transaction_batch(
            [payment, counterpart]
        )

        for result in (card_result, bank_result):
            self.assertEqual(result.flow_type, "payment")
            self.assertFalse(result.included_in_spending)
            self.assertFalse(result.included_in_refunds)
            self.assertFalse(result.included_in_income)
            self.assertFalse(result.needs_review)

    def test_unmatched_robinhood_card_payment_requires_review(self):
        [result] = classify_transaction_batch([{
            "id": "card-payment",
            "item_id": "robinhood",
            "account_id": "robinhood-card",
            "amount": -300,
            "date": "2026-12-12",
            "merchant": None,
            "plaid_category": "LOAN_PAYMENTS",
            "account_type": "credit",
            "account_subtype": "credit card",
            "pending": False,
        }])

        self.assertEqual(result.flow_type, "ambiguous")
        self.assertEqual(result.candidate_flow_type, "payment")
        self.assertTrue(result.needs_review)

    def test_pending_card_payment_pair_requires_review_on_both_sides(self):
        rows = [
            {
                "item_id": "robinhood",
                "account_id": "card",
                "amount": -300,
                "date": "2026-12-12",
                "plaid_category": "LOAN_PAYMENTS",
                "account_type": "credit",
                "account_subtype": "credit card",
                "pending": True,
            },
            {
                "item_id": "bank",
                "account_id": "checking",
                "amount": 300,
                "date": "2026-12-12",
                "plaid_category": "LOAN_PAYMENTS",
                "account_type": "depository",
                "account_subtype": "checking",
                "pending": False,
            },
        ]

        results = classify_transaction_batch(rows)

        self.assertTrue(all(result.flow_type == "ambiguous" for result in results))
        self.assertTrue(all(result.needs_review for result in results))

    def test_robinhood_purchase_is_expense_from_plaid_category(self):
        [result] = classify_transaction_batch([{
            "amount": 88.33,
            "merchant": "Target",
            "plaid_category": "GENERAL_MERCHANDISE",
            "account_type": "credit",
            "account_subtype": "credit card",
            "pending": False,
        }])

        self.assertEqual(result.flow_type, "expense")
        self.assertTrue(result.included_in_spending)
        self.assertFalse(result.needs_review)

    def test_preserved_expense_rules_override_payment_and_transfer_candidates(self):
        rows = [
            {
                "amount": 250,
                "merchant": "PENNYMAC MORTGAGE",
                "plaid_category": "LOAN_PAYMENTS",
                "account_type": "depository",
                "account_subtype": "checking",
                "pending": False,
            },
            {
                "amount": 175,
                "merchant": "ZELLE CHILD SUPPORT",
                "plaid_category": "TRANSFER_OUT",
                "account_type": "depository",
                "account_subtype": "checking",
                "pending": False,
            },
        ]

        results = classify_transaction_batch(rows)

        self.assertTrue(all(result.flow_type == "expense" for result in results))
        self.assertTrue(all(result.included_in_spending for result in results))

    def test_brokerage_contribution_pair_is_transfer_and_neutral(self):
        rows = [
            {
                "item_id": "checking",
                "account_id": "checking-account",
                "amount": 500,
                "date": "2026-12-10",
                "merchant": "ROBINHOOD CONTRIBUTION",
                "plaid_category": "TRANSFER_OUT",
                "account_type": "depository",
                "account_subtype": "checking",
                "pending": False,
            },
            {
                "item_id": "brokerage",
                "account_id": "brokerage-account",
                "amount": -500,
                "date": "2026-12-10",
                "merchant": "ACH CONTRIBUTION",
                "plaid_category": "TRANSFER_IN",
                "account_type": "investment",
                "account_subtype": "brokerage",
                "pending": False,
            },
        ]

        for result in classify_transaction_batch(rows):
            self.assertEqual(result.flow_type, "transfer")
            self.assertFalse(result.included_in_spending)
            self.assertFalse(result.included_in_income)

    def test_paycheck_and_genuine_refund_keep_their_flows(self):
        rows = [
            {
                "amount": -2500,
                "merchant": "EMPLOYER PAYROLL",
                "plaid_category": "INCOME",
                "account_type": "depository",
                "account_subtype": "checking",
                "pending": False,
            },
            {
                "amount": -42,
                "merchant": "Merchant refund",
                "plaid_category": "GENERAL_MERCHANDISE",
                "account_type": "credit",
                "account_subtype": "credit card",
                "pending": False,
            },
        ]

        income, refund = classify_transaction_batch(rows)

        self.assertEqual(income.flow_type, "income")
        self.assertTrue(income.included_in_income)
        self.assertEqual(refund.flow_type, "refund")
        self.assertTrue(refund.included_in_refunds)

    def test_custom_override_changes_display_without_changing_flow(self):
        [result] = classify_transaction_batch([{
            "amount": 50,
            "merchant": "PENNYMAC MORTGAGE",
            "plaid_category": "LOAN_PAYMENTS",
            "custom_category": "HOME_IMPROVEMENT",
            "account_type": "depository",
            "account_subtype": "checking",
            "pending": False,
        }])

        self.assertEqual(result.flow_type, "expense")
        self.assertEqual(result.display_category, "HOME_IMPROVEMENT")

    def test_zelle_rental_transfer_can_be_corrected_to_income(self):
        [result] = classify_transaction_batch([{
            "amount": -1500,
            "merchant": "ZELLE FROM TENANT",
            "plaid_category": "TRANSFER_IN",
            "custom_category": "RENTAL_INCOME",
            "custom_flow_type": "income",
            "account_type": "depository",
            "account_subtype": "checking",
            "pending": False,
        }])

        self.assertEqual(result.automatic_flow_type, "ambiguous")
        self.assertEqual(result.custom_flow_type, "income")
        self.assertEqual(result.flow_type, "income")
        self.assertEqual(result.display_category, "RENTAL_INCOME")
        self.assertTrue(result.included_in_income)
        self.assertFalse(result.needs_review)
        self.assertEqual(result.automatic_reason_code, "INSUFFICIENT_CLASSIFICATION_EVIDENCE")

    def test_child_support_remains_a_budgeting_expense(self):
        [result] = classify_transaction_batch([{
            "amount": 700,
            "merchant": "ZELLE CHILD SUPPORT",
            "plaid_category": "TRANSFER_OUT",
            "custom_category": "FAMILY_EXPENSES_CHILD_SUPPORT",
            "account_type": "depository",
            "account_subtype": "checking",
            "pending": False,
        }])

        self.assertEqual(result.automatic_flow_type, "expense")
        self.assertEqual(result.flow_type, "expense")
        self.assertEqual(result.display_category, "FAMILY_EXPENSES_CHILD_SUPPORT")
        self.assertTrue(result.included_in_spending)

    def test_user_can_confirm_child_support_as_expense(self):
        [result] = classify_transaction_batch([{
            "amount": 700,
            "merchant": "ZELLE PAYMENT",
            "plaid_category": "TRANSFER_OUT",
            "custom_category": "FAMILY_EXPENSES_CHILD_SUPPORT",
            "custom_flow_type": "expense",
            "account_type": "depository",
            "account_subtype": "checking",
            "pending": False,
        }])

        self.assertEqual(result.automatic_flow_type, "ambiguous")
        self.assertEqual(result.flow_type, "expense")
        self.assertTrue(result.included_in_spending)

    def test_matched_credit_card_payment_rejects_totals_correction(self):
        rows = [
            {
                "id": "card-payment",
                "item_id": "card",
                "account_id": "card-account",
                "amount": -300,
                "date": "2026-12-12",
                "merchant": None,
                "plaid_category": "LOAN_PAYMENTS",
                "custom_flow_type": "expense",
                "account_type": "credit",
                "account_subtype": "credit card",
                "pending": False,
            },
            {
                "id": "bank-payment",
                "item_id": "bank",
                "account_id": "checking-account",
                "amount": 300,
                "date": "2026-12-12",
                "merchant": "CREDIT CARD PAYMENT",
                "plaid_category": "LOAN_PAYMENTS",
                "custom_flow_type": "expense",
                "account_type": "depository",
                "account_subtype": "checking",
                "pending": False,
            },
        ]

        results = classify_transaction_batch(rows)

        for result in results:
            self.assertEqual(result.automatic_flow_type, "payment")
            self.assertEqual(result.flow_type, "payment")
            self.assertEqual(
                result.reason_code,
                "CUSTOM_FLOW_BLOCKED_BY_MATCHED_TRANSACTION",
            )
            self.assertTrue(result.needs_review)
            self.assertFalse(result.included_in_spending)
            self.assertFalse(result.included_in_income)
            self.assertFalse(result.included_in_refunds)

    def test_matched_internal_transfer_rejects_totals_correction(self):
        rows = [
            {
                "id": "transfer-out",
                "item_id": "checking",
                "account_id": "checking-account",
                "amount": 500,
                "date": "2026-12-12",
                "plaid_category": "TRANSFER_OUT",
                "custom_flow_type": "expense",
                "account_type": "depository",
                "account_subtype": "checking",
                "pending": False,
            },
            {
                "id": "transfer-in",
                "item_id": "savings",
                "account_id": "savings-account",
                "amount": -500,
                "date": "2026-12-12",
                "plaid_category": "TRANSFER_IN",
                "custom_flow_type": "income",
                "account_type": "depository",
                "account_subtype": "savings",
                "pending": False,
            },
        ]

        results = classify_transaction_batch(rows)

        for result in results:
            self.assertEqual(result.automatic_flow_type, "transfer")
            self.assertEqual(result.flow_type, "transfer")
            self.assertEqual(
                result.reason_code,
                "CUSTOM_FLOW_BLOCKED_BY_MATCHED_TRANSACTION",
            )
            self.assertFalse(result.included_in_spending)
            self.assertFalse(result.included_in_income)

    def test_atm_withdrawal_without_flow_confirmation_needs_review(self):
        [result] = classify_transaction_batch([{
            "amount": 80,
            "merchant": "ATM WITHDRAWAL",
            "plaid_category": "TRANSFER_OUT",
            "account_type": "depository",
            "account_subtype": "checking",
            "pending": False,
        }])

        self.assertEqual(result.flow_type, "ambiguous")
        self.assertEqual(result.candidate_flow_type, "transfer")
        self.assertTrue(result.needs_review)
        self.assertFalse(result.included_in_spending)

    def test_pending_flow_correction_remains_excluded(self):
        [result] = classify_transaction_batch([{
            "amount": -1500,
            "merchant": "ZELLE FROM TENANT",
            "plaid_category": "TRANSFER_IN",
            "custom_flow_type": "income",
            "account_type": "depository",
            "account_subtype": "checking",
            "pending": True,
        }])

        self.assertEqual(result.custom_flow_type, "income")
        self.assertEqual(result.automatic_flow_type, "ambiguous")
        self.assertEqual(result.flow_type, "ambiguous")
        self.assertTrue(result.needs_review)
        self.assertFalse(result.included_in_income)

    def test_resetting_flow_correction_restores_automatic_result(self):
        transaction = {
            "amount": -1500,
            "merchant": "EMPLOYER PAYROLL",
            "plaid_category": "INCOME",
            "custom_flow_type": "transfer",
            "account_type": "depository",
            "account_subtype": "checking",
            "pending": False,
        }
        [overridden] = classify_transaction_batch([transaction])
        [automatic] = classify_transaction_batch([
            {**transaction, "custom_flow_type": None}
        ])

        self.assertEqual(overridden.flow_type, "transfer")
        self.assertFalse(overridden.included_in_income)
        self.assertEqual(automatic.automatic_flow_type, "income")
        self.assertEqual(automatic.flow_type, "income")
        self.assertTrue(automatic.included_in_income)

    def test_invalid_direction_correction_fails_closed_to_review(self):
        result = self.classify(
            amount=2500,
            plaid_category="INCOME",
            custom_flow_type="income",
        )

        self.assertEqual(result.flow_type, "ambiguous")
        self.assertEqual(result.reason_code, "CUSTOM_FLOW_DIRECTION_CONFLICT")
        self.assertFalse(result.included_in_income)
        self.assertTrue(result.needs_review)

    def test_invalid_custom_flow_type_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unsupported custom transaction flow type"):
            self.classify(custom_flow_type="savings")

    def test_genuine_merchant_refund_requires_linked_original(self):
        result = self.classify(
            account_type="credit",
            account_subtype="credit card",
            amount=-42,
            evidence=self.evidence(
                "refund",
                source="transaction_link",
                original_transaction_linked=True,
            ),
        )

        self.assertEqual(result.flow_type, "refund")
        self.assertTrue(result.included_in_refunds)
        self.assertFalse(result.needs_review)

    def test_unknown_credit_card_credit_needs_review(self):
        result = self.classify(
            account_type="credit",
            account_subtype="credit card",
            amount=-42,
            plaid_category="GENERAL_MERCHANDISE",
        )

        self.assertEqual(result.flow_type, "ambiguous")
        self.assertEqual(result.candidate_flow_type, "expense")
        self.assertFalse(result.included_in_refunds)

    def test_income_requires_verified_depository_inflow(self):
        result = self.classify(
            amount=-2500,
            plaid_category="INCOME",
            evidence=self.evidence("income"),
        )

        self.assertEqual(result.flow_type, "income")
        self.assertTrue(result.included_in_income)

    def test_income_direction_conflict_needs_review(self):
        result = self.classify(
            amount=2500,
            plaid_category="INCOME",
            evidence=self.evidence("income"),
        )

        self.assertEqual(result.flow_type, "ambiguous")
        self.assertEqual(result.reason_code, "EVIDENCE_CONTEXT_CONFLICT")
        self.assertFalse(result.included_in_income)

    def test_same_amount_and_date_without_unique_pair_cannot_confirm_transfer(self):
        evidence = self.evidence(
            "transfer",
            source="matched_ledger",
            counterpart_unique=False,
            counterpart_same_user=True,
        )
        first = self.classify(
            amount=100,
            plaid_category="TRANSFER_OUT",
            evidence=evidence,
        )
        second = self.classify(
            amount=-100,
            plaid_category="TRANSFER_IN",
            account_subtype="savings",
            evidence=evidence,
        )

        self.assertEqual(first.flow_type, "ambiguous")
        self.assertEqual(second.flow_type, "ambiguous")
        self.assertTrue(first.needs_review)
        self.assertTrue(second.needs_review)

    def test_transfer_category_alone_is_not_confirmed(self):
        result = self.classify(amount=100, plaid_category="TRANSFER_OUT")

        self.assertEqual(result.flow_type, "ambiguous")
        self.assertEqual(result.candidate_flow_type, "transfer")

    def test_same_user_flag_is_required_for_transfer_confirmation(self):
        result = self.classify(
            amount=100,
            plaid_category="TRANSFER_OUT",
            evidence=self.evidence(
                "transfer",
                source="matched_ledger",
                counterpart_unique=True,
                counterpart_same_user=False,
            ),
        )

        self.assertEqual(result.flow_type, "ambiguous")
        self.assertEqual(result.reason_code, "EVIDENCE_CONTEXT_CONFLICT")

    def test_transfer_cannot_be_confirmed_from_unmatched_metadata(self):
        with self.assertRaisesRegex(ValueError, "matched ledger data"):
            self.evidence(
                "transfer",
                source="plaid_metadata",
                counterpart_unique=True,
                counterpart_same_user=True,
            )

    def test_custom_category_changes_display_but_not_flow_evidence(self):
        result = self.classify(
            amount=75,
            plaid_category="GENERAL_MERCHANDISE",
            custom_category="LOAN_PAYMENTS",
        )

        self.assertEqual(result.display_category, "LOAN_PAYMENTS")
        self.assertEqual(result.effective_category, "LOAN_PAYMENTS")
        self.assertEqual(result.candidate_flow_type, "expense")
        self.assertEqual(result.flow_type, "ambiguous")
        self.assertFalse(result.included_in_spending)

    def test_pending_transaction_stays_ambiguous_even_with_evidence(self):
        result = self.classify(
            pending=True,
            evidence=self.evidence("expense"),
        )

        self.assertEqual(result.flow_type, "ambiguous")
        self.assertEqual(result.confidence, "low")
        self.assertEqual(result.reason_code, "PENDING_TRANSACTION_NOT_CONFIRMED")
        self.assertFalse(result.included_in_spending)

    def test_zero_amount_is_safe_and_not_reviewable_for_totals(self):
        result = self.classify(
            amount=0,
            plaid_category="Unknown",
            evidence=self.evidence("expense"),
        )

        self.assertEqual(result.flow_type, "not_evaluated")
        self.assertEqual(result.balance_sheet_effect, "none")
        self.assertFalse(result.needs_review)
        self.assertFalse(result.included_in_spending)

    def test_missing_account_type_is_not_evaluated(self):
        result = self.classify(
            amount=20,
            account_type=None,
            evidence=self.evidence("expense"),
        )

        self.assertEqual(result.flow_type, "not_evaluated")
        self.assertEqual(result.reason_code, "MISSING_ACCOUNT_TYPE")
        self.assertTrue(result.needs_review)

    def test_unsupported_account_type_is_not_evaluated(self):
        result = self.classify(
            amount=20,
            account_type="unsupported",
            evidence=self.evidence("expense"),
        )

        self.assertEqual(result.flow_type, "not_evaluated")
        self.assertEqual(result.balance_sheet_side, "ambiguous")
        self.assertTrue(result.needs_review)

    def test_medium_confidence_evidence_does_not_confirm(self):
        result = self.classify(
            evidence=self.evidence("expense", confidence="medium")
        )

        self.assertEqual(result.flow_type, "ambiguous")
        self.assertEqual(result.reason_code, "EVIDENCE_NOT_RELIABLE")
        self.assertFalse(result.included_in_spending)

    def test_unlinked_refund_evidence_is_rejected(self):
        result = self.classify(
            amount=-25,
            evidence=self.evidence("refund", source="transaction_link"),
        )

        self.assertEqual(result.flow_type, "ambiguous")
        self.assertEqual(result.reason_code, "EVIDENCE_CONTEXT_CONFLICT")

    def test_invalid_evidence_type_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Evidence must be"):
            self.classify(evidence="expense")

    def test_invalid_structured_evidence_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unsupported evidence source"):
            ClassificationEvidence(kind="expense", source="merchant_specific_rule")

    def test_invalid_amount_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "amount must be numeric"):
            self.classify(amount=True)


if __name__ == "__main__":
    unittest.main()
