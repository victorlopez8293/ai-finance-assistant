import unittest
from decimal import Decimal

from app.transaction_classifier import ClassificationEvidence, classify_transaction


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
