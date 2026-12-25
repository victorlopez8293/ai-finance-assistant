from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
import re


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
CUSTOM_FLOW_TYPES = {"income", "expense", "refund", "payment", "transfer"}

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
_REFUND_DESCRIPTION_HINT = re.compile(
    r"\b(refund|reversal|reversed)\b",
    re.IGNORECASE,
)
_PAYMENT_DESCRIPTION_HINT = re.compile(
    r"\b(card payment|credit card payment|payment thank you|autopay|automatic payment)\b",
    re.IGNORECASE,
)
_PRESERVED_EXPENSE_HINT = re.compile(
    r"\b(child support|pennymac|mortgage)\b",
    re.IGNORECASE,
)
_BROKERAGE_TRANSFER_HINT = re.compile(
    r"\b(brokerage|investment)?\s*contribution\b",
    re.IGNORECASE,
)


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
    automatic_flow_type: str
    custom_flow_type: str | None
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
    automatic_reason_code: str

    @property
    def effective_category(self):
        return self.display_category

    def __post_init__(self):
        if self.flow_type not in FLOW_TYPES:
            raise ValueError("Unsupported transaction flow type.")
        if self.automatic_flow_type not in FLOW_TYPES:
            raise ValueError("Unsupported automatic transaction flow type.")
        if (
            self.custom_flow_type is not None
            and self.custom_flow_type not in CUSTOM_FLOW_TYPES
        ):
            raise ValueError("Unsupported custom transaction flow type.")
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
        return amount < 0 and (
            evidence.source == "plaid_metadata"
            or evidence.original_transaction_linked
        )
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


def _flow_override_supported(
    flow_type,
    amount,
    account_side,
    account_type,
):
    if amount == 0 or account_side == "ambiguous":
        return False
    if flow_type == "income":
        return amount < 0 and account_type == "depository"
    if flow_type == "expense":
        return amount > 0 and account_side in {"asset", "liability"}
    if flow_type == "refund":
        return amount < 0 and account_side in {"asset", "liability"}
    if flow_type == "payment":
        return (
            account_side == "asset"
            and amount > 0
            or account_side == "liability"
            and amount < 0
        )
    return flow_type == "transfer"


