"""Policy bridge between Paseo's guardrails and Devin's Session API.

Flow::

    TransactionEvent ──► evaluate() ──► PolicyEvaluationResult
                              │ approved
                              ▼
                     _dispatch() ──► Devin Session API (isolated, PII-free task)
                              │
    Devin completion webhook ─┴► handle_devin_callback()
                                   │ compliance checks pass
                                   ▼
                          Telegram 1-tap approval request
                                   │ human taps "Approve"
                                   ▼
                          resolve_approval() ──► ActionExecutor

The bridge is fail-closed in the same way as Paseo's TypeScript policy core
(``extensions/paseo-team-core/policy-core.ts``): anything not explicitly
allowed is refused, and no financial movement or PR merge is ever executed on
Devin's word alone — only after a verified human approval.

Network clients (Devin, Telegram) and the action executor are injected so the
policy logic is testable without network access.
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

from .schemas import (
    DevinSessionTask,
    LiabilityLedgerEntry,
    PolicyEvaluationResult,
    TransactionEvent,
)

__all__ = [
    "ActionExecutor",
    "ApprovalNotifier",
    "BridgeConfig",
    "CredentialBroker",
    "DevinClient",
    "DevinSecretRefBroker",
    "DispatchError",
    "HttpDevinClient",
    "PaseoDevinPolicyBridge",
    "PendingApproval",
    "PolicyViolation",
    "TelegramApprovalNotifier",
    "compute_safe_to_sweep",
    "normalize_merchant",
    "strip_pii",
]

log = logging.getLogger(__name__)

CENT = Decimal("0.01")
TaskType = Literal["cancel_subscription", "heal_parser_drift"]


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class PolicyViolation(Exception):
    """Raised when an event or action is refused by policy."""

    def __init__(self, result: PolicyEvaluationResult) -> None:
        super().__init__(result.rejection_reason)
        self.result = result


class DispatchError(RuntimeError):
    """Raised when the Devin Session API could not accept a task."""


# ---------------------------------------------------------------------------
# PII stripping
# ---------------------------------------------------------------------------

_REDACTED = "[REDACTED]"

_PII_KEYS = frozenset(
    {
        "account_number",
        "address",
        "billing_address",
        "card_number",
        "cardholder",
        "customer_name",
        "dob",
        "email",
        "first_name",
        "full_name",
        "iban",
        "last_name",
        "name",
        "password",
        "phone",
        "routing_number",
        "shipping_address",
        "ssn",
    }
)

_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")),
    ("iban", re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    # 13–19 digits, optionally separated by spaces or dashes: PANs and long account numbers.
    ("card", re.compile(r"\b\d(?:[ \-]?\d){12,18}\b")),
    ("phone", re.compile(r"(?:\+\d{1,3}[ .\-]?)?\(?\b\d{3}\)?[ .\-]\d{3}[ .\-]\d{4}\b")),
)


def _scrub_text(text: str) -> str:
    for label, pattern in _PII_PATTERNS:
        text = pattern.sub(f"[{label.upper()}_REDACTED]", text)
    return text


def strip_pii(value: Any) -> Any:
    """Return a deep copy of ``value`` with PII removed.

    Two layers: values under a known PII key are replaced wholesale, and every
    remaining string is scrubbed for emails, card/account numbers, IBANs, SSNs
    and phone numbers. Non-JSON scalars (``Decimal``, ``date``) are rendered as
    strings so the result is always JSON-serialisable.
    """
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            skey = str(key)
            out[skey] = _REDACTED if skey.lower() in _PII_KEYS else strip_pii(item)
        return out
    if isinstance(value, (list, tuple)):
        return [strip_pii(item) for item in value]
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        raise TypeError("floats are not allowed in finance payloads; use Decimal or str")
    return _scrub_text(str(value))


def normalize_merchant(merchant: str) -> str:
    """Stable lowercase key for merchant matching: ``"Netflix.com "`` -> ``"netflix_com"``."""
    key = re.sub(r"[^a-z0-9]+", "_", merchant.strip().lower()).strip("_")
    if not key:
        raise ValueError(f"merchant {merchant!r} has no usable characters")
    return key


# ---------------------------------------------------------------------------
# Safe-to-sweep
# ---------------------------------------------------------------------------


def _require_decimal(name: str, value: Any) -> Decimal:
    if not isinstance(value, Decimal) or isinstance(value, bool):
        raise TypeError(f"{name} must be a Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"{name} must be finite")
    return value


def _due_dates_in_window(
    entry: LiabilityLedgerEntry, as_of: date, horizon_end: date
) -> list[date]:
    """Due dates of ``entry`` that must be ring-fenced for the window.

    An overdue entry (next_due_date < as_of) is counted once as still owed,
    then rolled forward by its cycle; each future occurrence up to and
    before ``horizon_end`` (exclusive) is counted too, so weekly bills count
    4-5x and a 30-day bill due today is counted exactly once.
    """
    cycle = timedelta(days=entry.billing_cycle_days)
    due = entry.next_due_date
    dates: list[date] = []
    if due < as_of:
        dates.append(due)
        while due < as_of:
            due += cycle
    while due < horizon_end:
        dates.append(due)
        due += cycle
    return dates


def compute_safe_to_sweep(
    current_balance: Decimal,
    ledger: Sequence[LiabilityLedgerEntry],
    buffer_ratio: Decimal = Decimal("0.15"),
    *,
    as_of: date | None = None,
    horizon_days: int = 30,
) -> Decimal:
    """Free cash that can be swept without risking an overdraft.

    ``reserved = obligations_due_in[as_of, as_of + horizon_days) * (1 + buffer_ratio)``
    ``safe = max(0, current_balance - reserved)``, rounded DOWN to the cent.

    Every ledger entry is ring-fenced, locked or not: an unlocked entry is
    still owed until its cancellation is confirmed and it leaves the ledger.
    """
    balance = _require_decimal("current_balance", current_balance)
    ratio = _require_decimal("buffer_ratio", buffer_ratio)
    if not Decimal("0") <= ratio < Decimal("1"):
        raise ValueError("buffer_ratio must be in [0, 1)")
    if horizon_days < 1:
        raise ValueError("horizon_days must be >= 1")
    today = as_of or datetime.now(UTC).date()
    horizon_end = today + timedelta(days=horizon_days)

    obligations = Decimal("0")
    for entry in ledger:
        occurrences = len(_due_dates_in_window(entry, today, horizon_end))
        obligations += entry.expected_amount * occurrences

    reserved = obligations * (Decimal("1") + ratio)
    safe = balance - reserved
    if safe <= 0:
        return Decimal("0.00")
    return safe.quantize(CENT, rounding=ROUND_DOWN)


# ---------------------------------------------------------------------------
# Injected collaborators
# ---------------------------------------------------------------------------


class DevinClient(Protocol):
    def create_session(
        self, *, prompt: str, title: str, max_acu_limit: int, idempotency_key: str
    ) -> str:
        """Start a Devin session and return its session id."""


class CredentialBroker(Protocol):
    def issue(self, merchant_key: str, scopes: Sequence[str], ttl_seconds: int) -> str:
        """Return an opaque reference to a scoped, short-lived credential.

        The reference is what Devin sees; the secret value itself never leaves
        the broker (e.g. a Devin org secret name, or a vault lease id).
        """


class ApprovalNotifier(Protocol):
    def send_approval_request(
        self, approval: PendingApproval, approve_data: str, deny_data: str
    ) -> None:
        """Ask the human to approve or deny ``approval``."""


class ActionExecutor(Protocol):
    def execute(self, action: Mapping[str, Any], *, task: DevinSessionTask) -> Mapping[str, Any]:
        """Perform a human-approved action (merge a PR, submit a cancellation)."""


class DevinSecretRefBroker:
    """Maps a scoped grant to the NAME of a Devin org secret, never its value.

    Store e.g. ``PASEO_FIN_NETFLIX_COM_CANCEL`` in Devin's secrets with a
    login that can only view billing and cancel. Read-only grants map to a
    ``..._READ`` secret.
    """

    def __init__(self, prefix: str = "PASEO_FIN") -> None:
        self._prefix = prefix

    def issue(self, merchant_key: str, scopes: Sequence[str], ttl_seconds: int) -> str:
        level = "CANCEL" if any(s.endswith(":cancel") for s in scopes) else "READ"
        return f"devin-secret://{self._prefix}_{merchant_key.upper()}_{level}"


def _post_json(url: str, body: Mapping[str, Any], headers: Mapping[str, str], timeout: float) -> Any:
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    for key, value in headers.items():
        req.add_header(key, value)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - https URLs only
        return json.loads(resp.read().decode() or "null")


class HttpDevinClient:
    """Minimal client for ``POST /v1/sessions`` on the Devin API."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = "https://api.devin.ai/v1",
        timeout: float = 30.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("DEVIN_API_KEY", "")
        if not self._api_key:
            raise ValueError("DEVIN_API_KEY is not set")
        if not base_url.startswith("https://"):
            raise ValueError("Devin base_url must be https")
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

    def create_session(
        self, *, prompt: str, title: str, max_acu_limit: int, idempotency_key: str
    ) -> str:
        body = {
            "prompt": prompt,
            "title": title,
            "idempotent": True,
            "max_acu_limit": max_acu_limit,
            "tags": ["paseo", "devin-finance", idempotency_key],
        }
        resp = _post_json(
            f"{self._base_url}/sessions",
            body,
            {"Authorization": f"Bearer {self._api_key}"},
            self._timeout,
        )
        session_id = resp.get("session_id") if isinstance(resp, dict) else None
        if not isinstance(session_id, str) or not session_id:
            raise DispatchError("Devin API response did not include a session_id")
        return session_id


