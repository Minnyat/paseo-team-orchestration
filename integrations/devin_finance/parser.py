"""Deterministic receipt extraction, drift detection and an append-only ledger.

Extraction never guesses. A field is accepted only if it was found by an
explicit DOM marker (``data-field`` / microdata ``itemprop``) or an anchored
regex over the visible text, and every money value must match a strict
format (two decimal places, no exponents, no negatives). When two sources
disagree, or a field is missing, parsing fails — it does not pick one.

On failure the :class:`ReceiptIngestor` computes a *structural* fingerprint of
the markup (tags and marker attributes only, no text, so no PII) and asks the
policy bridge for a ``heal_parser_drift`` Devin session. The ledger is never
touched by a failed parse, and it has no update or delete operations at all.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError

from .schemas import DevinSessionTask, TransactionEvent

__all__ = [
    "AppendOnlyLedger",
    "LedgerIntegrityError",
    "LedgerRecord",
    "ParseError",
    "ReceiptIngestor",
    "ReceiptParser",
    "parse_amount",
    "parse_bank_webhook",
]

log = logging.getLogger(__name__)

MAX_SANE_AMOUNT = Decimal("50000.00")

_SYMBOL_CURRENCY = {"$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY"}
_KNOWN_CODES = frozenset({"USD", "EUR", "GBP", "JPY", "CAD", "AUD", "VND", "SGD", "CHF"})

# Amount body: thousands-grouped or plain integer part, EXACTLY two decimals.
_AMOUNT_BODY = r"(?:\d{1,3}(?:,\d{3})+|\d{1,7})\.\d{2}"
_AMOUNT_RE = re.compile(
    rf"^\s*(?P<pre>[$€£¥]|[A-Z]{{3}})?\s?(?P<num>{_AMOUNT_BODY})\s?(?P<post>[A-Z]{{3}})?\s*$"
)

_TEXT_PATTERNS: Mapping[str, re.Pattern[str]] = {
    "amount": re.compile(
        rf"(?im)^\s*(?:order\s+)?total(?:\s+(?:charged|paid))?\s*:\s*(?P<v>(?:[$€£¥]|[A-Z]{{3}})?\s?{_AMOUNT_BODY}(?:\s?[A-Z]{{3}})?)\s*$"
    ),
    "merchant": re.compile(r"(?im)^\s*(?:merchant|seller|billed\s+by)\s*:\s*(?P<v>[^\n]{1,128}?)\s*$"),
    "date": re.compile(r"(?im)^\s*(?:date|charged\s+on|order\s+date)\s*:\s*(?P<v>[^\n]{6,40}?)\s*$"),
    "order_id": re.compile(r"(?im)^\s*order\s*(?:id|#|number)?\s*:?\s*#?(?P<v>[A-Za-z0-9][A-Za-z0-9\-]{2,63})\s*$"),
}

_DOM_FIELD_ALIASES = {
    "amount": "amount",
    "total": "amount",
    "price": "amount",
    "currency": "currency",
    "pricecurrency": "currency",
    "merchant": "merchant",
    "seller": "merchant",
    "date": "date",
    "orderdate": "date",
    "order_id": "order_id",
    "ordernumber": "order_id",
}

_DATE_FORMATS = ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y", "%Y-%m-%d")


class ParseError(ValueError):
    """Receipt could not be extracted deterministically."""

    def __init__(self, reason: str, *, fingerprint: str | None = None, markers: tuple[str, ...] = ()) -> None:
        super().__init__(reason)
        self.reason = reason
        self.fingerprint = fingerprint
        self.markers = markers


# ---------------------------------------------------------------------------
# Field parsing
# ---------------------------------------------------------------------------


def parse_amount(text: str, *, default_currency: str | None = None) -> tuple[Decimal, str]:
    """Parse ``"$1,234.56"`` / ``"EUR 12.00"`` / ``"12.00 GBP"`` strictly.

    Rejects floats-as-text like ``"1e3"``, ``"NaN"``, negatives, missing or
    extra decimals (``"12"``, ``"12.999"``), malformed grouping
    (``"1,23.45"``), zero, and anything above :data:`MAX_SANE_AMOUNT`.
    """
    if not isinstance(text, str):
        raise ParseError(f"amount must be text, got {type(text).__name__}")
    match = _AMOUNT_RE.match(text)
    if not match:
        raise ParseError(f"malformed amount {text!r}")
    pre, num, post = match.group("pre"), match.group("num"), match.group("post")
    if pre and post:
        raise ParseError(f"amount {text!r} has two currency markers")
    marker = pre or post
    if marker in _SYMBOL_CURRENCY:
        currency = _SYMBOL_CURRENCY[marker]
    elif marker:
        if marker not in _KNOWN_CODES:
            raise ParseError(f"unknown currency code {marker!r}")
        currency = marker
    elif default_currency:
        currency = default_currency
    else:
        raise ParseError(f"amount {text!r} has no currency")
    try:
        value = Decimal(num.replace(",", ""))
    except InvalidOperation as exc:  # pragma: no cover - regex already guarantees digits
        raise ParseError(f"malformed amount {text!r}") from exc
    if value <= 0:
        raise ParseError("amount must be positive")
    if value > MAX_SANE_AMOUNT:
        raise ParseError(f"amount {value} exceeds sanity cap {MAX_SANE_AMOUNT}")
    return value, currency


def _parse_timestamp(text: str) -> datetime:
    raw = text.strip()
    try:
        ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return ts if ts.tzinfo else ts.replace(tzinfo=UTC)
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    raise ParseError(f"unrecognised date {raw!r}")


def _sha256(data: str | bytes) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def _event_id(prefix: str, *parts: str) -> str:
    return f"{prefix}_{_sha256('|'.join(parts))[:24]}"


# ---------------------------------------------------------------------------
# HTML scanning
# ---------------------------------------------------------------------------


class _ReceiptHTML(HTMLParser):
    _SKIP = frozenset({"script", "style", "head", "template", "noscript"})
    _VOID = frozenset({"br", "hr", "img", "input", "meta", "link", "wbr", "source", "col", "area", "base"})
    _BLOCK = frozenset({"p", "div", "tr", "li", "br", "h1", "h2", "h3", "h4", "table", "section", "td", "th"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.fields: dict[str, list[str]] = {}
        self.text_parts: list[str] = []
        self.skeleton: list[str] = []
        self._stack: list[tuple[str, str | None, list[str]]] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        marker_raw = a.get("data-field") or a.get("itemprop") or ""
        marker = _DOM_FIELD_ALIASES.get(marker_raw.strip().lower())
        self.skeleton.append(
            f"<{tag} " + " ".join(f"{k}={a[k]}" for k in sorted(a) if k in ("data-field", "itemprop", "class", "id"))
        )
        if tag in self._SKIP:
            self._skip_depth += 1
        if tag in self._BLOCK:
            self.text_parts.append("\n")
        if marker and "content" in a:
            self.fields.setdefault(marker, []).append(a["content"])
            marker = None
        if tag in self._VOID:
            return
        self._stack.append((tag, marker, []))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in self._VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        self.skeleton.append(f"</{tag}")
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        if tag in self._BLOCK:
            self.text_parts.append("\n")
        # Pop to the matching open tag (tolerates sloppy email HTML).
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                for _, marker, buf in reversed(self._stack[i:]):
                    if marker:
                        self.fields.setdefault(marker, []).append(" ".join("".join(buf).split()))
                del self._stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        self.text_parts.append(data)
        for _, marker, buf in self._stack:
            if marker:
                buf.append(data)

    @property
    def text(self) -> str:
        lines = (" ".join(line.split()) for line in "".join(self.text_parts).splitlines())
        return "\n".join(line for line in lines if line)

    @property
    def fingerprint(self) -> str:
        return _sha256("\n".join(self.skeleton))[:16]


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


class ReceiptParser:
    """Deterministic email-receipt extractor producing validated TransactionEvents."""

    def scan(self, html: str) -> _ReceiptHTML:
        doc = _ReceiptHTML()
        doc.feed(html)
        doc.close()
        return doc

    def _resolve(self, name: str, doc: _ReceiptHTML) -> str | None:
        dom = {v for v in doc.fields.get(name, []) if v}
        if len(dom) > 1:
            raise ParseError(f"ambiguous {name}: {len(dom)} distinct DOM values")
        text_hits = {m.group("v").strip() for m in _TEXT_PATTERNS[name].finditer(doc.text)} if name in _TEXT_PATTERNS else set()
        if len(text_hits) > 1:
            raise ParseError(f"ambiguous {name}: {len(text_hits)} distinct text values")
        dom_v = next(iter(dom), None)
        text_v = next(iter(text_hits), None)
        if dom_v and text_v and name != "amount" and dom_v != text_v:
            raise ParseError(f"{name} sources disagree")
        return dom_v or text_v

    def parse_email_receipt(self, html: str, *, merchant_hint: str | None = None) -> TransactionEvent:
        if not isinstance(html, str) or not html.strip():
            raise ParseError("empty receipt")
        doc = self.scan(html)
        markers = tuple(sorted(doc.fields))
        try:
            return self._build(doc, html, merchant_hint)
        except ParseError as exc:
            exc.fingerprint, exc.markers = doc.fingerprint, markers
            raise
        except ValidationError as exc:
            raise ParseError(
                f"schema validation failed: {exc.error_count()} error(s)", fingerprint=doc.fingerprint, markers=markers
            ) from exc

    def _build(self, doc: _ReceiptHTML, html: str, merchant_hint: str | None) -> TransactionEvent:
        currency_field = self._resolve("currency", doc)
        if currency_field and currency_field.upper() not in _KNOWN_CODES:
            raise ParseError(f"unknown currency {currency_field!r}")
        default_ccy = currency_field.upper() if currency_field else None

        dom_amounts = {v for v in doc.fields.get("amount", []) if v}
        if len(dom_amounts) > 1:
            raise ParseError("ambiguous amount: multiple DOM totals")
        text_amounts = {m.group("v").strip() for m in _TEXT_PATTERNS["amount"].finditer(doc.text)}
        if len(text_amounts) > 1:
            raise ParseError("ambiguous amount: multiple text totals")
        parsed = [parse_amount(v, default_currency=default_ccy) for v in (*dom_amounts, *text_amounts)]
        if not parsed:
            raise ParseError("no total amount found")
        if len({p for p in parsed}) > 1:
            raise ParseError("amount sources disagree")
        amount, currency = parsed[0]
        if default_ccy and currency != default_ccy:
            raise ParseError("currency sources disagree")

        merchant = self._resolve("merchant", doc) or (merchant_hint.strip() if merchant_hint else None)
        if not merchant:
            raise ParseError("no merchant found")
        date_text = self._resolve("date", doc)
        if not date_text:
            raise ParseError("no charge date found")
        timestamp = _parse_timestamp(date_text)
        order_id = self._resolve("order_id", doc) or ""
        raw_hash = _sha256(html)

        return TransactionEvent(
            id=_event_id("rcpt", merchant.lower(), order_id or raw_hash, str(amount), timestamp.isoformat()),
            merchant=merchant,
            amount=amount,
            currency=currency,
            timestamp=timestamp,
            source="email_receipt",
            raw_payload_hash=raw_hash,
        )

    def validate_candidate(self, candidate: Mapping[str, Any], html: str) -> TransactionEvent:
        """Accept fields proposed by a non-deterministic extractor (e.g. an LLM) only if grounded.

        Every proposed string must occur verbatim in the receipt's visible
        text, and the amount must pass :func:`parse_amount`. An amount that is
        well-formed but absent from the receipt is a hallucination and rejected.
        """
        doc = self.scan(html)
        text = doc.text
        for key in ("merchant", "amount", "date"):
            value = candidate.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ParseError(f"candidate {key} missing or not a string")
            if value.strip() not in text:
                raise ParseError(f"candidate {key} {value!r} is not present in the receipt (hallucinated)")
        amount, currency = parse_amount(candidate["amount"], default_currency=candidate.get("currency"))
        timestamp = _parse_timestamp(candidate["date"])
        raw_hash = _sha256(html)
        merchant = candidate["merchant"].strip()
        try:
            return TransactionEvent(
                id=_event_id("rcpt", merchant.lower(), raw_hash, str(amount), timestamp.isoformat()),
                merchant=merchant,
                amount=amount,
                currency=currency,
                timestamp=timestamp,
                source="email_receipt",
                raw_payload_hash=raw_hash,
            )
        except ValidationError as exc:
            raise ParseError(f"schema validation failed: {exc.error_count()} error(s)") from exc


def parse_bank_webhook(payload: Mapping[str, Any]) -> TransactionEvent:
    """Validate a bank webhook body. ``amount`` must be a string, never a JSON number."""
    if not isinstance(payload, Mapping):
        raise ParseError("webhook payload must be an object")
    amount_raw = payload.get("amount")
    if not isinstance(amount_raw, str):
        raise ParseError("webhook amount must be a decimal string (JSON numbers lose precision)")
    currency = payload.get("currency")
    if not isinstance(currency, str):
        raise ParseError("webhook currency missing")
    amount, ccy = parse_amount(amount_raw, default_currency=currency.upper())
    if ccy != currency.upper():
        raise ParseError("webhook currency disagrees with amount marker")
    ts_raw = payload.get("timestamp")
    if not isinstance(ts_raw, str):
        raise ParseError("webhook timestamp missing")
    try:
        raw_hash = _sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")))
        return TransactionEvent(
            id=str(payload.get("id", "")),
            merchant=str(payload.get("merchant", "")).strip(),
            amount=amount,
            currency=ccy,
            timestamp=_parse_timestamp(ts_raw),
            source="bank_webhook",
            raw_payload_hash=raw_hash,
        )
    except (ValidationError, TypeError) as exc:
        raise ParseError(f"webhook failed schema validation: {exc}") from exc


# ---------------------------------------------------------------------------
# Append-only ledger
# ---------------------------------------------------------------------------


class LedgerIntegrityError(RuntimeError):
    """The ledger's hash chain is broken, or a write tried to rewrite history."""