def classify_transaction(
    *,
    amount,
    plaid_category,
    custom_category=None,
    custom_flow_type=None,
    account_type=None,
    account_subtype=None,
    pending=False,
    evidence=None,
    matched_payment=False,
    matched_transfer=False,
):
    amount = _decimal_amount(amount)
    plaid_category = _normalized_text(plaid_category)
    custom_category = _normalized_text(custom_category)
    custom_flow_type = _normalized_text(custom_flow_type)
    _normalized_text(account_subtype)
    account_side, normalized_account_type = _account_side(account_type)
    if not isinstance(pending, bool):
        raise ValueError("The pending flag must be a boolean.")
    if evidence is not None and not isinstance(evidence, ClassificationEvidence):
        raise ValueError("Evidence must be a ClassificationEvidence instance.")
    if not isinstance(matched_payment, bool) or not isinstance(matched_transfer, bool):
        raise ValueError("Matched classification flags must be booleans.")
    if custom_flow_type is not None and custom_flow_type not in CUSTOM_FLOW_TYPES:
        raise ValueError("Unsupported custom transaction flow type.")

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
        effective_flow_type = flow_type
        effective_needs_review = needs_review
        effective_confidence = confidence
        effective_reason_code = reason_code
        effective_candidate = candidate_flow_type
        effective_included_in_spending = included_in_spending
        effective_included_in_income = included_in_income
        effective_included_in_refunds = included_in_refunds
        if custom_flow_type is not None and not pending and amount != 0:
            protected_pair = matched_payment or matched_transfer
            changes_totals = custom_flow_type in {"income", "expense", "refund"}
            if protected_pair and changes_totals:
                effective_flow_type = flow_type
                effective_needs_review = True
                effective_reason_code = "CUSTOM_FLOW_BLOCKED_BY_MATCHED_TRANSACTION"
                effective_candidate = custom_flow_type
            elif not _flow_override_supported(
                custom_flow_type,
                amount,
                account_side,
                normalized_account_type,
            ):
                effective_flow_type = "ambiguous"
                effective_needs_review = True
                effective_confidence = "low"
                effective_reason_code = "CUSTOM_FLOW_DIRECTION_CONFLICT"
                effective_included_in_spending = False
                effective_included_in_income = False
                effective_included_in_refunds = False
                effective_candidate = custom_flow_type
            else:
                effective_flow_type = custom_flow_type
                effective_needs_review = False
                effective_confidence = "high"
                effective_reason_code = "USER_CONFIRMED_FLOW_TYPE"
                effective_included_in_spending = custom_flow_type == "expense"
                effective_included_in_income = custom_flow_type == "income"
                effective_included_in_refunds = custom_flow_type == "refund"
                effective_candidate = None
        return TransactionClassification(
            flow_type=effective_flow_type,
            automatic_flow_type=flow_type,
            custom_flow_type=custom_flow_type,
            balance_sheet_side=account_side,
            balance_sheet_effect=balance_sheet_effect,
            display_category=display_category,
            candidate_flow_type=effective_candidate,
            included_in_spending=effective_included_in_spending,
            included_in_income=effective_included_in_income,
            included_in_refunds=effective_included_in_refunds,
            needs_review=effective_needs_review,
            confidence=effective_confidence,
            reason_code=effective_reason_code,
            automatic_reason_code=reason_code,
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


def _transaction_amount(transaction):
    return _decimal_amount(transaction.get("amount"))


def _transaction_text(transaction):
    description = transaction.get("merchant")
    if description is None:
        description = transaction.get("description")
    return _normalized_text(description) or ""


def _normalized_category(transaction):
    return _normalized_text(transaction.get("plaid_category"))


def _account_identity(transaction):
    item_id = transaction.get("item_id")
    account_id = transaction.get("account_id") or transaction.get(
        "account_relationship_id"
    )
    return (item_id, account_id) if item_id and account_id else None


def _is_credit_card(transaction):
    account_type = _normalized_text(transaction.get("account_type"))
    account_subtype = _normalized_text(transaction.get("account_subtype"))
    return (
        account_type is not None
        and account_type.lower() == "credit"
        and account_subtype is not None
        and account_subtype.lower().replace("_", " ") == "credit card"
    )


def _is_asset_account(transaction):
    return _account_side(transaction.get("account_type"))[0] == "asset"


def _preserved_expense(transaction):
    return bool(_PRESERVED_EXPENSE_HINT.search(_transaction_text(transaction)))


def _payment_candidate(transaction):
    if _preserved_expense(transaction):
        return False
    category = _normalized_category(transaction)
    description = _transaction_text(transaction)
    return category == "LOAN_PAYMENTS" or bool(
        _PAYMENT_DESCRIPTION_HINT.search(description)
    )


def _transfer_candidate(transaction):
    return (
        _normalized_category(transaction) in _TRANSFER_CATEGORIES
        or bool(_BROKERAGE_TRANSFER_HINT.search(_transaction_text(transaction)))
    )


def _date_value(transaction):
    value = transaction.get("date") or transaction.get("transaction_date")
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _unique_pair_indexes(transactions, left_predicate, right_predicate):
    left_indexes = [
        index
        for index, transaction in enumerate(transactions)
        if left_predicate(transaction)
    ]
    right_indexes = [
        index
        for index, transaction in enumerate(transactions)
        if right_predicate(transaction)
    ]
    choices = {}
    for left_index in left_indexes:
        left = transactions[left_index]
        left_date = _date_value(left)
        left_amount = abs(_transaction_amount(left))
        left_account = _account_identity(left)
        options = [
            right_index
            for right_index in right_indexes
            if right_index != left_index
            and abs(_transaction_amount(transactions[right_index])) == left_amount
            and (
                left_date is None
                or _date_value(transactions[right_index]) is None
                or abs(
                    (left_date - _date_value(transactions[right_index])).days
                )
                <= 3
            )
            and (
                left_account is None
                or _account_identity(transactions[right_index]) is None
                or left_account != _account_identity(transactions[right_index])
            )
        ]
        choices[left_index] = options

    paired = {}
    for left_index, options in choices.items():
        if len(options) != 1:
            continue
        right_index = options[0]
        if sum(right_index in value for value in choices.values()) != 1:
            continue
        paired[left_index] = right_index
        paired[right_index] = left_index
    return paired


def classify_transaction_batch(transactions):
    """Classify a scoped transaction batch and identify unique account pairs."""
    rows = list(transactions)
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError("Transactions must be dictionaries.")

    payment_pairs = _unique_pair_indexes(
        rows,
        lambda row: (
            _payment_candidate(row)
            and _is_credit_card(row)
            and _transaction_amount(row) < 0
        ),
        lambda row: (
            _payment_candidate(row)
            and _is_asset_account(row)
            and _transaction_amount(row) > 0
        ),
    )
    transfer_pairs = _unique_pair_indexes(
        rows,
        lambda row: (
            _transfer_candidate(row)
            and _transaction_amount(row) > 0
        ),
        lambda row: (
            _transfer_candidate(row)
            and _transaction_amount(row) < 0
        ),
    )

    results = []
    for index, transaction in enumerate(rows):
        amount = _transaction_amount(transaction)
        category = _normalized_category(transaction)
        description = _transaction_text(transaction)
        evidence = None
        counterpart_index = payment_pairs.get(index)
        if (
            counterpart_index is not None
            and not bool(transaction.get("pending", False))
            and not bool(rows[counterpart_index].get("pending", False))
        ):
            evidence = ClassificationEvidence(
                kind="payment",
                source="matched_ledger",
                confidence="high",
                counterpart_unique=True,
                counterpart_same_user=True,
            )
        elif (
            index in transfer_pairs
            and not bool(transaction.get("pending", False))
            and not bool(rows[transfer_pairs[index]].get("pending", False))
        ):
            evidence = ClassificationEvidence(
                kind="transfer",
                source="matched_ledger",
                confidence="high",
                counterpart_unique=True,
                counterpart_same_user=True,
            )
        elif _preserved_expense(transaction):
            evidence = ClassificationEvidence(
                kind="expense",
                source="plaid_metadata",
                confidence="high",
            )
        elif category in _INCOME_CATEGORIES and amount < 0:
            evidence = ClassificationEvidence(
                kind="income",
                source="plaid_metadata",
                confidence="high",
            )
        elif category in _EXPENSE_CATEGORIES and amount > 0:
            evidence = ClassificationEvidence(
                kind="expense",
                source="plaid_metadata",
                confidence="high",
            )
        elif amount < 0 and _REFUND_DESCRIPTION_HINT.search(description):
            evidence = ClassificationEvidence(
                kind="refund",
                source="plaid_metadata",
                confidence="high",
            )

        results.append(
            classify_transaction(
                amount=amount,
                plaid_category=category,
                custom_category=transaction.get("custom_category"),
                custom_flow_type=transaction.get("custom_flow_type"),
                account_type=transaction.get("account_type"),
                account_subtype=transaction.get("account_subtype"),
                pending=bool(transaction.get("pending", False)),
                evidence=evidence,
                matched_payment=counterpart_index is not None,
                matched_transfer=index in transfer_pairs,
            )
        )
    return results