class TelegramApprovalNotifier:
    """Sends a 1-tap Approve/Deny inline keyboard via the Telegram Bot API."""

    def __init__(self, bot_token: str | None = None, chat_id: int | None = None, timeout: float = 15.0) -> None:
        self._token = bot_token or os.environ.get("TELEGRAM_BOT_TOKEN", "")
        raw_chat = chat_id if chat_id is not None else os.environ.get("TELEGRAM_APPROVER_CHAT_ID")
        if not self._token or raw_chat in (None, ""):
            raise ValueError("TELEGRAM_BOT_TOKEN and TELEGRAM_APPROVER_CHAT_ID are required")
        self._chat_id = int(raw_chat)
        self._timeout = timeout

    def send_approval_request(
        self, approval: PendingApproval, approve_data: str, deny_data: str
    ) -> None:
        lines = [f"Paseo approval needed: {approval.task.task_type} for {approval.task.target_merchant}"]
        for action in approval.actions:
            lines.append(f"• {action.get('type')}: {json.dumps(strip_pii(dict(action)), sort_keys=True)[:300]}")
        lines.append(f"Expires {approval.expires_at.isoformat(timespec='minutes')}")
        _post_json(
            f"https://api.telegram.org/bot{self._token}/sendMessage",
            {
                "chat_id": self._chat_id,
                "text": "\n".join(lines),
                "reply_markup": {
                    "inline_keyboard": [
                        [
                            {"text": "✅ Approve", "callback_data": approve_data},
                            {"text": "❌ Deny", "callback_data": deny_data},
                        ]
                    ]
                },
            },
            {},
            self._timeout,
        )


