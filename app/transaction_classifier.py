from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


FLOW_TYPES = {
    "income",
    "expense",
    "refund",
    "payment",
    "transfer",
    "ambiguous",
    "not_evaluated",
}
CONFIDENCE_LEVELS = {"high", "medium", "low"}
ACCOUNT_SIDES = {"asset", "liability", "ambiguous"}
ACCOUNT_EFFECTS = {
    "asset_increase",
    "asset_decrease",
    "liability_increase",
    "liability_decrease",
    "none",
}
EVIDENCE_TYPES = {"income", "expense", "refund", "payment", "transfer"}
EVIDENCE_SOURCES = {"plaid_metadata", "transaction_link", "matched_ledger"}

_ASSET_ACCOUNT_TYPES = {"depository", "investment"}
_LIABILITY_ACCOUNT_TYPES = {"credit", "loan"}
_TRANSFER_CATEGORIES = {"TRANSFER_IN", "TRANSFER_OUT"}
_INCOME_CATEGORIES = {"INCOME"}
_PAYMENT_CATEGORIES = {"LOAN_PAYMENTS"}
_EXPENSE_CATEGORIES = {
    "BANK_FEES",
    "ENTERTAINMENT",
    "FOOD_AND_DRINK",
    "GENERAL_MERCHANDISE",
    "GENERAL_SERVICES",
    "GOVERNMENT_AND_NON_PROFIT",
    "HOME_IMPROVEMENT",
    "MEDICAL",
    "PERSONAL_CARE",
    "RENT_AND_UTILITIES",
    "TRANSPORTATION",
    "TRAVEL",
}


@dataclass(frozen=True)
class ClassificationEvidence:
    kind: str
    source: str
    confidence: str = "high"
    counterpart_unique: bool = False
    counterpart_same_user: bool = False
    original_transaction_linked: bool = False

    def __post_init__(self):
        if self.kind not in EVIDENCE_TYPES:
            raise ValueError("Unsupported evidence kind.")
        if self.source not in EVIDENCE_SOURCES:
            raise ValueError("Unsupported evidence source.")
        if self.confidence not in CONFIDENCE_LEVELS:
            raise ValueError("Unsupported evidence confidence.")
        for name in (
            "counterpart_unique",
            "counterpart_same_user",
            "original_transaction_linked",
        ):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a boolean.")
        if self.kind in {"payment", "transfer"} and self.source != "matched_ledger":
            raise ValueError(
                "Payment and transfer evidence must originate from matched ledger data."
            )
        if self.kind in {"income", "expense"} and self.source != "plaid_metadata":
            raise ValueError(
                "Income and expense evidence must originate from Plaid metadata."
            )
        if self.kind == "refund" and self.source not in {
            "plaid_metadata",
            "transaction_link",
        }:
            raise ValueError(
                "Refund evidence must originate from Plaid metadata or a transaction link."
            )


@dataclass(frozen=True)
class TransactionClassification:
    flow_type: str
    balance_sheet_side: str
    balance_sheet_effect: str
    display_category: str
    candidate_flow_type: str | None
    included_in_spending: bool
    included_in_income: bool
    included_in_refunds: bool
    needs_review: bool
    confidence: str
    reason_code: str

    @property
    def effective_category(self):
        return self.display_category

    def __post_init__(self):
        if self.flow_type not in FLOW_TYPES:
            raise ValueError("Unsupported transaction flow type.")
        if self.balance_sheet_side not in ACCOUNT_SIDES:
            raise ValueError("Unsupported account balance-sheet side.")
        if self.balance_sheet_effect not in ACCOUNT_EFFECTS:
            raise ValueError("Unsupported balance-sheet effect.")
        if (
            self.candidate_flow_type is not None
            and self.candidate_flow_type
            not in {"income", "expense", "refund", "payment", "transfer"}
        ):
            raise ValueError("Unsupported candidate flow type.")
        if self.confidence not in CONFIDENCE_LEVELS:
            raise ValueError("Unsupported classification confidence.")


def _decimal_amount(value):
    if isinstance(value, bool):
        raise ValueError("A transaction amount must be numeric.")
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ValueError("A transaction amount must be numeric.") from error
    if not amount.is_finite():
        raise ValueError("A transaction amount must be finite.")
    return amount


