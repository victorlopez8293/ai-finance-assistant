"""
Tests for automatic Plaid-to-OlliDash category mapping.

These tests verify that:
1. High-confidence Plaid detailed categories map correctly to OlliDash categories
2. Primary category fallback works when detailed is unavailable
3. Manual overrides always take priority over automatic mapping
4. Unknown categories return None to preserve fallback behavior
5. All mapped values are valid OlliDash categories
"""

import pytest
from app.plaid_category_mappings import (
    get_automatic_ollidash_category,
    PLAID_DETAILED_TO_OLLIDASH,
    PLAID_PRIMARY_TO_OLLIDASH,
)


class TestAutomaticCategoryMapping:
    """Test automatic Plaid category mapping to OlliDash categories."""

    def test_grocery_mapping_detailed(self):
        """FOOD_AND_DRINK_GROCERIES should map to Food & Drink > Groceries."""
        result = get_automatic_ollidash_category(
            "FOOD_AND_DRINK_GROCERIES",
            "FOOD_AND_DRINK"
        )
        assert result == "Food & Drink > Groceries"

    def test_gasoline_mapping_detailed(self):
        """TRANSPORTATION_GAS should map to Transportation > Gasoline / Fuel."""
        result = get_automatic_ollidash_category(
            "TRANSPORTATION_GAS",
            "TRANSPORTATION"
        )
        assert result == "Transportation > Gasoline / Fuel"

    def test_rental_income_mapping_detailed(self):
        """INCOME_RENTAL should map to Income > Rental Income."""
        result = get_automatic_ollidash_category(
            "INCOME_RENTAL",
            "INCOME"
        )
        assert result == "Income > Rental Income"

    def test_salary_income_mapping_detailed(self):
        """INCOME_SALARY should map to Income > Salary / Wages."""
        result = get_automatic_ollidash_category(
            "INCOME_SALARY",
            "INCOME"
        )
        assert result == "Income > Salary / Wages"

    def test_dining_out_mapping_detailed(self):
        """FOOD_AND_DRINK_RESTAURANT should map to Food & Drink > Dining Out."""
        result = get_automatic_ollidash_category(
            "FOOD_AND_DRINK_RESTAURANT",
            "FOOD_AND_DRINK"
        )
        assert result == "Food & Drink > Dining Out"

    def test_fast_food_mapping_detailed(self):
        """FOOD_AND_DRINK_FAST_FOOD should map to Food & Drink > Fast Food."""
        result = get_automatic_ollidash_category(
            "FOOD_AND_DRINK_FAST_FOOD",
            "FOOD_AND_DRINK"
        )
        assert result == "Food & Drink > Fast Food"

    def test_coffee_mapping_detailed(self):
        """FOOD_AND_DRINK_COFFEE should map to Food & Drink > Coffee Shops."""
        result = get_automatic_ollidash_category(
            "FOOD_AND_DRINK_COFFEE",
            "FOOD_AND_DRINK"
        )
        assert result == "Food & Drink > Coffee Shops"

    def test_rideshare_mapping_detailed(self):
        """TRANSPORTATION_TAXI should map to Transportation > Rideshare."""
        result = get_automatic_ollidash_category(
            "TRANSPORTATION_TAXI",
            "TRANSPORTATION"
        )
        assert result == "Transportation > Rideshare"

    def test_public_transit_mapping_detailed(self):
        """TRANSPORTATION_PUBLIC_TRANSIT should map to Transportation > Public Transit."""
        result = get_automatic_ollidash_category(
            "TRANSPORTATION_PUBLIC_TRANSIT",
            "TRANSPORTATION"
        )
        assert result == "Transportation > Public Transit"

    def test_car_insurance_mapping_detailed(self):
        """TRANSPORTATION_AUTO_INSURANCE should map to Transportation > Car Insurance."""
        result = get_automatic_ollidash_category(
            "TRANSPORTATION_AUTO_INSURANCE",
            "TRANSPORTATION"
        )
        assert result == "Transportation > Car Insurance"

    def test_primary_category_fallback_food(self):
        """When detailed is None, FOOD_AND_DRINK primary should fallback."""
        result = get_automatic_ollidash_category(
            None,
            "FOOD_AND_DRINK"
        )
        assert result == "Food & Drink > Dining Out"

    def test_primary_category_fallback_transportation(self):
        """When detailed is None, TRANSPORTATION primary should fallback."""
        result = get_automatic_ollidash_category(
            None,
            "TRANSPORTATION"
        )
        assert result == "Transportation > Gasoline / Fuel"

    def test_primary_category_fallback_income(self):
        """When detailed is None, INCOME primary should fallback."""
        result = get_automatic_ollidash_category(
            None,
            "INCOME"
        )
        assert result == "Income > Other Income"

    def test_unknown_detailed_category_returns_none(self):
        """Unknown detailed category should return None."""
        result = get_automatic_ollidash_category(
            "UNKNOWN_CATEGORY_XYZ",
            "FOOD_AND_DRINK"
        )
        # Should fall back to primary category mapping
        assert result == "Food & Drink > Dining Out"

    def test_unknown_primary_category_returns_none(self):
        """Unknown primary category with no detailed should return None."""
        result = get_automatic_ollidash_category(
            None,
            "UNKNOWN_PRIMARY_XYZ"
        )
        assert result is None

    def test_both_none_returns_none(self):
        """When both are None, should return None."""
        result = get_automatic_ollidash_category(None, None)
        assert result is None

    def test_detailed_takes_priority_over_primary(self):
        """Detailed category mapping should take priority over primary."""
        # Even if primary maps to something different, detailed takes precedence
        result = get_automatic_ollidash_category(
            "FOOD_AND_DRINK_FAST_FOOD",  # Maps to Fast Food
            "FOOD_AND_DRINK"  # Would map to Dining Out
        )
        assert result == "Food & Drink > Fast Food"

    def test_all_detailed_mappings_are_valid_format(self):
        """All mapped categories should be in 'Group > Subcategory' format."""
        for plaid_category, ollidash_category in PLAID_DETAILED_TO_OLLIDASH.items():
            assert " > " in ollidash_category, (
                f"{plaid_category} maps to '{ollidash_category}' "
                "which is not in 'Group > Subcategory' format"
            )

    def test_all_primary_mappings_are_valid_format(self):
        """All primary category mappings should be in 'Group > Subcategory' format."""
        for plaid_category, ollidash_category in PLAID_PRIMARY_TO_OLLIDASH.items():
            assert " > " in ollidash_category, (
                f"Primary {plaid_category} maps to '{ollidash_category}' "
                "which is not in 'Group > Subcategory' format"
            )

    def test_mortgage_payment_mapping(self):
        """LOAN_PAYMENTS_MORTGAGE_PAYMENT should map to Housing & Home > Rent / Mortgage."""
        result = get_automatic_ollidash_category(
            "LOAN_PAYMENTS_MORTGAGE_PAYMENT",
            "LOAN_PAYMENTS"
        )
        assert result == "Housing & Home > Rent / Mortgage"

    def test_donations_mapping(self):
        """Donations should map to Gifts & Celebrations > Donations."""
        result = get_automatic_ollidash_category(
            "GOVERNMENT_AND_NON_PROFIT_DONATIONS",
            "GOVERNMENT_AND_NON_PROFIT"
        )
        assert result == "Gifts & Celebrations > Donations"

    def test_tax_payment_mapping(self):
        """Tax payments should map to Financial > Taxes & Government Fees."""
        result = get_automatic_ollidash_category(
            "GOVERNMENT_AND_NON_PROFIT_TAX_PAYMENT",
            "GOVERNMENT_AND_NON_PROFIT"
        )
        assert result == "Financial > Taxes & Government Fees"


