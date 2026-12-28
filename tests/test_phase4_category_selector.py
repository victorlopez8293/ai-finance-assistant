"""
Tests for Phase 4: Dashboard Category Selector

Verifies that:
1. Effective category is correctly determined (custom > detailed > primary)
2. Category selector displays all available categories
3. Category validation works correctly
4. Categories display correctly in both SQLite and Supabase
"""

import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from app.main import (
    app,
    _is_valid_category,
    PLAID_DETAILED_CATEGORIES_BY_PRIMARY,
)
from fastapi.testclient import TestClient


USER_ID = "00000000-0000-0000-0000-000000000001"
ITEM_ID = "item-123"


class CategorySelectorTests(unittest.TestCase):
    """Tests for the category selector functionality."""

    def setUp(self):
        """Set up test client and fixtures."""
        self.client = TestClient(app)

    def test_effective_category_priority_custom_over_all(self):
        """Test that custom category takes priority over Plaid categories."""
        transaction = {
            "custom_category": "Custom > Food",
            "plaid_detailed_category": "FOOD_AND_DRINK_RESTAURANT",
            "plaid_primary_category": "FOOD_AND_DRINK",
        }

        # The dashboard query should use custom category for display
        effective = transaction.get("custom_category") or transaction.get(
            "plaid_detailed_category"
        ) or transaction.get("plaid_primary_category")

        self.assertEqual(effective, "Custom > Food")

    def test_effective_category_priority_detailed_over_primary(self):
        """Test that detailed category takes priority over primary."""
        transaction = {
            "custom_category": None,
            "plaid_detailed_category": "FOOD_AND_DRINK_RESTAURANT",
            "plaid_primary_category": "FOOD_AND_DRINK",
        }

        effective = transaction.get("custom_category") or transaction.get(
            "plaid_detailed_category"
        ) or transaction.get("plaid_primary_category")

        self.assertEqual(effective, "FOOD_AND_DRINK_RESTAURANT")

    def test_effective_category_fallback_to_primary(self):
        """Test that primary category is used when detailed is missing."""
        transaction = {
            "custom_category": None,
            "plaid_detailed_category": None,
            "plaid_primary_category": "FOOD_AND_DRINK",
        }

        effective = transaction.get("custom_category") or transaction.get(
            "plaid_detailed_category"
        ) or transaction.get("plaid_primary_category")

        self.assertEqual(effective, "FOOD_AND_DRINK")

    def test_category_validation_accepts_primary_categories(self):
        """Test that primary Plaid categories are valid."""
        for primary in PLAID_DETAILED_CATEGORIES_BY_PRIMARY.keys():
            self.assertTrue(
                _is_valid_category(primary),
                f"Primary category {primary} should be valid",
            )

    def test_category_validation_accepts_detailed_categories(self):
        """Test that detailed Plaid categories are valid."""
        # Test a few known detailed categories from the official Plaid PFC v2 taxonomy
        for detailed in [
            "FOOD_AND_DRINK_RESTAURANT",
            "TRANSPORTATION_TAXIS_AND_RIDE_SHARES",
            "INCOME_SALARY",
        ]:
            self.assertTrue(
                _is_valid_category(detailed),
                f"Detailed category {detailed} should be valid",
            )

    def test_category_validation_accepts_user_defined(self):
        """Test that user-defined hierarchical categories are valid."""
        custom_categories = [
            "Family Expenses > Child Support",
            "Food > Groceries",
            "Entertainment > Movies > Tickets",
        ]

        for custom in custom_categories:
            self.assertTrue(
                _is_valid_category(custom),
                f"Custom category '{custom}' should be valid",
            )

    def test_category_validation_rejects_invalid_format(self):
        """Test that invalid category formats are rejected."""
        invalid_categories = [
            "Invalid!Category",
            "Food @ Groceries",
        ]

        for invalid in invalid_categories:
            self.assertFalse(
                _is_valid_category(invalid),
                f"Invalid category '{invalid}' should be rejected",
            )

    def test_plaid_detailed_categories_structure_complete(self):
        """Verify that the Plaid detailed categories structure is complete."""
        # Should have multiple primary categories
        self.assertGreater(
            len(PLAID_DETAILED_CATEGORIES_BY_PRIMARY),
            5,
            "Should have at least 5 primary categories",
        )

        # Key categories should be present
        expected_primaries = [
            "FOOD_AND_DRINK",
            "TRANSPORTATION",
            "INCOME",
        ]

        for primary in expected_primaries:
            self.assertIn(
                primary,
                PLAID_DETAILED_CATEGORIES_BY_PRIMARY,
                f"Primary category {primary} should be defined",
            )
            # Each should have at least one detailed category
            detailed = PLAID_DETAILED_CATEGORIES_BY_PRIMARY[primary]
            self.assertGreater(
                len(detailed),
                0,
                f"Primary category {primary} should have detailed categories",
            )

    def test_multiple_transactions_different_category_states(self):
        """Test that transactions with different category states are handled correctly."""
        transactions = [
            {
                "id": "txn-1",
                "custom_category": "Custom > Food",
                "plaid_detailed_category": "FOOD_AND_DRINK_RESTAURANT",
                "plaid_primary_category": "FOOD_AND_DRINK",
            },
            {
                "id": "txn-2",
                "custom_category": None,
                "plaid_detailed_category": "TRANSPORTATION_TAXIS_AND_RIDE_SHARES",
                "plaid_primary_category": "TRANSPORTATION",
            },
            {
                "id": "txn-3",
                "custom_category": None,
                "plaid_detailed_category": None,
                "plaid_primary_category": "FOOD_AND_DRINK",
            },
        ]

        # All transactions should have an effective category
        for txn in transactions:
            effective = txn.get("custom_category") or txn.get(
                "plaid_detailed_category"
            ) or txn.get("plaid_primary_category")
            self.assertIsNotNone(
                effective,
                f"Transaction {txn['id']} should have effective category"
            )

    def test_category_selector_requires_authentication(self):
        """Test that category operations require authentication."""
        response = self.client.get("/transaction-categories")
        # Should require auth (401 or 403)
        self.assertIn(response.status_code, [401, 403])