def _normalized_text(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Categories and account metadata must be strings.")
    normalized = value.strip()
    return normalized or None


def _account_side(account_type):
    normalized = _normalized_text(account_type)
    if not normalized:
        return "ambiguous", None
    normalized = normalized.lower()
    if normalized in _ASSET_ACCOUNT_TYPES:
        return "asset", normalized
    if normalized in _LIABILITY_ACCOUNT_TYPES:
        return "liability", normalized
    return "ambiguous", normalized


def _balance_sheet_effect(account_side, amount):
    if amount == 0 or account_side == "ambiguous":
        return "none"
    if account_side == "asset":
        return "asset_increase" if amount < 0 else "asset_decrease"
    return "liability_decrease" if amount < 0 else "liability_increase"


def _candidate_for_category(category):
    if category in _INCOME_CATEGORIES:
        return "income"
    if category in _EXPENSE_CATEGORIES:
        return "expense"
    if category in _PAYMENT_CATEGORIES:
        return "payment"
    if category in _TRANSFER_CATEGORIES:
        return "transfer"
    return None


def _evidence_supports_direction(
    evidence,
    amount,
    account_side,
    account_type,
):
    if evidence.kind == "income":
        return account_type == "depository" and amount < 0
    if evidence.kind == "expense":
        return amount > 0 and account_side in {"asset", "liability"}
    if evidence.kind == "refund":
        return amount < 0 and evidence.original_transaction_linked
    if evidence.kind == "payment":
        direction_matches = (
            account_side == "asset"
            and amount > 0
            or account_side == "liability"
            and amount < 0
        )
        return (
            direction_matches
            and evidence.counterpart_unique
            and evidence.counterpart_same_user
        )
    if evidence.kind == "transfer":
        return evidence.counterpart_unique and evidence.counterpart_same_user
    return False


def classify_transaction(
    *,
    amount,
    plaid_category,
    custom_category=None,
    account_type=None,
    account_subtype=None,
    pending=False,
    evidence=None,
):
    amount = _decimal_amount(amount)
    plaid_category = _normalized_text(plaid_category)
    custom_category = _normalized_text(custom_category)
    _normalized_text(account_subtype)
    account_side, normalized_account_type = _account_side(account_type)
    if not isinstance(pending, bool):
        raise ValueError("The pending flag must be a boolean.")
    if evidence is not None and not isinstance(evidence, ClassificationEvidence):
        raise ValueError("Evidence must be a ClassificationEvidence instance.")

    display_category = custom_category or plaid_category or "Unknown"
    candidate = _candidate_for_category(plaid_category)
    balance_sheet_effect = _balance_sheet_effect(account_side, amount)

    def result(
        flow_type,
        reason_code,
        *,
        confidence="low",
        needs_review=True,
        included_in_spending=False,
        included_in_income=False,
        included_in_refunds=False,
        candidate_flow_type=candidate,
    ):
        if pending and confidence == "high":
            confidence = "medium"
        return TransactionClassification(
            flow_type=flow_type,
            balance_sheet_side=account_side,
            balance_sheet_effect=balance_sheet_effect,
            display_category=display_category,
            candidate_flow_type=candidate_flow_type,
            included_in_spending=included_in_spending,
            included_in_income=included_in_income,
            included_in_refunds=included_in_refunds,
            needs_review=needs_review,
            confidence=confidence,
            reason_code=reason_code,
        )

    if amount == 0:
        return result(
            "not_evaluated",
            "ZERO_AMOUNT",
            needs_review=False,
            candidate_flow_type=None,
        )

    if normalized_account_type is None:
        return result(
            "not_evaluated",
            "MISSING_ACCOUNT_TYPE",
            candidate_flow_type=None,
        )
    if account_side == "ambiguous":
        return result(
            "not_evaluated",
            "UNSUPPORTED_ACCOUNT_TYPE",
            candidate_flow_type=None,
        )

    if evidence is None:
        return result(
            "ambiguous",
            "INSUFFICIENT_CLASSIFICATION_EVIDENCE",
            confidence="low",
        )

    if evidence.confidence != "high":
        return result(
            "ambiguous",
            "EVIDENCE_NOT_RELIABLE",
            confidence=evidence.confidence,
            candidate_flow_type=evidence.kind,
        )

    if not _evidence_supports_direction(
        evidence,
        amount,
        account_side,
        normalized_account_type,
    ):
        return result(
            "ambiguous",
            "EVIDENCE_CONTEXT_CONFLICT",
            confidence="low",
            candidate_flow_type=evidence.kind,
        )

    if pending:
        return result(
            "ambiguous",
            "PENDING_TRANSACTION_NOT_CONFIRMED",
            confidence="low",
            candidate_flow_type=evidence.kind,
        )

    if evidence.kind == "income":
        return result(
            "income",
            "VERIFIED_INCOME_EVIDENCE",
            confidence="high",
            needs_review=False,
            included_in_income=True,
            candidate_flow_type=None,
        )
    if evidence.kind == "expense":
        return result(
            "expense",
            "VERIFIED_EXPENSE_EVIDENCE",
            confidence="high",
            needs_review=False,
            included_in_spending=True,
            candidate_flow_type=None,
        )
    if evidence.kind == "refund":
        return result(
            "refund",
            "VERIFIED_REFUND_EVIDENCE",
            confidence="high",
            needs_review=False,
            included_in_refunds=True,
            candidate_flow_type=None,
        )
    if evidence.kind == "payment":
        return result(
            "payment",
            "VERIFIED_PAYMENT_EVIDENCE",
            confidence="high",
            needs_review=False,
            candidate_flow_type=None,
        )
    return result(
        "transfer",
        "VERIFIED_TRANSFER_EVIDENCE",
        confidence="high",
        needs_review=False,
        candidate_flow_type=None,
    )