@dataclass(frozen=True, slots=True)
class LedgerRecord:
    seq: int
    event: TransactionEvent
    prev_hash: str
    record_hash: str


_GENESIS = "0" * 64


def _record_hash(seq: int, event: TransactionEvent, prev_hash: str) -> str:
    return _sha256(f"{seq}|{prev_hash}|{event.model_dump_json()}")


class AppendOnlyLedger:
    """Hash-chained, append-only transaction history.

    There is deliberately no update, delete or truncate API. Re-appending an
    identical event is an idempotent no-op; appending a *different* event
    under an existing id raises :class:`LedgerIntegrityError`. With ``path``
    set, records are written as JSON lines in append mode and fsync'd, and the
    chain is re-verified on load.
    """

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self._records: list[LedgerRecord] = []
        self._by_id: dict[str, LedgerRecord] = {}
        self._lock = threading.Lock()
        self._path = Path(path) if path else None
        if self._path and self._path.exists():
            self._load()

    def _load(self) -> None:
        assert self._path is not None
        with self._path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                row = json.loads(line)
                event = TransactionEvent.model_validate_json(json.dumps(row["event"]), strict=False)
                rec = LedgerRecord(row["seq"], event, row["prev_hash"], row["record_hash"])
                self._records.append(rec)
                self._by_id[event.id] = rec
        self.verify()

    @property
    def records(self) -> tuple[LedgerRecord, ...]:
        return tuple(self._records)

    def __len__(self) -> int:
        return len(self._records)

    def append(self, event: TransactionEvent) -> LedgerRecord:
        if not isinstance(event, TransactionEvent):
            raise TypeError("only validated TransactionEvent instances can be appended")
        with self._lock:
            existing = self._by_id.get(event.id)
            if existing is not None:
                if existing.event == event:
                    return existing
                raise LedgerIntegrityError(f"event {event.id} already recorded with different content; history is immutable")
            seq = len(self._records)
            prev = self._records[-1].record_hash if self._records else _GENESIS
            rec = LedgerRecord(seq, event, prev, _record_hash(seq, event, prev))
            if self._path:
                line = json.dumps(
                    {"seq": seq, "event": json.loads(event.model_dump_json()), "prev_hash": prev, "record_hash": rec.record_hash},
                    sort_keys=True,
                )
                with self._path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            self._records.append(rec)
            self._by_id[event.id] = rec
            return rec

    def verify(self) -> None:
        prev = _GENESIS
        for i, rec in enumerate(self._records):
            if rec.seq != i or rec.prev_hash != prev or rec.record_hash != _record_hash(i, rec.event, prev):
                raise LedgerIntegrityError(f"ledger chain broken at seq {i}")
            prev = rec.record_hash