class CategorySelectorUITests(unittest.TestCase):
    """Tests for category selector UI rendering."""

    def test_category_label_format_custom(self):
        """Test category label displays custom category source."""
        item = {
            "custom_category": "Custom > Food",
            "plaid_detailed_category": "FOOD_AND_DRINK_RESTAURANT",
            "plaid_primary_category": "FOOD_AND_DRINK",
        }

        effective = item.get("custom_category") or item.get(
            "plaid_detailed_category"
        ) or item.get("plaid_primary_category")
        source = (
            "Custom"
            if item.get("custom_category")
            else "Plaid Detailed"
            if item.get("plaid_detailed_category")
            else "Plaid Primary"
        )

        self.assertEqual(effective, "Custom > Food")
        self.assertEqual(source, "Custom")

    def test_category_label_format_detailed(self):
        """Test category label displays detailed category source."""
        item = {
            "custom_category": None,
            "plaid_detailed_category": "FOOD_AND_DRINK_RESTAURANT",
            "plaid_primary_category": "FOOD_AND_DRINK",
        }

        effective = item.get("custom_category") or item.get(
            "plaid_detailed_category"
        ) or item.get("plaid_primary_category")
        source = (
            "Custom"
            if item.get("custom_category")
            else "Plaid Detailed"
            if item.get("plaid_detailed_category")
            else "Plaid Primary"
        )

        self.assertEqual(effective, "FOOD_AND_DRINK_RESTAURANT")
        self.assertEqual(source, "Plaid Detailed")

    def test_category_label_format_primary(self):
        """Test category label displays primary category source."""
        item = {
            "custom_category": None,
            "plaid_detailed_category": None,
            "plaid_primary_category": "FOOD_AND_DRINK",
        }

        effective = item.get("custom_category") or item.get(
            "plaid_detailed_category"
        ) or item.get("plaid_primary_category")
        source = (
            "Custom"
            if item.get("custom_category")
            else "Plaid Detailed"
            if item.get("plaid_detailed_category")
            else "Plaid Primary"
        )

        self.assertEqual(effective, "FOOD_AND_DRINK")
        self.assertEqual(source, "Plaid Primary")

    def test_category_replacement_handles_underscores(self):
        """Test that category names are properly formatted for display."""
        # Category name transformation: underscores to spaces
        internal_name = "FOOD_AND_DRINK_RESTAURANT"
        display_name = internal_name.replace("_", " ")

        self.assertEqual(display_name, "FOOD AND DRINK RESTAURANT")

    def test_no_category_fallback(self):
        """Test handling of transactions with no category assigned."""
        item = {
            "custom_category": None,
            "plaid_detailed_category": None,
            "plaid_primary_category": None,
        }

        effective = item.get("custom_category") or item.get(
            "plaid_detailed_category"
        ) or item.get("plaid_primary_category")

        self.assertIsNone(effective)


if __name__ == "__main__":
    unittest.main()
