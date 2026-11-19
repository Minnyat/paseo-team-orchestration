"""Strict Pydantic v2 contracts for the Paseo <-> Devin finance bridge.

Every model is ``strict`` (no silent coercion: a float or an int is never
accepted where a ``Decimal`` is required, a string is never accepted where a
``date`` is required), ``frozen`` (instances are immutable once validated) and
``extra="forbid"`` (an unexpected key is an error, not something ignored).

Money is always ``Decimal`` with at most two fractional digits. Floats are
rejected on purpose: ``0.1 + 0.2`` must never reach a ledger.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

__all__ = [
    "Money",
    "TransactionEvent",
    "LiabilityLedgerEntry",
    "PolicyEvaluationResult",
    "DevinSessionTask",
]

_STRICT = ConfigDict(strict=True, frozen=True, extra="forbid")

#: Positive amount, two decimal places, at most 10 integer digits.
Money = Annotated[Decimal, Field(gt=Decimal("0"), max_digits=12, decimal_places=2)]
NonNegativeMoney = Annotated[Decimal, Field(ge=Decimal("0"), max_digits=12, decimal_places=2)]

_ID_RE = r"^[A-Za-z0-9_.:\-]{1,128}$"
_SHA256_RE = r"^[0-9a-f]{64}$"
_CURRENCY_RE = r"^[A-Z]{3}$"
_PERMISSION_RE = re.compile(r"^[a-z_]+(:[A-Za-z0-9_.\-*]+)+$")


def _reject_non_finite(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("amount must be a finite decimal")
    return value


class TransactionEvent(BaseModel):
    """A single observed charge, from a bank webhook or a parsed email receipt."""

    model_config = _STRICT

    id: Annotated[str, Field(pattern=_ID_RE)]
    merchant: Annotated[str, Field(min_length=1, max_length=128)]
    amount: Money
    currency: Annotated[str, Field(pattern=_CURRENCY_RE)]
    timestamp: AwareDatetime
    source: Literal["bank_webhook", "email_receipt"]
    raw_payload_hash: Annotated[str, Field(pattern=_SHA256_RE)]

    _finite = field_validator("amount")(_reject_non_finite)

    @field_validator("merchant")
    @classmethod
    def _merchant_is_printable(cls, value: str) -> str:
        if value != value.strip() or not value.isprintable():
            raise ValueError("merchant must be printable and trimmed")
        return value


class LiabilityLedgerEntry(BaseModel):
    """A known recurring obligation (rent, utilities, subscriptions)."""

    model_config = _STRICT

    merchant: Annotated[str, Field(min_length=1, max_length=128)]
    expected_amount: Money
    billing_cycle_days: Annotated[int, Field(ge=1, le=366)]
    next_due_date: date
    #: A locked entry is pinned by the user (e.g. rent). The bridge never
    #: targets a locked merchant for cancellation; the sweep calculation
    #: ring-fences every entry, locked or not.
    locked: bool

    _finite = field_validator("expected_amount")(_reject_non_finite)


class PolicyEvaluationResult(BaseModel):
    """Outcome of running a transaction event through the policy guardrails."""

    model_config = _STRICT

    approved: bool
    scoped_permissions: list[str]
    spend_cap_usd: NonNegativeMoney
    sanitized_payload: dict[str, Any]
    rejection_reason: str | None

    @field_validator("scoped_permissions")
    @classmethod
    def _permissions_are_scoped(cls, value: list[str]) -> list[str]:
        for perm in value:
            if not _PERMISSION_RE.match(perm):
                raise ValueError(f"permission {perm!r} is not a scoped 'resource:target:verb' string")
            if perm.endswith(":*") or ":*:" in perm:
                raise ValueError(f"wildcard permission {perm!r} is not allowed")
        return value

    @field_validator("rejection_reason")
    @classmethod
    def _reason_matches_verdict(cls, value: str | None, info: Any) -> str | None:
        approved = info.data.get("approved")
        if approved is False and not value:
            raise ValueError("a rejected evaluation must carry a rejection_reason")
        if approved is True and value is not None:
            raise ValueError("an approved evaluation must not carry a rejection_reason")
        return value


class DevinSessionTask(BaseModel):
    """An isolated, PII-free unit of work handed to a Devin session."""

    model_config = _STRICT

    task_type: Literal["cancel_subscription", "heal_parser_drift"]
    target_merchant: Annotated[str, Field(min_length=1, max_length=128)]
    masked_context: dict[str, Any]
    callback_webhook_url: str

    @field_validator("callback_webhook_url")
    @classmethod
    def _https_only(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("callback_webhook_url must be an absolute https:// URL")
        if parsed.username or parsed.password:
            raise ValueError("callback_webhook_url must not embed credentials")
        return value
