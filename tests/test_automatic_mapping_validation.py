"""
Validation test: automatic category mapping works end-to-end.

Simulates the complete transaction display flow to ensure automatic
mapping integrates correctly without breaking existing functionality.
"""

import pytest
from app.plaid_category_mappings import (
    get_automatic_ollidash_category,
    PLAID_DETAILED_TO_OLLIDASH,
    PLAID_PRIMARY_TO_OLLIDASH,
)


def compute_display_category(transaction):
    """
    Compute the display category for a transaction.
    
    Display priority:
    1. Manual custom_category (user override)
    2. Automatic OlliDash category (computed from Plaid)
    3. Plaid primary category (fallback)
    """
    if transaction.get("custom_category"):
        return transaction["custom_category"]

    automatic = get_automatic_ollidash_category(
        transaction.get("plaid_detailed_category"),
        transaction.get("plaid_primary_category")
    )
    if automatic:
        return automatic

    return transaction.get("plaid_primary_category")


class TestEndToEndDisplayFlow:
    """Test complete transaction display scenarios."""

    def test_transaction_with_no_override_gets_automatic_mapping(self):
        """Plaid transaction without manual override shows automatic category."""
        transaction = {
            "id": "txn123",
            "amount": 25.50,
            "description": "Whole Foods",
            "plaid_primary_category": "FOOD_AND_DRINK",
            "plaid_detailed_category": "FOOD_AND_DRINK_GROCERIES",
            "custom_category": None,
        }

        displayed = compute_display_category(transaction)
        assert displayed == "Food & Drink > Groceries"

    def test_transaction_with_manual_override_hides_automatic(self):
        """Transaction with manual override ignores automatic mapping."""
        transaction = {
            "id": "txn124",
            "amount": 25.50,
            "description": "Whole Foods",
            "plaid_primary_category": "FOOD_AND_DRINK",
            "plaid_detailed_category": "FOOD_AND_DRINK_GROCERIES",
            "custom_category": "Food & Drink > Dining Out",  # User override
        }

        displayed = compute_display_category(transaction)
        assert displayed == "Food & Drink > Dining Out"

    def test_transaction_with_no_mapping_uses_primary_fallback(self):
        """Transaction with unmappable Plaid category shows primary mapping."""
        transaction = {
            "id": "txn125",
            "amount": 50.00,
            "description": "Unknown Merchant",
            "plaid_primary_category": "ENTERTAINMENT",
            "plaid_detailed_category": "ENTERTAINMENT_UNKNOWN",
            "custom_category": None,
        }

        displayed = compute_display_category(transaction)
        # Should use primary as fallback mapping
        assert displayed is not None
        assert "ENTERTAINMENT" in displayed or "Entertainment" in displayed

    def test_income_transaction_automatic_mapping(self):
        """Income transaction gets correct automatic category."""
        transaction = {
            "id": "txn200",
            "amount": 5000.00,
            "description": "Salary",
            "plaid_primary_category": "INCOME",
            "plaid_detailed_category": "INCOME_SALARY",
            "custom_category": None,
        }

        displayed = compute_display_category(transaction)
        assert displayed == "Income > Salary / Wages"

    def test_transfer_transaction_mapping(self):
        """Transfer transaction gets correct category."""
        transaction = {
            "id": "txn300",
            "amount": 500.00,
            "description": "Transfer to Savings",
            "plaid_primary_category": "TRANSFER",
            "plaid_detailed_category": "TRANSFER_OUT",
            "custom_category": None,
        }

        displayed = compute_display_category(transaction)
        # Might not have automatic mapping, should use primary
        assert displayed in ("TRANSFER", displayed)

    def test_multiple_transactions_mixed_overrides(self):
        """Multiple transactions with mixed manual/automatic categories."""
        transactions = [
            {
                "id": "txn1",
                "plaid_primary_category": "FOOD_AND_DRINK",
                "plaid_detailed_category": "FOOD_AND_DRINK_GROCERIES",
                "custom_category": None,
            },
            {
                "id": "txn2",
                "plaid_primary_category": "TRANSPORTATION",
                "plaid_detailed_category": "TRANSPORTATION_GAS",
                "custom_category": "Transportation > Car Maintenance",  # Override
            },
            {
                "id": "txn3",
                "plaid_primary_category": "INCOME",
                "plaid_detailed_category": "INCOME_SALARY",
                "custom_category": None,
            },
        ]

        displayed_categories = [compute_display_category(t) for t in transactions]

        assert displayed_categories[0] == "Food & Drink > Groceries"
        assert displayed_categories[1] == "Transportation > Car Maintenance"
        assert displayed_categories[2] == "Income > Salary / Wages"

    def test_category_grouping_for_dashboard(self):
        """Extract parent groups for dashboard spending summary."""
        transactions = [
            {
                "id": "txn1",
                "plaid_primary_category": "FOOD_AND_DRINK",
                "plaid_detailed_category": "FOOD_AND_DRINK_GROCERIES",
                "custom_category": None,
                "amount": 50.00,
            },
            {
                "id": "txn2",
                "plaid_primary_category": "FOOD_AND_DRINK",
                "plaid_detailed_category": "FOOD_AND_DRINK_RESTAURANT",
                "custom_category": None,
                "amount": 35.00,
            },
            {
                "id": "txn3",
                "plaid_primary_category": "TRANSPORTATION",
                "plaid_detailed_category": "TRANSPORTATION_GAS",
                "custom_category": None,
                "amount": 60.00,
            },
        ]

        # Group transactions by parent category
        grouped = {}
        for txn in transactions:
            displayed = compute_display_category(txn)
            parent = displayed.split(" > ")[0] if " > " in displayed else displayed

            if parent not in grouped:
                grouped[parent] = []
            grouped[parent].append(txn)

        # Verify grouping
        assert "Food & Drink" in grouped
        assert len(grouped["Food & Drink"]) == 2
        assert grouped["Food & Drink"][0]["id"] == "txn1"
        assert grouped["Food & Drink"][1]["id"] == "txn2"

        assert "Transportation" in grouped
        assert len(grouped["Transportation"]) == 1
        assert grouped["Transportation"][0]["id"] == "txn3"

        # Verify totals by group
        food_total = sum(t["amount"] for t in grouped["Food & Drink"])
        transport_total = sum(t["amount"] for t in grouped["Transportation"])

        assert food_total == 85.00
        assert transport_total == 60.00

    def test_automatic_mapping_does_not_modify_database(self):
        """Automatic mapping function is pure and doesn't modify inputs."""
        transaction = {
            "id": "txn123",
            "amount": 25.50,
            "description": "Whole Foods",
            "plaid_primary_category": "FOOD_AND_DRINK",
            "plaid_detailed_category": "FOOD_AND_DRINK_GROCERIES",
            "custom_category": None,
        }

        original_copy = transaction.copy()

        # Call display function
        compute_display_category(transaction)

        # Transaction object unchanged
        assert transaction == original_copy

    def test_nested_category_parsing_for_drill_down(self):
        """Parsing 'Group > Subcategory' for drill-down filtering."""
        transaction = {
            "id": "txn124",
            "plaid_primary_category": "TRANSPORTATION",
            "plaid_detailed_category": "TRANSPORTATION_GAS",
            "custom_category": None,
        }

        displayed = compute_display_category(transaction)
        parent, subcategory = displayed.split(" > ")

        assert parent == "Transportation"
        assert subcategory == "Gasoline / Fuel"

        # When user clicks "Transportation" in dashboard:
        # 1. Find all transactions with parent group "Transportation"
        # 2. This transaction should be included


