"""
Test suite for dashboard category grouping with Plaid and OlliDash categories.

This test verifies that:
1. OlliDash custom categories and Plaid categories group under the same parent
2. Financial totals are correct and consistent
3. Categories display with friendly names
4. Transaction-level details are preserved
"""

import unittest
from decimal import Decimal

from app.dashboard_repository import _get_grouping_category, _summarize_finances


class TestCategoryGrouping(unittest.TestCase):
    """Test _get_grouping_category function."""

    def test_ollidash_category_extraction(self):
        """Extract parent group from OlliDash hierarchical categories."""
        test_cases = [
            ({"custom_category": "Transportation > Public Transit", "category": None}, "Transportation"),
            ({"custom_category": "Food & Drink > Groceries", "category": None}, "Food & Drink"),
            ({"custom_category": "Housing & Home > Utilities", "category": None}, "Housing & Home"),
            ({"custom_category": "Income > Salary / Wages", "category": None}, "Income"),
        ]
        for row, expected in test_cases:
            with self.subTest(row=row):
                result = _get_grouping_category(row)
                self.assertEqual(result, expected, f"Failed for {row}")

    def test_plaid_to_ollidash_mapping(self):
        """Map Plaid primary categories to OlliDash parent groups."""
        test_cases = [
            ({"custom_category": None, "category": "TRANSPORTATION"}, "Transportation"),
            ({"custom_category": None, "category": "FOOD_AND_DRINK"}, "Food & Drink"),
            ({"custom_category": None, "category": "INCOME"}, "Income"),
            ({"custom_category": None, "category": "RENT_AND_UTILITIES"}, "Housing & Home"),
            ({"custom_category": None, "category": "MEDICAL"}, "Health & Wellness"),
            ({"custom_category": None, "category": "ENTERTAINMENT"}, "Lifestyle & Entertainment"),
            ({"custom_category": None, "category": "BANK_FEES"}, "Financial"),
            ({"custom_category": None, "category": "HOME_IMPROVEMENT"}, "Housing & Home"),
        ]
        for row, expected in test_cases:
            with self.subTest(row=row):
                result = _get_grouping_category(row)
                self.assertEqual(result, expected, f"Failed for {row}")

    def test_custom_override_takes_precedence(self):
        """Custom category takes precedence over Plaid category."""
        row = {
            "custom_category": "Transportation > Rideshare",
            "category": "FOOD_AND_DRINK",  # Different Plaid category
        }
        result = _get_grouping_category(row)
        self.assertEqual(result, "Transportation")

    def test_fallback_to_plaid(self):
        """Use Plaid category when custom is not set."""
        row = {
            "custom_category": None,
            "category": "TRANSPORTATION",
        }
        result = _get_grouping_category(row)
        self.assertEqual(result, "Transportation")