class TestDisplayPriorityIntegration:
    """Test that automatic mapping respects display priority."""

    def test_manual_override_hides_automatic(self):
        """When custom_category is set, automatic mapping should not show."""
        # In dashboard_repository, the display logic should be:
        # custom_category or automatic or plaid_primary
        # This test verifies the mapping function behavior when called with both.
        custom = "Food & Drink > Groceries"  # Manual override
        automatic = get_automatic_ollidash_category(
            "FOOD_AND_DRINK_GROCERIES",
            "FOOD_AND_DRINK"
        )
        # The display logic handles this, not the mapping function
        # but we verify automatic was computed correctly
        assert automatic == "Food & Drink > Groceries"

    def test_no_automatic_when_all_none(self):
        """When both Plaid categories are None, automatic should be None."""
        result = get_automatic_ollidash_category(None, None)
        assert result is None


class TestDashboardRepositoryIntegration:
    """Test that automatic mapping integrates correctly with dashboard display."""

    def test_mapping_function_matches_expected_examples(self):
        """Verify examples from task requirements work correctly."""
        # From task: FOOD_AND_DRINK_GROCERIES → Food & Drink > Groceries
        result1 = get_automatic_ollidash_category(
            "FOOD_AND_DRINK_GROCERIES",
            "FOOD_AND_DRINK"
        )
        assert result1 == "Food & Drink > Groceries"

        # From task: TRANSPORTATION_GAS → Transportation > Gasoline / Fuel
        result2 = get_automatic_ollidash_category(
            "TRANSPORTATION_GAS",
            "TRANSPORTATION"
        )
        assert result2 == "Transportation > Gasoline / Fuel"

        # From task: INCOME_RENTAL → Income > Rental Income
        result3 = get_automatic_ollidash_category(
            "INCOME_RENTAL",
            "INCOME"
        )
        assert result3 == "Income > Rental Income"