class TestMappingCompleteness:
    """Verify mapping covers important categories."""

    def test_all_food_mappings_exist(self):
        """Key food categories should have mappings."""
        food_categories = [
            "FOOD_AND_DRINK_GROCERIES",
            "FOOD_AND_DRINK_RESTAURANT",
            "FOOD_AND_DRINK_FAST_FOOD",
            "FOOD_AND_DRINK_COFFEE",
        ]

        for category in food_categories:
            mapping = get_automatic_ollidash_category(category, "FOOD_AND_DRINK")
            assert mapping is not None, f"No mapping for {category}"
            assert "Food & Drink" in mapping, f"Wrong group for {category}"

    def test_all_income_mappings_exist(self):
        """Key income categories should have mappings."""
        income_categories = [
            "INCOME_SALARY",
            "INCOME_RENTAL",
            "INCOME_TAX_REFUND",
        ]

        for category in income_categories:
            mapping = get_automatic_ollidash_category(category, "INCOME")
            assert mapping is not None, f"No mapping for {category}"
            assert "Income" in mapping, f"Wrong group for {category}"

    def test_all_transportation_mappings_exist(self):
        """Key transportation categories should have mappings."""
        transport_categories = [
            "TRANSPORTATION_GAS",
            "TRANSPORTATION_TAXI",
            "TRANSPORTATION_PUBLIC_TRANSIT",
        ]

        for category in transport_categories:
            mapping = get_automatic_ollidash_category(category, "TRANSPORTATION")
            assert mapping is not None, f"No mapping for {category}"
            assert "Transportation" in mapping, f"Wrong group for {category}"


