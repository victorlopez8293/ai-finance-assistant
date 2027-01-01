"""
Automatic mapping from Plaid detailed categories to OlliDash predefined categories.

This module provides deterministic, high-confidence mappings from Plaid's
detailed categories to OlliDash's 12 predefined category groups.

No database migrations or storage required; mappings are computed dynamically
based on user override priority: custom_category > automatic > plaid fallback.

Only high-confidence mappings are included. Ambiguous categories return None
to preserve user choice.
"""


# High-confidence mapping: Plaid detailed category → "OlliDash Group > Subcategory"
PLAID_DETAILED_TO_OLLIDASH = {
    # FOOD_AND_DRINK mappings
    "FOOD_AND_DRINK_GROCERIES": "Food & Drink > Groceries",
    "FOOD_AND_DRINK_FAST_FOOD": "Food & Drink > Fast Food",
    "FOOD_AND_DRINK_RESTAURANT": "Food & Drink > Dining Out",
    "FOOD_AND_DRINK_COFFEE": "Food & Drink > Coffee Shops",
    
    # TRANSPORTATION mappings
    "TRANSPORTATION_GAS": "Transportation > Gasoline / Fuel",
    "TRANSPORTATION_TAXI": "Transportation > Rideshare",
    "TRANSPORTATION_TAXI_TAXIS_LIMOUSINES": "Transportation > Rideshare",
    "TRANSPORTATION_PUBLIC_TRANSIT": "Transportation > Public Transit",
    "TRANSPORTATION_AUTO_INSURANCE": "Transportation > Car Insurance",
    "TRANSPORTATION_AUTO_MAINTENANCE_AND_REPAIR": "Transportation > Car Repairs & Maintenance",
    "TRANSPORTATION_AUTO_PAYMENT": "Transportation > Car Maintenance",
    "TRANSPORTATION_TOLLS": "Transportation > Parking & Tolls",
    "TRANSPORTATION_TOLLS_CONGESTION": "Transportation > Parking & Tolls",
    "TRANSPORTATION_PARKING": "Transportation > Parking & Tolls",
    
    # INCOME mappings
    "INCOME_SALARY": "Income > Salary / Wages",
    "INCOME_RENTAL": "Income > Rental Income",
    "INCOME_CONTRACTOR": "Income > Business / Contractor Income",
    "INCOME_GIG_ECONOMY": "Income > Business / Contractor Income",
    "INCOME_INTEREST_EARNED": "Income > Interest Earned",
    "INCOME_DIVIDENDS": "Income > Dividends",
    "INCOME_RETIREMENT_PENSION": "Income > Retirement / Pension",
    "INCOME_MILITARY": "Income > Retirement / Pension",
    "INCOME_TAX_REFUND": "Income > Tax Refunds",
    "INCOME_UNEMPLOYMENT": "Income > Government Benefits",
    
    # MEDICAL mappings
    "MEDICAL_DENTAL_HYGIENISTS": "Health & Wellness > Dental",
    "MEDICAL_DENTAL": "Health & Wellness > Dental",
    "MEDICAL_EYE_CARE": "Health & Wellness > Vision",
    "MEDICAL_EYE_CARE_OPTOMETRISTS": "Health & Wellness > Vision",
    "MEDICAL_PHARMACIES": "Health & Wellness > Prescriptions",
    "MEDICAL_PRIMARY_CARE": "Health & Wellness > Healthcare / Doctor Visits",
    "MEDICAL_HOSPITALS": "Health & Wellness > Healthcare / Doctor Visits",
    
    # PERSONAL_CARE mappings
    "PERSONAL_CARE_GYMS_AND_FITNESS_CENTERS": "Health & Wellness > Fitness / Gym",
    "PERSONAL_CARE_HAIR_AND_BEAUTY": "Health & Wellness > Personal Care",
    
    # ENTERTAINMENT mappings
    "ENTERTAINMENT_CASINOS_AND_GAMBLING": "Lifestyle & Entertainment > Entertainment",
    "ENTERTAINMENT_SPORTING_EVENTS_AMUSEMENT_PARKS_AND_MUSEUMS": "Lifestyle & Entertainment > Entertainment",
    "ENTERTAINMENT_TV_AND_MOVIES": "Lifestyle & Entertainment > Streaming Services",
    "ENTERTAINMENT_MUSIC_AND_AUDIO": "Lifestyle & Entertainment > Streaming Services",
    "ENTERTAINMENT_VIDEO_GAMES": "Lifestyle & Entertainment > Hobbies & Interests",
    
    # GENERAL_MERCHANDISE mappings
    "GENERAL_MERCHANDISE_CLOTHING_AND_ACCESSORIES": "Lifestyle & Entertainment > Clothing",
    "GENERAL_MERCHANDISE_ELECTRONICS": "Lifestyle & Entertainment > Hobbies & Interests",
    "GENERAL_MERCHANDISE_SPORTING_GOODS": "Lifestyle & Entertainment > Sports Equipment",
    "GENERAL_MERCHANDISE_BOOKS_AND_NEWSSTANDS": "Education & Work > Books",
    "GENERAL_MERCHANDISE_BOOKSTORES_AND_NEWSSTANDS": "Education & Work > Books",
    "GENERAL_MERCHANDISE_OFFICE_SUPPLIES": "Education & Work > Office & Equipment",
    "GENERAL_MERCHANDISE_PET_SUPPLIES": "Family & Pets > Pets / Pet Supplies",
    
    # RENT_AND_UTILITIES mappings
    "RENT_AND_UTILITIES_INTERNET_AND_CABLE": "Housing & Home > Internet / Phone",
    "RENT_AND_UTILITIES_ELECTRICITY": "Housing & Home > Utilities",
    "RENT_AND_UTILITIES_GAS": "Housing & Home > Utilities",
    "RENT_AND_UTILITIES_WATER": "Housing & Home > Utilities",
    "RENT_AND_UTILITIES_WASTE_MANAGEMENT": "Housing & Home > Utilities",
    "RENT_AND_UTILITIES_TELECOM": "Housing & Home > Internet / Phone",
    "RENT_AND_UTILITIES_LANDLORD": "Housing & Home > Rent / Mortgage",
    
    # HOME_IMPROVEMENT mappings
    "HOME_IMPROVEMENT_FURNITURE": "Housing & Home > Furniture / Appliances",
    "HOME_IMPROVEMENT_REPAIR_AND_MAINTENANCE": "Housing & Home > Home Maintenance & Repairs",
    "HOME_IMPROVEMENT_HARDWARE": "Housing & Home > Home Maintenance & Repairs",
    "HOME_IMPROVEMENT_SECURITY": "Housing & Home > Home Maintenance & Repairs",
    
    # TRAVEL mappings
    "TRAVEL_FLIGHTS": "Travel > Flights",
    "TRAVEL_HOTELS_AND_LODGING": "Travel > Hotels / Lodging",
    "TRAVEL_HOTELS_AND_LODGING_HOTELS": "Travel > Hotels / Lodging",
    "TRAVEL_AUTO_RENTAL": "Travel > Car Rentals",
    "TRAVEL_TOLLS_BORDER": "Travel > Travel & Vacation",
    
    # GENERAL_SERVICES mappings
    "GENERAL_SERVICES_EDUCATION": "Education & Work > Courses / Training",
    "GENERAL_SERVICES_CHILDCARE": "Family & Pets > Childcare",
    "GENERAL_SERVICES_INSURANCE": "Financial > Insurance",
    "GENERAL_SERVICES_POSTAGE_AND_SHIPPING": "Housing & Home > Home Maintenance & Repairs",
    
    # GOVERNMENT_AND_NON_PROFIT mappings
    "GOVERNMENT_AND_NON_PROFIT_DONATIONS": "Gifts & Celebrations > Donations",
    "GOVERNMENT_AND_NON_PROFIT_TAX_PAYMENT": "Financial > Taxes & Government Fees",
    
    # LOAN_PAYMENTS mappings
    # Note: Loan payments are typically classified as Payment type, not Expense,
    # but users may override. Only map specific subcategories to avoid confusion.
    "LOAN_PAYMENTS_MORTGAGE_PAYMENT": "Housing & Home > Rent / Mortgage",
    "LOAN_PAYMENTS_AUTO_PAYMENT": "Transportation > Car Maintenance",
    "LOAN_PAYMENTS_STUDENT_LOAN_PAYMENT": "Education & Work > Courses / Training",
}

