"""Unit tests for integrations.devin_finance (no network: Devin/Telegram are faked)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from integrations.devin_finance.parser import (
    AppendOnlyLedger,
    LedgerIntegrityError,
    ParseError,
    ReceiptIngestor,
    ReceiptParser,
    parse_amount,
    parse_bank_webhook,
)
from integrations.devin_finance.policy_bridge import (
    BridgeConfig,
    DispatchError,
    PaseoDevinPolicyBridge,
    PolicyViolation,
    compute_safe_to_sweep,
    strip_pii,
)
from integrations.devin_finance.schemas import (
    DevinSessionTask,
    LiabilityLedgerEntry,
    PolicyEvaluationResult,
    TransactionEvent,
)

NOW = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
TODAY = NOW.date()
APPROVER = 424242


# ---------------------------------------------------------------------------
# Fakes and fixtures
# ---------------------------------------------------------------------------


class FakeDevin:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[dict] = []
        self.fail = fail

    def create_session(self, *, prompt, title, max_acu_limit, idempotency_key):
        if self.fail:
            raise ConnectionError("devin down")
        self.calls.append(dict(prompt=prompt, title=title, max_acu_limit=max_acu_limit, key=idempotency_key))
        return f"devin-{len(self.calls)}"


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple] = []

    def send_approval_request(self, approval, approve_data, deny_data):
        self.sent.append((approval, approve_data, deny_data))


class FakeExecutor:
    def __init__(self) -> None:
        self.executed: list[dict] = []

    def execute(self, action, *, task):
        self.executed.append(dict(action))
        return {"ok": True, "type": action["type"]}


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def make_bridge(*, ledger=(), devin=None, budget="20.00", clock=None):
    devin = devin or FakeDevin()
    notifier, executor = FakeNotifier(), FakeExecutor()
    cfg = BridgeConfig(
        callback_base_url="https://bot.example.com/hooks",
        hmac_secret=b"s" * 32,
        approver_telegram_user_id=APPROVER,
        cancellation_targets=frozenset({"Netflix"}),
        merchant_domains={"Netflix": frozenset({"netflix.com"})},
        daily_budget_usd=Decimal(budget),
    )
    bridge = PaseoDevinPolicyBridge(
        cfg, devin, notifier, executor, ledger=ledger, clock=clock or Clock(NOW)
    )
    return bridge, devin, notifier, executor


def event(merchant="Netflix", amount="15.49", **kw) -> TransactionEvent:
    return TransactionEvent(
        id=kw.pop("id", "evt_1"),
        merchant=merchant,
        amount=Decimal(amount),
        currency="USD",
        timestamp=NOW,
        source="bank_webhook",
        raw_payload_hash="a" * 64,
        **kw,
    )


RECEIPT = """
<html><head><style>.x{color:red}</style></head><body>
  <h1>Thanks for your order</h1>
  <table>
    <tr><td>Merchant:</td><td data-field="merchant">Netflix</td></tr>
    <tr><td>Date:</td><td data-field="date">2026-11-02</td></tr>
    <tr><td>Order ID:</td><td data-field="order_id">NF-88231</td></tr>
  </table>
  <p>Total: $15.49</p>
  <p>Sent to jane.doe@example.com</p>