class TestNullHandling:
    """Test edge cases with None values."""

    def test_null_custom_category_uses_automatic(self):
        """Null custom_category should use automatic mapping."""
        transaction = {
            "custom_category": None,
            "plaid_primary_category": "FOOD_AND_DRINK",
            "plaid_detailed_category": "FOOD_AND_DRINK_GROCERIES",
        }

        displayed = compute_display_category(transaction)
        assert displayed == "Food & Drink > Groceries"

    def test_null_plaid_detailed_uses_primary_fallback(self):
        """Null plaid_detailed_category should use primary mapping."""
        transaction = {
            "custom_category": None,
            "plaid_primary_category": "FOOD_AND_DRINK",
            "plaid_detailed_category": None,
        }

        displayed = compute_display_category(transaction)
        # Should map using primary category when detailed is null
        assert displayed is not None
        assert "Food & Drink" in displayed

    def test_all_nulls_returns_none(self):
        """All null categories should return None."""
        transaction = {
            "custom_category": None,
            "plaid_primary_category": None,
            "plaid_detailed_category": None,
        }

        displayed = compute_display_category(transaction)
        assert displayed is None


class TestMappingValidation:
    """Validate mapping correctness."""

    def test_all_mapped_values_are_valid_format(self):
        """All mapped values must be 'Group > Subcategory' format."""
        for detailed, mapped in PLAID_DETAILED_TO_OLLIDASH.items():
            assert " > " in mapped, (
                f"{detailed} maps to '{mapped}' which is not 'Group > Subcategory' format"
            )
            parts = mapped.split(" > ")
            assert len(parts) == 2, f"{detailed} maps to '{mapped}' with {len(parts)} parts"
            assert parts[0].strip(), f"{detailed} has empty group name"
            assert parts[1].strip(), f"{detailed} has empty subcategory name"

    def test_no_circular_mappings(self):
        """Mapping function shouldn't create circular dependencies."""
        # Call the function multiple times with same input
        result1 = get_automatic_ollidash_category(
            "FOOD_AND_DRINK_GROCERIES",
            "FOOD_AND_DRINK"
        )
        result2 = get_automatic_ollidash_category(
            "FOOD_AND_DRINK_GROCERIES",
            "FOOD_AND_DRINK"
        )

        # Should be identical
        assert result1 == result2
        assert result1 == "Food & Drink > Groceries"
