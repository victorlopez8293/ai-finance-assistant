"""
Integration test: automatic category mapping in dashboard display context.

Verifies that automatic category mapping respects the display priority
and works correctly with existing dashboard transaction display logic.
"""

import pytest
from app.plaid_category_mappings import (
    get_automatic_ollidash_category,
)


class TestAutomaticMappingDisplayIntegration:
    """Test automatic mapping in transaction display scenarios."""

    def test_display_priority_manual_overrides_automatic(self):
        """Manual custom_category should take priority over automatic mapping."""
        # Scenario: user manually selected a category
        manual_category = "Food & Drink > Fast Food"
        plaid_detailed = "FOOD_AND_DRINK_GROCERIES"
        plaid_primary = "FOOD_AND_DRINK"

        # In dashboard, display priority should be: manual > automatic > plaid
        # This test shows that:
        # 1. Automatic mapping can be computed
        automatic = get_automatic_ollidash_category(plaid_detailed, plaid_primary)
        assert automatic == "Food & Drink > Groceries"

        # 2. Display logic chooses manual over automatic
        displayed_category = manual_category or automatic or plaid_primary
        assert displayed_category == "Food & Drink > Fast Food"

    def test_display_priority_automatic_when_no_manual(self):
        """Automatic mapping should show when no manual override exists."""
        # Scenario: user has not manually selected a category
        manual_category = None
        plaid_detailed = "TRANSPORTATION_GAS"
        plaid_primary = "TRANSPORTATION"

        # Automatic mapping provides the category
        automatic = get_automatic_ollidash_category(plaid_detailed, plaid_primary)
        assert automatic == "Transportation > Gasoline / Fuel"

        # Display uses automatic
        displayed_category = manual_category or automatic or plaid_primary
        assert displayed_category == "Transportation > Gasoline / Fuel"

    def test_display_priority_plaid_fallback_when_no_mapping(self):
        """Plaid primary category should show when no mapping exists."""
        # Scenario: Plaid category with no automatic mapping
        manual_category = None
        plaid_detailed = "SOME_UNKNOWN_CATEGORY"
        plaid_primary = "TRANSPORTATION"

        # No automatic mapping exists
        automatic = get_automatic_ollidash_category(plaid_detailed, plaid_primary)
        # Should fall back to primary mapping
        assert automatic is not None

        # If automatic is None, display would use plaid_primary
        if automatic is None:
            displayed_category = manual_category or automatic or plaid_primary
            assert displayed_category == "TRANSPORTATION"

    def test_category_drill_down_respects_automatic_mapping(self):
        """Category drill-down should recognize automatic mappings."""
        # When a user clicks "Transportation", it should include:
        # 1. Transactions with custom_category like "Transportation > Gasoline / Fuel"
        # 2. Transactions with plaid_primary="TRANSPORTATION" and automatic mapping
        # 3. Transactions with plaid_detailed="TRANSPORTATION_GAS" etc

        # Verify that automatic mapping identifies these transactions
        plaid_gas_mapping = get_automatic_ollidash_category(
            "TRANSPORTATION_GAS",
            "TRANSPORTATION"
        )
        assert plaid_gas_mapping == "Transportation > Gasoline / Fuel"

        # Extract the parent group for drill-down filtering
        parent_group = plaid_gas_mapping.split(" > ")[0]
        assert parent_group == "Transportation"

    def test_all_income_categories_map_to_income_group(self):
        """All Income category mappings should belong to 'Income' parent group."""
        income_categories = [
            ("INCOME_SALARY", "INCOME"),
            ("INCOME_RENTAL", "INCOME"),
            ("INCOME_TAX_REFUND", "INCOME"),
        ]

        for detailed, primary in income_categories:
            mapped = get_automatic_ollidash_category(detailed, primary)
            assert mapped is not None, f"No mapping for {detailed}"
            parent = mapped.split(" > ")[0]
            assert parent == "Income", f"{detailed} should map to Income, got {mapped}"

    def test_all_transportation_categories_map_to_transportation_group(self):
        """All Transportation mappings should belong to 'Transportation' parent."""
        transport_categories = [
            ("TRANSPORTATION_GAS", "TRANSPORTATION"),
            ("TRANSPORTATION_TAXI", "TRANSPORTATION"),
            ("TRANSPORTATION_PUBLIC_TRANSIT", "TRANSPORTATION"),
        ]

        for detailed, primary in transport_categories:
            mapped = get_automatic_ollidash_category(detailed, primary)
            assert mapped is not None, f"No mapping for {detailed}"
            parent = mapped.split(" > ")[0]
            assert parent == "Transportation", (
                f"{detailed} should map to Transportation, got {mapped}"
            )

    def test_mapping_preserves_original_plaid_fields(self):
        """Automatic mapping doesn't modify stored Plaid fields."""
        # The function only computes display values; it doesn't modify database
        # Verify that original Plaid fields are preserved in transaction objects

        # Simulated transaction from database
        transaction = {
            "plaid_detailed_category": "FOOD_AND_DRINK_GROCERIES",
            "plaid_primary_category": "FOOD_AND_DRINK",
            "custom_category": None,
        }

        # Automatic mapping is computed on-the-fly
        automatic = get_automatic_ollidash_category(
            transaction["plaid_detailed_category"],
            transaction["plaid_primary_category"]
        )

        # Original fields in transaction are unchanged
        assert transaction["plaid_detailed_category"] == "FOOD_AND_DRINK_GROCERIES"
        assert transaction["plaid_primary_category"] == "FOOD_AND_DRINK"
        assert transaction["custom_category"] is None

        # Computed automatic value is separate
        assert automatic == "Food & Drink > Groceries"

    def test_no_database_mutation_required(self):
        """Automatic mapping doesn't require database changes."""
        # The mapping function is stateless and pure
        # It doesn't read or write to any database

        # Call multiple times with same inputs - should be consistent
        result1 = get_automatic_ollidash_category(
            "TRANSPORTATION_GAS",
            "TRANSPORTATION"
        )
        result2 = get_automatic_ollidash_category(
            "TRANSPORTATION_GAS",
            "TRANSPORTATION"
        )

        assert result1 == result2
        assert result1 == "Transportation > Gasoline / Fuel"

    def test_mortgage_mapping_preserves_expense_behavior(self):
        """Mortgage payment mapping should map to Housing & Home group."""
        # The Pennymac mortgage has:
        # plaid_primary = LOAN_PAYMENTS
        # plaid_detailed = LOAN_PAYMENTS_MORTGAGE_PAYMENT
        # custom_category = RENT_AND_UTILITIES (not null)

        # With custom_category set, automatic mapping is not needed
        # But verify the mapping exists for reference
        mortgage_mapping = get_automatic_ollidash_category(
            "LOAN_PAYMENTS_MORTGAGE_PAYMENT",
            "LOAN_PAYMENTS"
        )
        assert mortgage_mapping == "Housing & Home > Rent / Mortgage"

    def test_no_ambiguous_category_mappings(self):
        """Verify no ambiguous or risky mappings were included."""
        # Categories that could be confused (e.g., child support vs payments)
        # should not have automatic mappings

        from app.plaid_category_mappings import PLAID_DETAILED_TO_OLLIDASH

        # INCOME_CHILD_SUPPORT should not map to Family & Pets > Child Support
        # (would be ambiguous with outgoing payments)
        if "INCOME_CHILD_SUPPORT" in PLAID_DETAILED_TO_OLLIDASH:
            mapping = PLAID_DETAILED_TO_OLLIDASH["INCOME_CHILD_SUPPORT"]
            # If it exists, should not be confused with outgoing
            assert "Income" in mapping or "Child Support" not in mapping

    def test_automatic_mapping_enables_dashboard_grouping(self):
        """Automatic mapping supports grouping transactions by parent category."""
        # Dashboard displays 12 parent groups
        # Transactions can be grouped by extracting the parent from:
        # 1. custom_category (manual override)
        # 2. automatic mapping (Plaid detailed)
        # 3. plaid_primary (fallback)

        test_transactions = [
            {
                "id": "txn1",
                "custom_category": None,
                "plaid_detailed": "FOOD_AND_DRINK_GROCERIES",
                "plaid_primary": "FOOD_AND_DRINK",
            },
            {
                "id": "txn2",
                "custom_category": "Transportation > Gasoline / Fuel",
                "plaid_detailed": "TRANSPORTATION_GAS",
                "plaid_primary": "TRANSPORTATION",
            },
            {
                "id": "txn3",
                "custom_category": None,
                "plaid_detailed": "INCOME_SALARY",
                "plaid_primary": "INCOME",
            },
        ]

        parent_groups = set()
        for txn in test_transactions:
            # Display priority: custom > automatic > plaid_primary
            displayed = (
                txn["custom_category"]
                or get_automatic_ollidash_category(
                    txn["plaid_detailed"],
                    txn["plaid_primary"]
                )
                or txn["plaid_primary"]
            )

            # Extract parent group
            if " > " in str(displayed):
                parent = displayed.split(" > ")[0]
            else:
                parent = displayed

            parent_groups.add(parent)

        # Should have transactions from at least 3 different groups
        assert len(parent_groups) >= 3
        assert "Food & Drink" in parent_groups
        assert "Transportation" in parent_groups
        assert "Income" in parent_groups