# ---------------------------------------------------------------------------
# Ingestion with drift hook
# ---------------------------------------------------------------------------


class DriftDispatcher(Protocol):
    def dispatch_parser_drift(self, merchant: str, drift_report: Mapping[str, Any]) -> DevinSessionTask: ...


class ReceiptIngestor:
    """Parse -> append to ledger; on failure, report structural drift to the bridge.

    A failed receipt is quarantined by hash only (its content is not kept
    here) and never reaches the ledger. Each (merchant, markup fingerprint)
    pair triggers at most one heal task.
    """

    def __init__(
        self,
        parser: ReceiptParser,
        ledger: AppendOnlyLedger,
        drift_dispatcher: DriftDispatcher | None = None,
    ) -> None:
        self._parser = parser
        self._ledger = ledger
        self._drift = drift_dispatcher
        self._reported: set[tuple[str, str]] = set()
        self.quarantine: list[dict[str, Any]] = []

    def ingest_email(self, html: str, *, merchant_hint: str) -> TransactionEvent | None:
        try:
            event = self._parser.parse_email_receipt(html, merchant_hint=merchant_hint)
        except ParseError as exc:
            self._on_drift(merchant_hint, html, exc)
            return None
        self._ledger.append(event)
        return event

    def _on_drift(self, merchant: str, html: str, exc: ParseError) -> None:
        fingerprint = exc.fingerprint or "unknown"
        report = {
            "reason": exc.reason,
            "markup_fingerprint": fingerprint,
            "field_markers_found": list(exc.markers),
            "raw_payload_hash": _sha256(html) if isinstance(html, str) else None,
        }
        self.quarantine.append({"merchant": merchant, **report})
        key = (merchant.strip().lower(), fingerprint)
        if self._drift is None or key in self._reported:
            return
        self._reported.add(key)
        try:
            self._drift.dispatch_parser_drift(merchant, report)
        except Exception:  # the ledger stays correct either way; surface in logs
            log.exception("parser drift dispatch failed for %s", merchant)
