# Devin finance policy bridge

A Python module that lets an autonomous personal-finance and subscription-killer bot hand work to [Devin](https://devin.ai) sessions under Paseo-style guardrails. It is fail-closed: anything not explicitly allowed is refused. No money moves and no PR merges on Devin's word alone. Either one needs a verified one-tap approval from a human on Telegram first.

## Architecture

```text
 ┌──────────────────┐   ┌──────────────────┐
 │  Bank webhook    │   │  Email receipt   │
 │  (JSON, amount   │   │  (HTML)          │
 │   as string)     │   │                  │
 └────────┬─────────┘   └────────┬─────────┘
          │                      │
          ▼                      ▼
 ┌─────────────────────────────────────────┐      parse fails / markup drift
 │  Deterministic parser   (parser.py)     │──────────────────────────────┐
 │  • DOM markers + anchored regex         │                              │
 │  • strict amount format, cross-checked  │                              │
 │  • validated into TransactionEvent      │                              │
 └────────┬───────────────────┬────────────┘                              │
          │                   │ append (hash-chained, no update/delete)   │
          │                   ▼                                           │
          │        ┌──────────────────────┐                               │
          │        │ AppendOnlyLedger     │                               │
          │        └──────────────────────┘                               │
          ▼                                                               ▼
 ┌─────────────────────────────────────────────────────────────────────────────┐
 │  Paseo policy core   (policy_bridge.PaseoDevinPolicyBridge)                │
 │  • merchant must be on the user's kill list and not `locked`               │
 │  • PII stripped (key-based + regex for email/card/IBAN/SSN/phone)          │
 │  • spend cap = min(per-task cap, remaining daily budget) → max_acu_limit   │
 │  • scoped credential *reference* only (merchant:<m>:read / :cancel)        │
 │  • one active session per (task_type, merchant)                            │
 └────────┬────────────────────────────────────────────────────────────────────┘
          │ cancel_subscription / heal_parser_drift  (DevinSessionTask)
          ▼
 ┌──────────────────────────┐   completion webhook   ┌──────────────────────────┐
 │  Devin Session API       │───────────────────────►│ handle_devin_callback()  │
 │  POST /v1/sessions       │                        │ • known session + token  │
 └──────────────────────────┘                        │ • replay protection      │
                                                     │ • performed: allowlist,  │
                                                     │   no money movement,     │
                                                     │   merchant domains only  │
                                                     │ • proposed: allowlist,   │
                                                     │   PR path allowlist      │
                                                     └───────────┬──────────────┘
                                                                 │ pending_approval
                                                                 ▼
                                                     ┌──────────────────────────┐
                                                     │ Telegram HITL (1 tap)    │
                                                     │ HMAC-signed callback,    │
                                                     │ approver id, TTL, 1-use  │
                                                     └───────────┬──────────────┘
                                                                 │ approved
                                                                 ▼
                                                     ┌──────────────────────────┐
                                                     │ ActionExecutor           │
                                                     │ (submit cancel / merge)  │
                                                     └──────────────────────────┘
```

## Modules

| File | Purpose |
| --- | --- |
| `schemas.py` | Pydantic v2 models. All are strict, frozen and reject extra keys. Money must be a `Decimal` with two decimal places; floats are rejected. |
| `policy_bridge.py` | `PaseoDevinPolicyBridge` (`evaluate`, `evaluate_and_dispatch`, `dispatch_parser_drift`, `handle_devin_callback`, `resolve_approval`, `compute_safe_to_sweep`), the HTTP clients for Devin and Telegram, and `strip_pii`. |
| `parser.py` | `ReceiptParser` (deterministic HTML extraction plus `validate_candidate` grounding for LLM output), `parse_bank_webhook`, `AppendOnlyLedger`, and `ReceiptIngestor`, which holds the drift hook. |

### Devin's proposals vs. what it performed

Devin's completion report has two lists:

- **`performed_actions`**: steps Devin has already taken. They are audited against a per-task allowlist. Any money-moving or merge action in this list (`payment`, `transfer`, `merge_pr`, …) rejects the whole session.
- **`proposed_actions`**: irreversible final steps that Devin is asked *not* to take. Examples are `confirm_cancellation` and `merge_pr`. They are checked first, then held until someone taps Approve on Telegram. Only after that tap does `ActionExecutor.execute` run.

### Safe-to-sweep

```
reserved = Σ bills due in [today, today + 30 days) × (1 + buffer_ratio)   # buffer_ratio defaults to 0.15
safe     = max(0, balance − reserved), rounded down to the cent
```

- Every due date of each bill inside the window is counted, so a weekly bill counts 4–5 times.
- An overdue bill is still reserved.
- Every ledger entry is reserved. `locked` only means "never target this merchant for cancellation".

### Parser drift

If a receipt fails extraction, the following happens:

1. The receipt is quarantined, keyed only by its hash. It never reaches the ledger.
2. A structural fingerprint of the markup is computed from tag names and marker attributes only, with no text.
3. That fingerprint goes to `dispatch_parser_drift`.

Each (merchant, fingerprint) pair dispatches at most once. A heal PR may only touch `parser.py`, `tests/fixtures/receipts/*` and `tests/test_devin_finance_*.py`. Ledger code and history are out of bounds.

## Setup

```bash
python -m venv .venv
```

```bash
source .venv/bin/activate
```

```bash
pip install -r integrations/devin_finance/requirements.txt
```

```bash
pytest
```

Environment variables used by the default HTTP clients:

| Variable | Used by |
| --- | --- |
| `DEVIN_API_KEY` | `HttpDevinClient` (`Authorization: Bearer …` to `https://api.devin.ai/v1/sessions`) |
| `TELEGRAM_BOT_TOKEN` | `TelegramApprovalNotifier` |
| `TELEGRAM_APPROVER_CHAT_ID` | Chat that receives approval prompts |

Store merchant logins as Devin org secrets named `PASEO_FIN_<MERCHANT_KEY>_CANCEL` or `PASEO_FIN_<MERCHANT_KEY>_READ`. Each login should only be able to view billing and cancel. The bridge passes Devin the secret's *name*, never its value.

Wiring:

```python
from decimal import Decimal
from integrations.devin_finance import BridgeConfig, PaseoDevinPolicyBridge
from integrations.devin_finance.policy_bridge import HttpDevinClient, TelegramApprovalNotifier

bridge = PaseoDevinPolicyBridge(
    BridgeConfig(
        callback_base_url="https://bot.example.com/hooks",
        hmac_secret=SECRET_32_BYTES,
        approver_telegram_user_id=123456789,
        cancellation_targets=frozenset({"Netflix"}),
        merchant_domains={"Netflix": frozenset({"netflix.com"})},
        per_task_cap_usd=Decimal("5.00"),
        daily_budget_usd=Decimal("20.00"),
    ),
    devin_client=HttpDevinClient(),
    notifier=TelegramApprovalNotifier(),
    executor=MyExecutor(),          # you implement: performs approved actions
    ledger=liability_entries,
)

# HTTP layer (your web framework):
#   POST /hooks/devin/callback  -> bridge.handle_devin_callback(request.json)
#   Telegram callback_query     -> bridge.resolve_approval(q.data, q.from_user.id)
```

## Known limits

- Session, approval and spend state lives in memory. A multi-process deployment needs a shared store such as Redis or Postgres behind `_sessions`, `_approvals` and the spend governor.
- Devin does not sign its webhooks. Authenticity relies on an unguessable per-session `callback_token` that Devin is told to echo back. Put the callback endpoint behind TLS, and add a gateway signature if one is available.
- The Devin request fields (`prompt`, `title`, `idempotent`, `max_acu_limit`, `tags`) follow the v1 Sessions API. Check them against current Devin docs before going live.
- PII stripping is pattern-based. It cannot catch a person's name embedded in a merchant descriptor such as `PAYPAL *JANEDOE`.
- This is a Python port of the fail-closed rules in Paseo's TypeScript policy core (`extensions/paseo-team-core/policy-core.ts`). It does not call that core at runtime.