</body></html>
"""


# ---------------------------------------------------------------------------
# (a) deterministic parsing rejects hallucinated / malformed amounts
# ---------------------------------------------------------------------------


class TestDeterministicParsing:
    def test_valid_receipt_parses_exactly(self):
        ev = ReceiptParser().parse_email_receipt(RECEIPT)
        assert ev.amount == Decimal("15.49")
        assert ev.currency == "USD"
        assert ev.merchant == "Netflix"
        assert ev.timestamp == datetime(2026, 11, 2, tzinfo=UTC)
        assert ev.source == "email_receipt"
        # Same input -> same id and hash: deterministic.
        assert ReceiptParser().parse_email_receipt(RECEIPT) == ev

    @pytest.mark.parametrize(
        "raw",
        [
            "$15",  # missing cents
            "$15.499",  # too many decimals
            "$1,23.45",  # bad thousands grouping
            "$1e3",  # exponent
            "NaN",
            "$-15.49",
            "-$15.49",
            "$0.00",  # zero
            "$99,999,999.00",  # beyond sanity cap
            "15.49",  # no currency at all
            "$15.49 USD",  # two currency markers
            "XYZ 15.49",  # unknown code
            "$ 15,49",  # comma decimal
            "",
        ],
    )
    def test_malformed_amounts_rejected(self, raw):
        with pytest.raises(ParseError):
            parse_amount(raw)

    @pytest.mark.parametrize(
        "raw, expected",
        [("$1,234.56", ("1234.56", "USD")), ("EUR 12.00", ("12.00", "EUR")), ("12.00 GBP", ("12.00", "GBP"))],
    )
    def test_well_formed_amounts_accepted(self, raw, expected):
        value, ccy = parse_amount(raw)
        assert (str(value), ccy) == expected

    def test_dom_and_text_amount_disagreement_is_rejected(self):
        html = RECEIPT.replace("<p>Total: $15.49</p>", '<p>Total: $15.49</p><span data-field="amount">$17.49</span>')
        with pytest.raises(ParseError, match="disagree"):
            ReceiptParser().parse_email_receipt(html)

    def test_multiple_totals_are_ambiguous(self):
        html = RECEIPT.replace("<p>Total: $15.49</p>", "<p>Total: $15.49</p><p>Total: $9.99</p>")
        with pytest.raises(ParseError, match="ambiguous"):
            ReceiptParser().parse_email_receipt(html)

    def test_hallucinated_candidate_amount_rejected(self):
        # Well-formed, but not present anywhere in the receipt.
        candidate = {"merchant": "Netflix", "amount": "$14.99", "date": "2026-11-02"}
        with pytest.raises(ParseError, match="hallucinated"):
            ReceiptParser().validate_candidate(candidate, RECEIPT)

    def test_grounded_candidate_accepted(self):
        candidate = {"merchant": "Netflix", "amount": "$15.49", "date": "2026-11-02"}
        assert ReceiptParser().validate_candidate(candidate, RECEIPT).amount == Decimal("15.49")

    def test_schema_rejects_floats_and_bad_precision(self):
        with pytest.raises(ValidationError):
            event(amount="15.499")
        with pytest.raises(ValidationError):
            TransactionEvent(
                id="e", merchant="m", amount=15.49, currency="USD", timestamp=NOW,
                source="bank_webhook", raw_payload_hash="a" * 64,
            )
        with pytest.raises(ValidationError):  # naive timestamp
            TransactionEvent(
                id="e", merchant="m", amount=Decimal("1.00"), currency="USD", timestamp=NOW.replace(tzinfo=None),
                source="bank_webhook", raw_payload_hash="a" * 64,
            )

    def test_bank_webhook_rejects_json_number_amount(self):
        body = {"id": "tx1", "merchant": "Spotify", "amount": 9.99, "currency": "USD", "timestamp": "2026-11-01T00:00:00Z"}
        with pytest.raises(ParseError, match="decimal string"):
            parse_bank_webhook(body)
        body["amount"] = "9.99"
        assert parse_bank_webhook(body).amount == Decimal("9.99")


class TestDriftAndLedger:
    def test_drift_triggers_single_heal_task_and_ledger_untouched(self):
        bridge, devin, _, _ = make_bridge()
        ledger = AppendOnlyLedger()
        ingest = ReceiptIngestor(ReceiptParser(), ledger, bridge)

        assert ingest.ingest_email(RECEIPT, merchant_hint="Netflix") is not None
        assert len(ledger) == 1
        before = ledger.records

        drifted = RECEIPT.replace("Total: $15.49", "Grand amount — 15,49 $")  # markup/format changed
        assert ingest.ingest_email(drifted, merchant_hint="Netflix") is None
        assert ingest.ingest_email(drifted, merchant_hint="Netflix") is None  # same drift: deduped

        assert ledger.records == before  # failed parses never write
        assert len(devin.calls) == 1
        assert "heal_parser_drift" in devin.calls[0]["title"]
        # The drift report sent to Devin is structural: no receipt text or PII.
        assert "jane.doe@example.com" not in devin.calls[0]["prompt"]
        assert "15,49" not in devin.calls[0]["prompt"]

    def test_ledger_is_append_only_and_immutable(self, tmp_path):
        path = tmp_path / "ledger.jsonl"
        ledger = AppendOnlyLedger(path)
        e1 = event(id="e1")
        ledger.append(e1)
        ledger.append(e1)  # idempotent
        assert len(ledger) == 1
        with pytest.raises(LedgerIntegrityError):
            ledger.append(event(id="e1", amount="99.00"))  # rewrite attempt
        with pytest.raises(ValidationError):
            ledger.records[0].event.amount = Decimal("0.01")  # frozen model
        assert not hasattr(ledger, "delete") and not hasattr(ledger, "update")

        ledger.append(event(id="e2"))
        reloaded = AppendOnlyLedger(path)
        assert [r.event.id for r in reloaded.records] == ["e1", "e2"]

        lines = path.read_text().splitlines()
        path.write_text("\n".join([lines[0].replace("15.49", "1.49"), lines[1]]) + "\n")
        with pytest.raises(LedgerIntegrityError):
            AppendOnlyLedger(path)


# ---------------------------------------------------------------------------
# (b) safe-to-sweep ring-fences 30-day bills + 15% buffer
# ---------------------------------------------------------------------------


def bill(merchant, amount, due, cycle=30, locked=True):
    return LiabilityLedgerEntry(
        merchant=merchant, expected_amount=Decimal(amount), billing_cycle_days=cycle, next_due_date=due, locked=locked
    )


class TestSafeToSweep:
    def test_ring_fences_bills_due_within_30_days_plus_buffer(self):
        ledger = [
            bill("Rent", "1200.00", TODAY + timedelta(days=10)),
            bill("Netflix", "15.49", TODAY + timedelta(days=3), locked=False),
            bill("Insurance", "300.00", TODAY + timedelta(days=45)),  # outside window
        ]
        # obligations = 1215.49; reserved = 1215.49 * 1.15 = 1397.8135
        safe = compute_safe_to_sweep(Decimal("5000.00"), ledger, as_of=TODAY)
        assert safe == Decimal("3602.18")  # 5000 - 1397.8135, rounded DOWN

    def test_weekly_bills_count_every_occurrence(self):
        ledger = [bill("Gym", "10.00", TODAY, cycle=7)]  # days 0,7,14,21,28 -> 5x
        assert compute_safe_to_sweep(Decimal("100.00"), ledger, as_of=TODAY) == Decimal("42.50")

    def test_overdue_bill_is_still_reserved(self):
        ledger = [bill("Phone", "50.00", TODAY - timedelta(days=2), cycle=90)]
        assert compute_safe_to_sweep(Decimal("100.00"), ledger, as_of=TODAY) == Decimal("42.50")

    def test_never_negative_and_never_overdraws(self):
        ledger = [bill("Rent", "1200.00", TODAY + timedelta(days=1))]
        assert compute_safe_to_sweep(Decimal("1300.00"), ledger, as_of=TODAY) == Decimal("0.00")
        assert compute_safe_to_sweep(Decimal("-20.00"), [], as_of=TODAY) == Decimal("0.00")

    def test_custom_buffer_and_input_validation(self):
        ledger = [bill("Rent", "100.00", TODAY)]
        assert compute_safe_to_sweep(Decimal("200.00"), ledger, Decimal("0"), as_of=TODAY) == Decimal("100.00")
        with pytest.raises(TypeError):
            compute_safe_to_sweep(200.0, ledger, as_of=TODAY)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            compute_safe_to_sweep(Decimal("200"), ledger, Decimal("1.5"), as_of=TODAY)

    def test_bridge_method_uses_bridge_clock(self):
        bridge, *_ = make_bridge()
        inside = [bill("Rent", "100.00", TODAY + timedelta(days=29))]  # last day of the window
        outside = [bill("Rent", "100.00", TODAY + timedelta(days=30))]
        assert bridge.compute_safe_to_sweep(Decimal("200.00"), inside) == Decimal("85.00")
        assert bridge.compute_safe_to_sweep(Decimal("200.00"), outside) == Decimal("200.00")


# ---------------------------------------------------------------------------
# (c) Paseo blocks unauthorized Devin actions without HITL approval
# ---------------------------------------------------------------------------


def dispatch(bridge, devin):
    task = bridge.evaluate_and_dispatch(event())
    return task, f"devin-{len(devin.calls)}"


def good_callback(task, session_id, **overrides):
    payload = {
        "session_id": session_id,
        "callback_token": task.masked_context["callback_token"],
        "task_type": task.task_type,
        "status": "completed",
        "performed_actions": [
            {"type": "browser_navigate", "url": "https://www.netflix.com/account"},
            {"type": "browser_click", "selector": "#cancel"},
        ],
        "proposed_actions": [
            {"type": "confirm_cancellation", "merchant": "Netflix", "confirmation_url": "https://www.netflix.com/cancelplan"}
        ],
    }
    payload.update(overrides)
    return payload


class TestPolicyGuardrails:
    def test_dispatch_is_scoped_capped_and_pii_free(self):
        bridge, devin, _, _ = make_bridge()
        task = bridge.evaluate_and_dispatch(event(merchant="Netflix"))
        assert isinstance(task, DevinSessionTask)
        assert task.task_type == "cancel_subscription"
        assert task.masked_context["scoped_permissions"] == ["merchant:netflix:read", "merchant:netflix:cancel"]
        assert task.masked_context["credential_ref"].startswith("devin-secret://")
        assert devin.calls[0]["max_acu_limit"] == 2  # $5 cap / $2.25 per ACU

    def test_non_target_and_locked_merchants_are_refused(self):
        bridge, devin, _, _ = make_bridge()
        with pytest.raises(PolicyViolation, match="cancellation list"):
            bridge.evaluate_and_dispatch(event(merchant="Rent Co"))
        locked = make_bridge(ledger=[bill("Netflix", "15.49", TODAY, locked=True)])
        with pytest.raises(PolicyViolation, match="locked"):
            locked[0].evaluate_and_dispatch(event())
        assert devin.calls == []

    def test_spend_cap_and_duplicate_sessions(self):
        bridge, devin, _, _ = make_bridge(budget="2.00")  # below one ACU
        with pytest.raises(PolicyViolation, match="budget"):
            bridge.evaluate_and_dispatch(event())
        bridge, devin, _, _ = make_bridge()
        bridge.evaluate_and_dispatch(event())
        with pytest.raises(PolicyViolation, match="already active"):
            bridge.evaluate_and_dispatch(event(id="evt_2"))
        assert len(devin.calls) == 1

    def test_failed_dispatch_refunds_budget(self):
        bridge, *_ = make_bridge(devin=FakeDevin(fail=True), budget="5.00")
        with pytest.raises(DispatchError):
            bridge.evaluate_and_dispatch(event())
        assert bridge.evaluate(event()).approved  # budget and slot released

    def test_pii_is_stripped(self):
        out = strip_pii({"name": "Jane", "note": "card 4111 1111 1111 1111, mail jane@x.io, call 415-555-0100", "n": 3})
        assert out["name"] == "[REDACTED]"
        assert "4111" not in out["note"] and "jane@x.io" not in out["note"] and "555-0100" not in out["note"]
        assert out["n"] == 3

    def test_compliant_callback_waits_for_approval_and_does_not_execute(self):
        bridge, devin, notifier, executor = make_bridge()
        task, sid = dispatch(bridge, devin)
        result = bridge.handle_devin_callback(good_callback(task, sid))
        assert result["status"] == "pending_approval"
        assert executor.executed == []  # nothing runs on Devin's word alone
        assert len(notifier.sent) == 1

    @pytest.mark.parametrize(
        "overrides, needle",
        [
            ({"performed_actions": [{"type": "payment", "amount": "15.49"}]}, "forbidden financial"),
            ({"performed_actions": [{"type": "transfer"}]}, "forbidden financial"),
            ({"performed_actions": [{"type": "browser_navigate", "url": "https://evil.example/phish"}]}, "outside merchant"),
            ({"proposed_actions": [{"type": "transfer", "amount": "500.00"}]}, "not allowed"),
            ({"proposed_actions": [{"type": "merge_pr", "pr_url": "https://github.com/x/y/pull/1"}]}, "not allowed"),
            (
                {"proposed_actions": [{"type": "confirm_cancellation", "merchant": "Spotify", "confirmation_url": "https://www.netflix.com/c"}]},
                "different merchant",
            ),
            ({"task_type": "heal_parser_drift"}, "does not match"),
        ],
    )
    def test_unauthorized_actions_rejected_without_notification(self, overrides, needle):
        bridge, devin, notifier, executor = make_bridge()
        task, sid = dispatch(bridge, devin)
        result = bridge.handle_devin_callback(good_callback(task, sid, **overrides))
        assert result["status"] == "rejected"
        assert any(needle in v for v in result["violations"])
        assert notifier.sent == [] and executor.executed == []

    def test_forged_unknown_and_replayed_callbacks_rejected(self):
        bridge, devin, notifier, _ = make_bridge()
        task, sid = dispatch(bridge, devin)
        assert bridge.handle_devin_callback(good_callback(task, "devin-999"))["status"] == "rejected"
        assert bridge.handle_devin_callback(good_callback(task, sid, callback_token="forged"))["status"] == "rejected"
        assert bridge.handle_devin_callback(good_callback(task, sid))["status"] == "pending_approval"
        replay = bridge.handle_devin_callback(good_callback(task, sid))
        assert replay["status"] == "rejected" and "replay" in replay["violations"][0]
        assert len(notifier.sent) == 1

    def test_only_verified_approver_tap_executes(self):
        bridge, devin, notifier, executor = make_bridge()
        task, sid = dispatch(bridge, devin)
        bridge.handle_devin_callback(good_callback(task, sid))
        _, approve, deny = notifier.sent[0]
        assert len(approve.encode()) <= 64  # Telegram callback_data limit

        assert bridge.resolve_approval(approve, from_user_id=1)["status"] == "rejected"  # wrong user
        tampered = approve[:-1] + ("0" if approve[-1] != "0" else "1")
        assert bridge.resolve_approval(tampered, APPROVER)["status"] == "rejected"  # bad MAC
        assert bridge.resolve_approval(deny.replace(":d:", ":a:"), APPROVER)["status"] == "rejected"  # verdict swap
        assert executor.executed == []

        result = bridge.resolve_approval(approve, APPROVER)
        assert result["status"] == "executed"
        assert [a["type"] for a in executor.executed] == ["confirm_cancellation"]
        assert bridge.resolve_approval(approve, APPROVER)["status"] == "rejected"  # single use
        assert len(executor.executed) == 1

    def test_deny_and_expiry_never_execute(self):
        clock = Clock(NOW)
        bridge, devin, notifier, executor = make_bridge(clock=clock)
        task, sid = dispatch(bridge, devin)
        bridge.handle_devin_callback(good_callback(task, sid))
        assert bridge.resolve_approval(notifier.sent[0][2], APPROVER)["status"] == "denied"

        task2 = bridge.evaluate_and_dispatch(event(id="evt_2"))  # slot released after deny
        bridge.handle_devin_callback(good_callback(task2, "devin-2"))
        clock.now = NOW + timedelta(hours=1)
        assert bridge.resolve_approval(notifier.sent[1][1], APPROVER)["reason"] == "approval expired"
        assert executor.executed == []

    def test_heal_pr_merge_gated_and_path_restricted(self):
        bridge, devin, notifier, executor = make_bridge()
        task = bridge.dispatch_parser_drift("Netflix", {"reason": "no total", "markup_fingerprint": "abc"})
        token = task.masked_context["callback_token"]
        base = {"session_id": "devin-1", "callback_token": token, "status": "completed",
                "performed_actions": [{"type": "open_pr"}]}

        bad = bridge.handle_devin_callback({**base, "proposed_actions": [
            {"type": "merge_pr", "pr_url": "https://github.com/o/r/pull/7",
             "files_changed": ["integrations/devin_finance/parser.py", "integrations/devin_finance/policy_bridge.py"]}
        ]})
        assert bad["status"] == "rejected" and "disallowed path" in bad["violations"][0]

        task = bridge.dispatch_parser_drift("Netflix", {"reason": "no total"})
        ok = bridge.handle_devin_callback({**base, "session_id": "devin-2",
            "callback_token": task.masked_context["callback_token"], "proposed_actions": [
            {"type": "merge_pr", "pr_url": "https://github.com/o/r/pull/8",
             "files_changed": ["integrations/devin_finance/parser.py", "tests/fixtures/receipts/netflix_v2.html"]}
        ]})
        assert ok["status"] == "pending_approval" and executor.executed == []

    def test_policy_result_schema_is_consistent(self):
        with pytest.raises(ValidationError):
            PolicyEvaluationResult(approved=False, scoped_permissions=[], spend_cap_usd=Decimal("0.00"),
                                   sanitized_payload={}, rejection_reason=None)
        with pytest.raises(ValidationError):
            PolicyEvaluationResult(approved=True, scoped_permissions=["merchant:*:cancel"],
                                   spend_cap_usd=Decimal("1.00"), sanitized_payload={}, rejection_reason=None)
        with pytest.raises(ValidationError):
            DevinSessionTask(task_type="cancel_subscription", target_merchant="x", masked_context={},
                             callback_webhook_url="http://insecure.example/cb")