class TestSpendingSummaryWithMixedCategories(unittest.TestCase):
    """Test _summarize_finances with both Plaid and OlliDash categories."""

    def test_mixed_category_grouping_same_parent(self):
        """
        Transactions with Plaid TRANSPORTATION and custom Transportation categories
        should group under the same "Transportation" parent.
        """
        rows = [
            # Transaction 1: Plaid TRANSPORTATION (no custom override)
            (100, "TRANSPORTATION", None, None, "TRANSPORTATION", "TRANSPORTATION_GAS"),
            # Transaction 2: Custom Transportation override
            (50, "TRANSPORTATION", "Transportation > Public Transit", None, "TRANSPORTATION", "TRANSPORTATION_PUBLIC_TRANSIT"),
            # Transaction 3: Another Plaid TRANSPORTATION
            (75, "TRANSPORTATION", None, None, "TRANSPORTATION", "TRANSPORTATION_PARKING"),
        ]

        summary = _summarize_finances(rows)

        # Should have exactly one "Transportation" group
        self.assertEqual(len(summary["categories"]), 1)
        self.assertEqual(summary["categories"][0]["category"], "Transportation")

        # Total expenses should be 225 (100 + 50 + 75)
        self.assertEqual(summary["categories"][0]["expenses"], 225.0)
        self.assertEqual(summary["expenses"], 225.0)

    def test_different_parent_groups_separate(self):
        """Transactions in different parent groups should not combine."""
        rows = [
            # Transportation
            (100, "TRANSPORTATION", None, None, "TRANSPORTATION", "TRANSPORTATION_GAS"),
            # Food & Drink
            (50, "FOOD_AND_DRINK", None, None, "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES"),
            # Transportation with custom override (still Transportation parent)
            (25, "TRANSPORTATION", "Transportation > Rideshare", None, "TRANSPORTATION", "TRANSPORTATION_TAXIS_AND_RIDE_SHARES"),
        ]

        summary = _summarize_finances(rows)

        # Should have two groups
        self.assertEqual(len(summary["categories"]), 2)

        # Sort by category name for predictable order
        categories_by_name = {c["category"]: c for c in summary["categories"]}

        # Check Transportation total (100 + 25)
        self.assertEqual(categories_by_name["Transportation"]["expenses"], 125.0)

        # Check Food & Drink total
        self.assertEqual(categories_by_name["Food & Drink"]["expenses"], 50.0)

        # Total should be 175
        self.assertEqual(summary["expenses"], 175.0)

    def test_income_grouping(self):
        """Income transactions should group under Income parent regardless of category."""
        rows = [
            # Plaid INCOME
            (-2000, "INCOME", None, None, "INCOME", "INCOME_SALARY"),
            # Custom Income override
            (-500, "INCOME", "Income > Rental Income", None, "INCOME", "INCOME_RENTAL"),
        ]

        summary = _summarize_finances(rows)

        # Should have one Income group
        self.assertEqual(len(summary["categories"]), 1)
        self.assertEqual(summary["categories"][0]["category"], "Income")

        # Total income should be 2500 (absolute value: 2000 + 500)
        self.assertEqual(summary["categories"][0]["income"], 2500.0)
        self.assertEqual(summary["income"], 2500.0)

    def test_transfers_excluded(self):
        """Transfers should be excluded from spending summaries regardless of custom category."""
        rows = [
            # Plaid transfer - should be excluded
            (500, "TRANSFER_OUT", None, None, "TRANSFER_OUT", "TRANSFER_OUT_ACCOUNT_TRANSFER"),
            # Regular expense - should be included
            (100, "FOOD_AND_DRINK", None, None, "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES"),
        ]

        summary = _summarize_finances(rows)

        # Should have only one group (Food & Drink)
        self.assertEqual(len(summary["categories"]), 1)
        self.assertEqual(summary["categories"][0]["category"], "Food & Drink")

        # Only the regular expense should be counted
        self.assertEqual(summary["expenses"], 100.0)

    def test_refund_calculation_consistency(self):
        """Refunds should calculate correctly regardless of grouping."""
        rows = [
            # Expense
            (100, "FOOD_AND_DRINK", None, None, "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES"),
            # Refund (negative amount)
            (-30, "FOOD_AND_DRINK", "Food & Drink > Groceries", None, "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES"),
        ]

        summary = _summarize_finances(rows)

        # Should have one group
        self.assertEqual(len(summary["categories"]), 1)

        # Net expense should be 70 (100 - 30)
        self.assertEqual(summary["categories"][0]["expenses"], 100.0)
        self.assertEqual(summary["categories"][0]["refunds"], 30.0)
        self.assertEqual(summary["categories"][0]["net"], 70.0)

    def test_mixed_category_totals_match(self):
        """
        Test that mixed Plaid and OlliDash categories produce same total as pure Plaid.
        """
        # Set 1: All Plaid categories
        pure_plaid = [
            (100, "TRANSPORTATION", None, None, "TRANSPORTATION", "TRANSPORTATION_GAS"),
            (50, "TRANSPORTATION", None, None, "TRANSPORTATION", "TRANSPORTATION_PARKING"),
            (200, "FOOD_AND_DRINK", None, None, "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES"),
        ]
        summary1 = _summarize_finances(pure_plaid)
        total1 = summary1["expenses"]

        # Set 2: Mix of Plaid and OlliDash (same amounts)
        mixed = [
            (100, "TRANSPORTATION", None, None, "TRANSPORTATION", "TRANSPORTATION_GAS"),
            (50, "TRANSPORTATION", "Transportation > Parking & Tolls", None, "TRANSPORTATION", "TRANSPORTATION_PARKING"),
            (200, "FOOD_AND_DRINK", "Food & Drink > Groceries", None, "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES"),
        ]
        summary2 = _summarize_finances(mixed)
        total2 = summary2["expenses"]

        # Totals should match
        self.assertEqual(total1, total2)
        self.assertEqual(total1, 350.0)

    def test_custom_type_independent_of_category_grouping(self):
        """Transaction type overrides should not affect category grouping."""
        rows = [
            # Normal expense
            (100, "FOOD_AND_DRINK", None, None, "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES"),
            # Same category, but marked as refund (custom_type)
            (50, "FOOD_AND_DRINK", None, "refund", "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES"),
        ]

        summary = _summarize_finances(rows)

        # Should have one group
        self.assertEqual(len(summary["categories"]), 1)
        self.assertEqual(summary["categories"][0]["category"], "Food & Drink")

        # Should properly separate expenses and refunds
        self.assertEqual(summary["categories"][0]["expenses"], 100.0)
        self.assertEqual(summary["categories"][0]["refunds"], 50.0)


class TestEdgeCases(unittest.TestCase):
    """Test edge cases and boundary conditions."""

    def test_zero_amount_transactions_excluded(self):
        """Zero-amount transactions should be excluded."""
        rows = [
            (0, "TRANSPORTATION", None, None, "TRANSPORTATION", "TRANSPORTATION_GAS"),
            (100, "FOOD_AND_DRINK", None, None, "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES"),
        ]

        summary = _summarize_finances(rows)

        # Should have only one group
        self.assertEqual(len(summary["categories"]), 1)
        self.assertEqual(summary["categories"][0]["category"], "Food & Drink")

    def test_none_amounts_skipped(self):
        """None amounts should be safely skipped."""
        rows = [
            (None, "TRANSPORTATION", None, None, "TRANSPORTATION", "TRANSPORTATION_GAS"),
            (100, "FOOD_AND_DRINK", None, None, "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES"),
        ]

        summary = _summarize_finances(rows)

        # Should have only one group
        self.assertEqual(len(summary["categories"]), 1)
        self.assertEqual(summary["expenses"], 100.0)

    def test_decimal_precision(self):
        """Totals should maintain proper decimal precision."""
        rows = [
            (Decimal("10.50"), "TRANSPORTATION", None, None, "TRANSPORTATION", "TRANSPORTATION_GAS"),
            (Decimal("20.33"), "TRANSPORTATION", "Transportation > Parking & Tolls", None, "TRANSPORTATION", "TRANSPORTATION_PARKING"),
            (Decimal("5.17"), "TRANSPORTATION", None, None, "TRANSPORTATION", "TRANSPORTATION_PUBLIC_TRANSIT"),
        ]

        summary = _summarize_finances(rows)

        # Should sum to 36.00
        expected = 10.50 + 20.33 + 5.17
        self.assertAlmostEqual(summary["expenses"], expected, places=2)


if __name__ == "__main__":
    unittest.main()