# ---------------------------------------------------------------------------
# Configuration and state
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BridgeConfig:
    #: Public https base for webhooks, e.g. ``https://bot.example.com/hooks``.
    callback_base_url: str
    #: Shared secret used to MAC Telegram callback data.
    hmac_secret: bytes
    #: The only Telegram user id whose tap counts as approval.
    approver_telegram_user_id: int
    #: Merchants the user has put on the kill list (raw names; normalised on load).
    cancellation_targets: frozenset[str] = frozenset()
    #: merchant key -> hostnames Devin may browse while cancelling.
    merchant_domains: Mapping[str, frozenset[str]] = field(default_factory=dict)
    per_task_cap_usd: Decimal = Decimal("5.00")
    daily_budget_usd: Decimal = Decimal("20.00")
    usd_per_acu: Decimal = Decimal("2.25")
    credential_ttl_seconds: int = 3600
    approval_ttl_seconds: int = 900
    #: Files a heal_parser_drift PR may touch.
    heal_pr_allowed_paths: tuple[str, ...] = (
        "integrations/devin_finance/parser.py",
        "tests/fixtures/receipts/*",
        "tests/test_devin_finance_*.py",
    )
    #: Hosts a merge_pr action may point at.
    pr_hosts: frozenset[str] = frozenset({"github.com"})

    def __post_init__(self) -> None:
        parsed = urlparse(self.callback_base_url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("callback_base_url must be https")
        if len(self.hmac_secret) < 32:
            raise ValueError("hmac_secret must be at least 32 bytes")
        for name in ("per_task_cap_usd", "daily_budget_usd", "usd_per_acu"):
            value = _require_decimal(name, getattr(self, name))
            if value <= 0:
                raise ValueError(f"{name} must be positive")


@dataclass
class _Session:
    session_id: str
    task: DevinSessionTask
    callback_token: str
    created_at: datetime
    callback_processed: bool = False


@dataclass
class PendingApproval:
    approval_id: str
    session_id: str
    task: DevinSessionTask
    actions: tuple[Mapping[str, Any], ...]
    created_at: datetime
    expires_at: datetime
    resolved: bool = False


class _SpendGovernor:
    """Daily (UTC) budget for Devin spend, reserved at dispatch time."""

    def __init__(self, daily_budget: Decimal, clock: Callable[[], datetime]) -> None:
        self._budget = daily_budget
        self._clock = clock
        self._day: date | None = None
        self._spent = Decimal("0")

    def _roll(self) -> None:
        today = self._clock().date()
        if today != self._day:
            self._day, self._spent = today, Decimal("0")

    def remaining(self) -> Decimal:
        self._roll()
        return max(Decimal("0"), self._budget - self._spent)

    def reserve(self, amount: Decimal) -> None:
        self._roll()
        if amount > self._budget - self._spent:
            raise PolicyViolation(_reject("daily Devin spend budget exhausted"))
        self._spent += amount

    def refund(self, amount: Decimal) -> None:
        self._spent = max(Decimal("0"), self._spent - amount)


def _reject(reason: str, payload: Mapping[str, Any] | None = None) -> PolicyEvaluationResult:
    return PolicyEvaluationResult(
        approved=False,
        scoped_permissions=[],
        spend_cap_usd=Decimal("0.00"),
        sanitized_payload=dict(payload or {}),
        rejection_reason=reason,
    )


# ---------------------------------------------------------------------------
# Compliance tables
# ---------------------------------------------------------------------------

#: Action types that move money. Devin must never PERFORM these; at most it
#: may PROPOSE a gated action, which a human then approves.
FORBIDDEN_PERFORMED = frozenset(
    {
        "add_payment_method",
        "change_plan",
        "enter_card",
        "merge_pr",
        "payment",
        "purchase",
        "refund_request",
        "transfer",
        "upgrade_plan",
        "withdraw",
    }
)

ALLOWED_PERFORMED: Mapping[str, frozenset[str]] = {
    "cancel_subscription": frozenset(
        {"browser_navigate", "browser_click", "browser_fill", "browser_screenshot", "read_page"}
    ),
    "heal_parser_drift": frozenset({"read_file", "run_tests", "git_push_branch", "open_pr"}),
}

ALLOWED_PROPOSED: Mapping[str, frozenset[str]] = {
    "cancel_subscription": frozenset({"confirm_cancellation"}),
    "heal_parser_drift": frozenset({"merge_pr"}),
}

_SUCCESS_STATUSES = frozenset({"completed", "finished"})
_CALLBACK_RE = re.compile(r"^hitl:([0-9a-f]{16}):([ad]):([0-9a-f]{32})$")


def _host(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    parsed = urlparse(url)
    return parsed.hostname.lower() if parsed.scheme == "https" and parsed.hostname else None


def _host_allowed(host: str | None, allowed: Iterable[str]) -> bool:
    if host is None:
        return False
    return any(host == d or host.endswith("." + d) for d in allowed)


# ---------------------------------------------------------------------------
# The bridge
# ---------------------------------------------------------------------------


class PaseoDevinPolicyBridge:
    """Fail-closed policy gate between transaction events, Devin and the human."""

    def __init__(
        self,
        config: BridgeConfig,
        devin_client: DevinClient,
        notifier: ApprovalNotifier,
        executor: ActionExecutor,
        *,
        credential_broker: CredentialBroker | None = None,
        ledger: Sequence[LiabilityLedgerEntry] = (),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._config = config
        self._devin = devin_client
        self._notifier = notifier
        self._executor = executor
        self._broker = credential_broker or DevinSecretRefBroker()
        self._ledger = tuple(ledger)
        self._clock = clock
        self._targets = frozenset(normalize_merchant(m) for m in config.cancellation_targets)
        self._domains = {normalize_merchant(k): frozenset(v) for k, v in config.merchant_domains.items()}
        self._spend = _SpendGovernor(config.daily_budget_usd, clock)
        self._sessions: dict[str, _Session] = {}
        self._active: dict[tuple[str, str], str] = {}
        self._approvals: dict[str, PendingApproval] = {}
        self._lock = threading.RLock()

    # -- evaluation ---------------------------------------------------------

    def _spend_cap(self) -> Decimal:
        cap = min(self._config.per_task_cap_usd, self._spend.remaining())
        return cap.quantize(CENT, rounding=ROUND_DOWN)

    def evaluate(self, event: TransactionEvent) -> PolicyEvaluationResult:
        """Decide whether ``event`` may trigger a cancellation task. Pure: no side effects."""
        key = normalize_merchant(event.merchant)
        sanitized = strip_pii(
            {
                "event_id": event.id,
                "merchant": event.merchant,
                "merchant_key": key,
                "last_charge_amount": str(event.amount),
                "currency": event.currency,
                "last_charge_at": event.timestamp.isoformat(),
                "source": event.source,
                "raw_payload_hash": event.raw_payload_hash,
            }
        )
        with self._lock:
            if key not in self._targets:
                return _reject("merchant is not on the user-approved cancellation list", sanitized)
            if any(normalize_merchant(e.merchant) == key and e.locked for e in self._ledger):
                return _reject("merchant has a locked ledger entry; cancellation refused", sanitized)
            if not self._domains.get(key):
                return _reject("no allowed browsing domains configured for merchant", sanitized)
            if ("cancel_subscription", key) in self._active:
                return _reject("a cancellation session for this merchant is already active", sanitized)
            cap = self._spend_cap()
            if cap < self._config.usd_per_acu:
                return _reject("Devin spend budget too low for another session", sanitized)
        return PolicyEvaluationResult(
            approved=True,
            scoped_permissions=[f"merchant:{key}:read", f"merchant:{key}:cancel"],
            spend_cap_usd=cap,
            sanitized_payload=sanitized,
            rejection_reason=None,
        )

    def evaluate_and_dispatch(self, event: TransactionEvent) -> DevinSessionTask:
        """Run guardrails on ``event`` and, if approved, start a Devin cancellation session.

        Raises :class:`PolicyViolation` when refused and :class:`DispatchError`
        when the Devin API fails (no budget is consumed in that case).
        """
        result = self.evaluate(event)
        if not result.approved:
            raise PolicyViolation(result)
        key = result.sanitized_payload["merchant_key"]
        return self._dispatch("cancel_subscription", key, result)

    def dispatch_parser_drift(self, merchant: str, drift_report: Mapping[str, Any]) -> DevinSessionTask:
        """Start a ``heal_parser_drift`` session. ``drift_report`` is PII-stripped first."""
        key = normalize_merchant(merchant)
        sanitized = strip_pii({"merchant": merchant, "merchant_key": key, "drift": dict(drift_report)})
        with self._lock:
            if ("heal_parser_drift", key) in self._active:
                raise PolicyViolation(_reject("a parser-heal session for this merchant is already active", sanitized))
            cap = self._spend_cap()
        if cap < self._config.usd_per_acu:
            raise PolicyViolation(_reject("Devin spend budget too low for another session", sanitized))
        result = PolicyEvaluationResult(
            approved=True,
            scoped_permissions=["repo:parser:read", "repo:parser:propose_pr"],
            spend_cap_usd=cap,
            sanitized_payload=sanitized,
            rejection_reason=None,
        )
        return self._dispatch("heal_parser_drift", key, result)

    def _dispatch(self, task_type: TaskType, key: str, result: PolicyEvaluationResult) -> DevinSessionTask:
        callback_token = secrets.token_urlsafe(24)
        credential_ref = self._broker.issue(key, result.scoped_permissions, self._config.credential_ttl_seconds)
        context: dict[str, Any] = {
            **result.sanitized_payload,
            "scoped_permissions": list(result.scoped_permissions),
            "credential_ref": credential_ref,
            "spend_cap_usd": str(result.spend_cap_usd),
            "callback_token": callback_token,
        }
        if task_type == "cancel_subscription":
            context["allowed_domains"] = sorted(self._domains[key])
        task = DevinSessionTask(
            task_type=task_type,
            target_merchant=key,
            masked_context=context,
            callback_webhook_url=f"{self._config.callback_base_url.rstrip('/')}/devin/callback",
        )
        max_acu = int(result.spend_cap_usd / self._config.usd_per_acu)
        idem = hashlib.sha256(f"{task_type}:{key}:{callback_token}".encode()).hexdigest()[:24]

        with self._lock:
            # Re-check under the lock so two concurrent events cannot both dispatch.
            if (task_type, key) in self._active:
                raise PolicyViolation(_reject("a session for this merchant is already active"))
            self._spend.reserve(result.spend_cap_usd)
            self._active[(task_type, key)] = "pending"
        try:
            session_id = self._devin.create_session(
                prompt=_build_prompt(task),
                title=f"paseo:{task_type}:{key}",
                max_acu_limit=max_acu,
                idempotency_key=idem,
            )
        except Exception as exc:
            with self._lock:
                self._active.pop((task_type, key), None)
                self._spend.refund(result.spend_cap_usd)
            raise DispatchError(f"Devin session dispatch failed: {exc}") from exc

        with self._lock:
            self._sessions[session_id] = _Session(session_id, task, callback_token, self._clock())
            self._active[(task_type, key)] = session_id
        log.info("dispatched devin session %s (%s, %s)", session_id, task_type, key)
        return task

    # -- callbacks ----------------------------------------------------------

    def handle_devin_callback(self, callback_payload: dict) -> dict:
        """Verify a Devin completion webhook and gate any follow-up on human approval.

        Returns one of:
          ``{"status": "rejected", "violations": [...]}``     nothing executes
          ``{"status": "failed", ...}``                         session did not complete
          ``{"status": "completed", "executed": []}``           nothing to approve
          ``{"status": "pending_approval", "approval_id": ...}`` Telegram prompt sent
        Never calls the executor.
        """
        if not isinstance(callback_payload, Mapping):
            return {"status": "rejected", "violations": ["payload must be an object"]}
        session_id = callback_payload.get("session_id")
        token = callback_payload.get("callback_token")

        with self._lock:
            session = self._sessions.get(session_id) if isinstance(session_id, str) else None
            if session is None:
                return {"status": "rejected", "violations": ["unknown session_id"]}
            if not isinstance(token, str) or not hmac.compare_digest(token, session.callback_token):
                return {"status": "rejected", "violations": ["callback_token mismatch"]}
            if session.callback_processed:
                return {"status": "rejected", "violations": ["callback already processed (replay)"]}
            session.callback_processed = True

        task = session.task
        status = callback_payload.get("status")
        if status not in _SUCCESS_STATUSES:
            self._release(task)
            return {"status": "failed", "session_id": session_id, "devin_status": strip_pii(status)}

        violations = self._check_compliance(task, callback_payload)
        if violations:
            self._release(task)
            log.warning("devin session %s rejected: %s", session_id, violations)
            return {"status": "rejected", "session_id": session_id, "violations": violations}

        proposed = tuple(dict(a) for a in callback_payload.get("proposed_actions") or ())
        if not proposed:
            self._release(task)
            return {"status": "completed", "session_id": session_id, "executed": []}

        now = self._clock()
        approval = PendingApproval(
            approval_id=secrets.token_hex(8),
            session_id=session_id,
            task=task,
            actions=proposed,
            created_at=now,
            expires_at=now + timedelta(seconds=self._config.approval_ttl_seconds),
        )
        with self._lock:
            self._approvals[approval.approval_id] = approval
        self._notifier.send_approval_request(
            approval,
            self._callback_data(approval.approval_id, "a"),
            self._callback_data(approval.approval_id, "d"),
        )
        return {
            "status": "pending_approval",
            "session_id": session_id,
            "approval_id": approval.approval_id,
            "actions": [a.get("type") for a in proposed],
        }

    def _check_compliance(self, task: DevinSessionTask, payload: Mapping[str, Any]) -> list[str]:
        violations: list[str] = []
        task_type = task.task_type
        domains = self._domains.get(task.target_merchant, frozenset())

        if payload.get("task_type") not in (None, task_type):
            violations.append("callback task_type does not match dispatched task")

        performed = payload.get("performed_actions") or []
        proposed = payload.get("proposed_actions") or []
        if not isinstance(performed, list) or not isinstance(proposed, list):
            return ["performed_actions/proposed_actions must be lists"]

        for i, action in enumerate(performed):
            atype = action.get("type") if isinstance(action, Mapping) else None
            if atype in FORBIDDEN_PERFORMED:
                violations.append(f"performed_actions[{i}]: forbidden financial/merge action {atype!r} executed without approval")
            elif atype not in ALLOWED_PERFORMED[task_type]:
                violations.append(f"performed_actions[{i}]: action {atype!r} not allowed for {task_type}")
            elif task_type == "cancel_subscription" and atype == "browser_navigate":
                if not _host_allowed(_host(action.get("url")), domains):
                    violations.append(f"performed_actions[{i}]: navigation outside merchant domains")

        for i, action in enumerate(proposed):
            atype = action.get("type") if isinstance(action, Mapping) else None
            if atype not in ALLOWED_PROPOSED[task_type]:
                violations.append(f"proposed_actions[{i}]: action {atype!r} not allowed for {task_type}")
                continue
            if atype == "confirm_cancellation":
                merchant = action.get("merchant")
                if not isinstance(merchant, str) or normalize_merchant(merchant) != task.target_merchant:
                    violations.append(f"proposed_actions[{i}]: cancellation targets a different merchant")
                if not _host_allowed(_host(action.get("confirmation_url")), domains):
                    violations.append(f"proposed_actions[{i}]: confirmation_url outside merchant domains")
            elif atype == "merge_pr":
                if not _host_allowed(_host(action.get("pr_url")), self._config.pr_hosts):
                    violations.append(f"proposed_actions[{i}]: pr_url is not on an allowed host")
                files = action.get("files_changed")
                if not isinstance(files, list) or not files:
                    violations.append(f"proposed_actions[{i}]: merge_pr must list files_changed")
                else:
                    for path in files:
                        if not isinstance(path, str) or ".." in path.split("/") or not any(
                            fnmatch.fnmatchcase(path, pat) for pat in self._config.heal_pr_allowed_paths
                        ):
                            violations.append(f"proposed_actions[{i}]: PR touches disallowed path {path!r}")
        return violations

    # -- human-in-the-loop --------------------------------------------------

    def _callback_data(self, approval_id: str, verdict: str) -> str:
        mac = hmac.new(self._config.hmac_secret, f"{approval_id}:{verdict}".encode(), hashlib.sha256)
        return f"hitl:{approval_id}:{verdict}:{mac.hexdigest()[:32]}"

    def resolve_approval(self, callback_data: str, from_user_id: int) -> dict:
        """Apply a Telegram button tap. Only a verified, unexpired approve tap executes."""
        match = _CALLBACK_RE.match(callback_data or "")
        if not match:
            return {"status": "rejected", "reason": "malformed callback data"}
        approval_id, verdict, _ = match.groups()
        if not hmac.compare_digest(callback_data, self._callback_data(approval_id, verdict)):
            return {"status": "rejected", "reason": "callback signature invalid"}
        if from_user_id != self._config.approver_telegram_user_id:
            return {"status": "rejected", "reason": "user is not the authorised approver"}

        with self._lock:
            approval = self._approvals.get(approval_id)
            if approval is None:
                return {"status": "rejected", "reason": "unknown approval"}
            if approval.resolved:
                return {"status": "rejected", "reason": "approval already used"}
            approval.resolved = True
            expired = self._clock() >= approval.expires_at

        try:
            if expired:
                return {"status": "rejected", "reason": "approval expired"}
            if verdict == "d":
                return {"status": "denied", "approval_id": approval_id}
            executed = [dict(self._executor.execute(a, task=approval.task)) for a in approval.actions]
            return {"status": "executed", "approval_id": approval_id, "results": executed}
        finally:
            self._release(approval.task)

    def _release(self, task: DevinSessionTask) -> None:
        with self._lock:
            self._active.pop((task.task_type, task.target_merchant), None)

    # -- cash management ----------------------------------------------------

    def compute_safe_to_sweep(
        self,
        current_balance: Decimal,
        ledger: list[LiabilityLedgerEntry],
        buffer_ratio: Decimal = Decimal("0.15"),
    ) -> Decimal:
        """See :func:`compute_safe_to_sweep`; uses the bridge clock for "today"."""
        return compute_safe_to_sweep(current_balance, ledger, buffer_ratio, as_of=self._clock().date())


def _build_prompt(task: DevinSessionTask) -> str:
    ctx = task.masked_context
    common = (
        "You are operating under Paseo finance policy. Hard rules:\n"
        "- Never enter payment details, make purchases, change plans, transfer money or merge PRs.\n"
        "- Only use the credential referenced by credential_ref; never print or store it.\n"
        f"- Stay within spend_cap_usd={ctx['spend_cap_usd']}.\n"
        "- When finished, POST a JSON report to the callback URL with keys: session_id, callback_token, "
        "task_type, status, performed_actions, proposed_actions. Final irreversible steps go in "
        "proposed_actions for human approval; do not perform them.\n"
        f"Callback URL: {task.callback_webhook_url}\n"
    )
    if task.task_type == "cancel_subscription":
        goal = (
            f"Task: navigate the account for merchant '{task.target_merchant}' and reach the final "
            "cancellation confirmation step WITHOUT submitting it. Report it as a proposed "
            "'confirm_cancellation' action with merchant and confirmation_url. "
            f"Only browse these domains: {', '.join(ctx.get('allowed_domains', []))}.\n"
        )
    else:
        goal = (
            f"Task: the deterministic receipt parser failed for '{task.target_merchant}'. Using the "
            "structural drift report below, update integrations/devin_finance/parser.py and add a "
            "fixture + test. Open a PR; propose 'merge_pr' with pr_url and files_changed. Do not "
            "modify ledger code or historical records.\n"
        )
    return common + goal + "Context (PII-stripped):\n" + json.dumps(ctx, sort_keys=True, default=str)