# Primary category fallback mapping (less specific, used only if detailed is unavailable)
PLAID_PRIMARY_TO_OLLIDASH = {
    "FOOD_AND_DRINK": "Food & Drink > Dining Out",
    "TRANSPORTATION": "Transportation > Gasoline / Fuel",
    "MEDICAL": "Health & Wellness > Healthcare / Doctor Visits",
    "PERSONAL_CARE": "Health & Wellness > Personal Care",
    "ENTERTAINMENT": "Lifestyle & Entertainment > Entertainment",
    "GENERAL_MERCHANDISE": "Lifestyle & Entertainment > Hobbies & Interests",
    "RENT_AND_UTILITIES": "Housing & Home > Utilities",
    "HOME_IMPROVEMENT": "Housing & Home > Home Maintenance & Repairs",
    "TRAVEL": "Travel > Travel & Vacation",
    "GENERAL_SERVICES": "Education & Work > Courses / Training",
    "GOVERNMENT_AND_NON_PROFIT": "Gifts & Celebrations > Donations",
    "INCOME": "Income > Other Income",
}


def get_automatic_ollidash_category(plaid_detailed_category, plaid_primary_category):
    """
    Map a Plaid category to an OlliDash predefined category.
    
    Returns the automatic OlliDash category suggestion based on Plaid's
    detailed and primary categories. This function is deterministic and
    does not require database access or external API calls.
    
    Args:
        plaid_detailed_category: Plaid's detailed category code (e.g., "TRANSPORTATION_GAS")
                                or None
        plaid_primary_category: Plaid's primary category code (e.g., "TRANSPORTATION")
                               or None
    
    Returns:
        str: OlliDash category in format "Group > Subcategory" if a confident
             mapping exists, or None if no reliable mapping is available.
             
    Examples:
        >>> get_automatic_ollidash_category("FOOD_AND_DRINK_GROCERIES", "FOOD_AND_DRINK")
        'Food & Drink > Groceries'
        
        >>> get_automatic_ollidash_category("TRANSPORTATION_GAS", "TRANSPORTATION")
        'Transportation > Gasoline / Fuel'
        
        >>> get_automatic_ollidash_category(None, "UNKNOWN_CATEGORY")
        None
        
        >>> get_automatic_ollidash_category("INCOME_RENTAL", "INCOME")
        'Income > Rental Income'
    """
    # Try detailed category first (highest confidence)
    if plaid_detailed_category and plaid_detailed_category in PLAID_DETAILED_TO_OLLIDASH:
        return PLAID_DETAILED_TO_OLLIDASH[plaid_detailed_category]
    
    # Fall back to primary category (lower confidence)
    if plaid_primary_category and plaid_primary_category in PLAID_PRIMARY_TO_OLLIDASH:
        return PLAID_PRIMARY_TO_OLLIDASH[plaid_primary_category]
    
    # No confident mapping available
    return None
