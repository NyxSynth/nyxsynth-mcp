"""Rail-agnostic crash-safe AI agent SpendGuard (Zero External Dependencies).

Enforces hard per-call caps, cumulative or rolling-window budgets, target allowlists,
SQLite WAL fail-closed reservation locks, 3-state reconciliation, and an instant
append-only kill switch across ANY payment rail today (USD, EUR, USDC, API credits,
Stripe, OpenAI/Anthropic, x402) with a 1-line switch to native NYX settlement.

All monetary amounts use exact 9-decimal integer nanounits (1 unit = 1,000,000,000
nanounits) so sub-cent LLM token calls (e.g. $0.00025) and 9-decimal nNYX never
accumulate IEEE-754 floating-point drift.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple, Union

NANOUNITS_PER_UNIT: int = 1_000_000_000
MAX_INT64: int = (1 << 63) - 1

SUPPORTED_RAILS = frozenset({"usd", "eur", "usdc", "credits", "stripe", "x402", "nyx"})


class SpendGuardError(ValueError):
    """Structured error raised when a spend cap, allowlist, lock, or kill switch blocks a call."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "spend_guard_blocked",
        retryable: bool = False,
        rail: str = "usd",
        currency: str = "USD",
        remaining_nanounits: Optional[int] = None,
        reset_at: Optional[int] = None,
        retry_after_seconds: Optional[int] = None,
        idempotency_key: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.retryable = bool(retryable)
        self.rail = rail
        self.currency = currency
        self.remaining_nanounits = remaining_nanounits
        self.reset_at = reset_at
        self.retry_after_seconds = retry_after_seconds
        self.idempotency_key = idempotency_key

    def to_dict(self) -> Dict[str, Any]:
        return {
            "error": str(self),
            "error_code": self.error_code,
            "retryable": self.retryable,
            "rail": self.rail,
            "currency": self.currency,
            "remaining_nanounits": self.remaining_nanounits,
            "remaining": (
                format_nanounits(self.remaining_nanounits)
                if self.remaining_nanounits is not None
                else None
            ),
            "reset_at": self.reset_at,
            "retry_after_seconds": self.retry_after_seconds,
            "idempotency_key": self.idempotency_key,
        }


class NeverDispatchedError(RuntimeError):
    """Wrap or raise when a call failed strictly BEFORE reaching the external paid rail.

    Only errors marked NeverDispatchedError auto-release a pending reservation.
    All other exceptions (timeouts, socket resets, 502/504, process crashes) fail
    closed so retry loops cannot double-spend an uncertain upstream charge.
    """


def parse_amount_to_nanounits(amount: Union[str, int, Decimal]) -> int:
    """Convert a decimal string, int, or Decimal to exact integer nanounits (1e-9).

    Rejects binary floats to prevent silent precision drift across billing boundaries.
    """
    if isinstance(amount, bool):
        raise SpendGuardError("Amount must not be boolean", error_code="invalid_amount")
    if isinstance(amount, float):
        raise SpendGuardError(
            "Pass amount as str, int, or Decimal (not binary float) for exact accounting",
            error_code="invalid_amount",
        )
    try:
        dec = amount if isinstance(amount, Decimal) else Decimal(str(amount).strip())
    except (InvalidOperation, ValueError) as exc:
        raise SpendGuardError(f"Invalid decimal amount: {amount!r}", error_code="invalid_amount") from exc
    if not dec.is_finite():
        raise SpendGuardError("Amount must be finite", error_code="invalid_amount")
    scaled = dec * Decimal(NANOUNITS_PER_UNIT)
    if scaled != scaled.to_integral_value():
        raise SpendGuardError(
            f"Amount {amount!r} exceeds 9 decimal places of precision",
            error_code="invalid_amount",
        )
    val = int(scaled)
    if val < 0 or val > MAX_INT64:
        raise SpendGuardError(
            f"Amount {amount!r} out of signed int64 bounds",
            error_code="invalid_amount",
        )
    return val


def format_nanounits(nanounits: int) -> str:
    """Format exact integer nanounits to a normalized decimal string."""
    neg = nanounits < 0
    mag = abs(int(nanounits))
    whole, frac = divmod(mag, NANOUNITS_PER_UNIT)
    if frac == 0:
        out = f"{whole}.00"
    else:
        frac_str = f"{frac:09d}".rstrip("0")
        if len(frac_str) == 1:
            frac_str += "0"
        out = f"{whole}.{frac_str}"
    return f"-{out}" if neg else out


def _guard_locked(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return fn(self, *args, **kwargs)

    return wrapped


@dataclass
class GuardReservation:
    """Persistent fail-closed budget reservation for a single external tool or API spend."""

    idempotency_key: str
    target: str
    resource: str
    rail: str
    currency: str
    reserved_nanounits: int
    settled_nanounits: Optional[int]
    status: str  # "pending" | "confirmed" | "released"
    created_at: int
    updated_at: int
    retry_count: int = 0
    resolver_endpoint: Optional[str] = None
    external_ref: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "idempotency_key": self.idempotency_key,
            "target": self.target,
            "resource": self.resource,
            "rail": self.rail,
            "currency": self.currency,
            "reserved_nanounits": self.reserved_nanounits,
            "reserved": format_nanounits(self.reserved_nanounits),
            "settled_nanounits": self.settled_nanounits,
            "settled": (
                format_nanounits(self.settled_nanounits)
                if self.settled_nanounits is not None
                else None
            ),
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "retry_count": self.retry_count,
            "resolver_endpoint": self.resolver_endpoint,
            "external_ref": self.external_ref,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class GuardKillSwitchEvent:
    """Immutable decision-time snapshot captured at time T when the kill switch trips.

    Never mutated after creation. Later resolution of open reservations is recorded
    as append-only GuardKillSwitchReconciliation rows pointing to parent_event_id.
    """

    event_id: str
    timestamp: int
    reason: str
    triggered_by: str
    rail: str
    currency: str
    already_revoked: bool
    spent_nanounits: int
    remaining_nanounits: int
    pending_idempotency_keys: Tuple[str, ...]
    pending_amount_nanounits: int
    confirmed_count: int
    recent_targets: Tuple[str, ...]
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "timestamp": self.timestamp,
            "reason": self.reason,
            "triggered_by": self.triggered_by,
            "rail": self.rail,
            "currency": self.currency,
            "already_revoked": self.already_revoked,
            "spent_nanounits": self.spent_nanounits,
            "spent": format_nanounits(self.spent_nanounits),
            "remaining_nanounits": self.remaining_nanounits,
            "remaining": format_nanounits(self.remaining_nanounits),
            "pending_idempotency_keys": list(self.pending_idempotency_keys),
            "pending_attempts_count": len(self.pending_idempotency_keys),
            "pending_amount_nanounits": self.pending_amount_nanounits,
            "pending_amount": format_nanounits(self.pending_amount_nanounits),
            "confirmed_count": self.confirmed_count,
            "recent_targets": list(self.recent_targets),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class GuardKillSwitchReconciliation:
    """Append-only terminal reconciliation row linked to an earlier kill-switch snapshot."""

    reconciliation_id: str
    parent_event_id: str
    idempotency_key: str
    resolved_at: int
    outcome: str  # "settled" | "proven_not_settled"
    settled_nanounits: int
    external_ref: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "reconciliation_id": self.reconciliation_id,
            "parent_event_id": self.parent_event_id,
            "idempotency_key": self.idempotency_key,
            "resolved_at": self.resolved_at,
            "outcome": self.outcome,
            "settled_nanounits": self.settled_nanounits,
            "settled": format_nanounits(self.settled_nanounits),
            "external_ref": self.external_ref,
        }


class SpendGuard:
    """Rail-agnostic drop-in spend guard with SQLite WAL locks and instant kill switch.

    Protects real USD, EUR, USDC, Stripe, OpenAI/Anthropic, or x402 API calls today
    and switches cleanly to native NYX settlement via ``switch_rail("nyx", "NYX")``.
    """

    def __init__(
        self,
        *,
        max_total: Union[str, int, Decimal],
        max_per_call: Union[str, int, Decimal],
        rail: str = "usd",
        currency: Optional[str] = None,
        allowlist: Iterable[str] = (),
        window_seconds: Optional[int] = None,
        guard_id: Optional[str] = None,
        state_path: Optional[Union[str, Path]] = None,
        ephemeral_ok: bool = False,
        now: Optional[int] = None,
    ) -> None:
        norm_rail = str(rail).strip().lower()
        if not norm_rail:
            raise SpendGuardError("rail must not be empty", error_code="invalid_config")
        self.rail = norm_rail
        self.currency = (
            str(currency).strip().upper()
            if currency is not None and str(currency).strip()
            else norm_rail.upper()
        )
        self.max_total_nanounits = parse_amount_to_nanounits(max_total)
        self.max_per_call_nanounits = parse_amount_to_nanounits(max_per_call)
        if self.max_total_nanounits <= 0 or self.max_per_call_nanounits <= 0:
            raise SpendGuardError(
                "max_total and max_per_call must be positive",
                error_code="invalid_config",
                rail=self.rail,
                currency=self.currency,
            )
        if self.max_per_call_nanounits > self.max_total_nanounits:
            raise SpendGuardError(
                "max_per_call cannot exceed max_total",
                error_code="invalid_config",
                rail=self.rail,
                currency=self.currency,
            )
        win = int(window_seconds) if window_seconds is not None else None
        if win is not None and win <= 0:
            raise SpendGuardError("window_seconds must be positive", error_code="invalid_config")

        self.guard_id = guard_id or f"nyxguard_{secrets.token_hex(8)}"
        self.allowlist: Set[str] = {str(x).strip().lower() for x in allowlist if str(x).strip()}
        self.window_seconds: Optional[int] = win
        self.window_started_at: int = int(time.time()) if now is None else int(now)
        self.spent_nanounits: int = 0
        self.revoked: bool = False
        self.reservations: Dict[str, GuardReservation] = {}
        self.kill_switch_events: List[GuardKillSwitchEvent] = []
        self.kill_switch_reconciliations: List[GuardKillSwitchReconciliation] = []
        self._lock = threading.RLock()
        self._state_path: Optional[str] = str(state_path) if state_path is not None else None
        self._conn: Optional[sqlite3.Connection] = None

        if self._state_path is not None:
            self._init_db()
        elif not ephemeral_ok:
            warnings.warn(
                "SpendGuard running in memory-only mode (state_path=None): pending reservations, "
                "cumulative spend, and kill-switch lockouts will NOT survive process restarts. "
                "Pass state_path='spend_guard.db' for SQLite WAL durability or ephemeral_ok=True.",
                RuntimeWarning,
                stacklevel=2,
            )

    def _init_db(self) -> None:
        assert self._state_path is not None
        conn = sqlite3.connect(
            self._state_path, isolation_level=None, timeout=10.0, check_same_thread=False
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS guard_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                guard_id TEXT NOT NULL,
                rail TEXT NOT NULL,
                currency TEXT NOT NULL,
                max_total_nanounits INTEGER NOT NULL,
                max_per_call_nanounits INTEGER NOT NULL,
                allowlist_json TEXT NOT NULL,
                window_seconds INTEGER,
                window_started_at INTEGER NOT NULL,
                spent_nanounits INTEGER NOT NULL,
                revoked INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS guard_reservations (
                idempotency_key TEXT PRIMARY KEY,
                target TEXT NOT NULL,
                resource TEXT NOT NULL,
                rail TEXT NOT NULL,
                currency TEXT NOT NULL,
                reserved_nanounits INTEGER NOT NULL,
                settled_nanounits INTEGER,
                status TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                retry_count INTEGER NOT NULL,
                resolver_endpoint TEXT,
                external_ref TEXT,
                metadata_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS guard_kill_switch_events (
                event_id TEXT PRIMARY KEY,
                timestamp INTEGER NOT NULL,
                payload_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS guard_kill_switch_reconciliations (
                reconciliation_id TEXT PRIMARY KEY,
                parent_event_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                resolved_at INTEGER NOT NULL,
                outcome TEXT NOT NULL,
                settled_nanounits INTEGER NOT NULL,
                external_ref TEXT
            );
            """
        )
        self._conn = conn
        row = conn.execute(
            "SELECT guard_id, rail, currency, max_total_nanounits, max_per_call_nanounits, "
            "allowlist_json, window_seconds, window_started_at, spent_nanounits, revoked "
            "FROM guard_meta WHERE id = 1"
        ).fetchone()
        if row is None:
            self._save_meta()
        else:
            self.guard_id = str(row[0])
            self.rail = str(row[1])
            self.currency = str(row[2])
            self.max_total_nanounits = int(row[3])
            self.max_per_call_nanounits = int(row[4])
            self.allowlist = set(json.loads(row[5]) or ())
            self.window_seconds = int(row[6]) if row[6] is not None else None
            self.window_started_at = int(row[7])
            self.spent_nanounits = int(row[8])
            self.revoked = bool(row[9])

            for r in conn.execute(
                "SELECT idempotency_key, target, resource, rail, currency, reserved_nanounits, "
                "settled_nanounits, status, created_at, updated_at, retry_count, resolver_endpoint, "
                "external_ref, metadata_json FROM guard_reservations"
            ).fetchall():
                res = GuardReservation(
                    idempotency_key=r[0],
                    target=r[1],
                    resource=r[2],
                    rail=r[3],
                    currency=r[4],
                    reserved_nanounits=int(r[5]),
                    settled_nanounits=int(r[6]) if r[6] is not None else None,
                    status=r[7],
                    created_at=int(r[8]),
                    updated_at=int(r[9]),
                    retry_count=int(r[10]),
                    resolver_endpoint=r[11],
                    external_ref=r[12],
                    metadata=dict(json.loads(r[13]) or {}),
                )
                self.reservations[res.idempotency_key] = res

            for er in conn.execute(
                "SELECT payload_json FROM guard_kill_switch_events ORDER BY timestamp ASC"
            ).fetchall():
                ed = json.loads(er[0])
                self.kill_switch_events.append(
                    GuardKillSwitchEvent(
                        event_id=ed["event_id"],
                        timestamp=int(ed["timestamp"]),
                        reason=ed["reason"],
                        triggered_by=ed["triggered_by"],
                        rail=ed["rail"],
                        currency=ed["currency"],
                        already_revoked=bool(ed.get("already_revoked", False)),
                        spent_nanounits=int(ed["spent_nanounits"]),
                        remaining_nanounits=int(ed["remaining_nanounits"]),
                        pending_idempotency_keys=tuple(ed.get("pending_idempotency_keys") or ()),
                        pending_amount_nanounits=int(ed["pending_amount_nanounits"]),
                        confirmed_count=int(ed["confirmed_count"]),
                        recent_targets=tuple(ed.get("recent_targets") or ()),
                        metadata=dict(ed.get("metadata") or {}),
                    )
                )

            for rec in conn.execute(
                "SELECT reconciliation_id, parent_event_id, idempotency_key, resolved_at, "
                "outcome, settled_nanounits, external_ref FROM guard_kill_switch_reconciliations "
                "ORDER BY resolved_at ASC"
            ).fetchall():
                self.kill_switch_reconciliations.append(
                    GuardKillSwitchReconciliation(
                        reconciliation_id=rec[0],
                        parent_event_id=rec[1],
                        idempotency_key=rec[2],
                        resolved_at=int(rec[3]),
                        outcome=rec[4],
                        settled_nanounits=int(rec[5]),
                        external_ref=rec[6],
                    )
                )

    @contextlib.contextmanager
    def _tx_immediate(self) -> Iterator[sqlite3.Connection]:
        assert self._conn is not None
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def _upsert_meta_in_tx(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO guard_meta "
            "(id, guard_id, rail, currency, max_total_nanounits, max_per_call_nanounits, "
            "allowlist_json, window_seconds, window_started_at, spent_nanounits, revoked) "
            "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.guard_id,
                self.rail,
                self.currency,
                self.max_total_nanounits,
                self.max_per_call_nanounits,
                json.dumps(sorted(self.allowlist)),
                self.window_seconds,
                self.window_started_at,
                self.spent_nanounits,
                1 if self.revoked else 0,
            ),
        )

    def _save_meta(self) -> None:
        if self._conn is None:
            return
        with self._tx_immediate() as conn:
            self._upsert_meta_in_tx(conn)

    def _save_reservation_and_meta(
        self,
        res: GuardReservation,
        reconciliation_row: Optional[GuardKillSwitchReconciliation] = None,
    ) -> None:
        if self._conn is None:
            return
        with self._tx_immediate() as conn:
            self._upsert_meta_in_tx(conn)
            conn.execute(
                "INSERT OR REPLACE INTO guard_reservations "
                "(idempotency_key, target, resource, rail, currency, reserved_nanounits, "
                "settled_nanounits, status, created_at, updated_at, retry_count, "
                "resolver_endpoint, external_ref, metadata_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    res.idempotency_key,
                    res.target,
                    res.resource,
                    res.rail,
                    res.currency,
                    res.reserved_nanounits,
                    res.settled_nanounits,
                    res.status,
                    res.created_at,
                    res.updated_at,
                    res.retry_count,
                    res.resolver_endpoint,
                    res.external_ref,
                    json.dumps(res.metadata, sort_keys=True),
                ),
            )
            if reconciliation_row is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO guard_kill_switch_reconciliations "
                    "(reconciliation_id, parent_event_id, idempotency_key, resolved_at, "
                    "outcome, settled_nanounits, external_ref) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        reconciliation_row.reconciliation_id,
                        reconciliation_row.parent_event_id,
                        reconciliation_row.idempotency_key,
                        reconciliation_row.resolved_at,
                        reconciliation_row.outcome,
                        reconciliation_row.settled_nanounits,
                        reconciliation_row.external_ref,
                    ),
                )

    def _save_kill_switch_and_meta(self, event: GuardKillSwitchEvent) -> None:
        if self._conn is None:
            return
        with self._tx_immediate() as conn:
            self._upsert_meta_in_tx(conn)
            conn.execute(
                "INSERT OR REPLACE INTO guard_kill_switch_events (event_id, timestamp, payload_json) "
                "VALUES (?, ?, ?)",
                (event.event_id, event.timestamp, json.dumps(event.to_dict(), sort_keys=True)),
            )

    @_guard_locked
    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "SpendGuard":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    @property
    def remaining_nanounits(self) -> int:
        return max(0, self.max_total_nanounits - self.spent_nanounits)

    @property
    def reset_at(self) -> Optional[int]:
        if self.window_seconds is None:
            return None
        return self.window_started_at + self.window_seconds

    def _maybe_reset_window(self, ts: int) -> bool:
        if self.window_seconds is None:
            return False
        if ts >= self.window_started_at + self.window_seconds:
            # Keep pending unresolved reservations accounted for across window rollovers (fail-closed).
            pending_sum = sum(
                r.reserved_nanounits for r in self.reservations.values() if r.status == "pending"
            )
            elapsed = (ts - self.window_started_at) // self.window_seconds
            self.window_started_at += elapsed * self.window_seconds
            self.spent_nanounits = pending_sum
            return True
        return False

    @_guard_locked
    def switch_rail(self, rail: str, currency: Optional[str] = None) -> Dict[str, str]:
        """Switch settlement rail without changing caller code (e.g. 'usd' -> 'nyx')."""
        norm = str(rail).strip().lower()
        if not norm:
            raise SpendGuardError("rail must not be empty", error_code="invalid_config")
        self.rail = norm
        self.currency = (
            str(currency).strip().upper()
            if currency is not None and str(currency).strip()
            else norm.upper()
        )
        self._save_meta()
        return {"rail": self.rail, "currency": self.currency}

    @_guard_locked
    def status(self, *, now: Optional[int] = None) -> Dict[str, Any]:
        ts = int(time.time()) if now is None else int(now)
        if self._maybe_reset_window(ts):
            self._save_meta()
        pending = [r for r in self.reservations.values() if r.status == "pending"]
        rem = 0 if self.revoked else self.remaining_nanounits
        reset_at = self.reset_at
        retry_after = max(0, reset_at - ts) if (reset_at is not None and rem == 0 and not self.revoked) else None
        return {
            "guard_id": self.guard_id,
            "rail": self.rail,
            "currency": self.currency,
            "active": not self.revoked,
            "revoked": self.revoked,
            "max_total_nanounits": self.max_total_nanounits,
            "max_total": format_nanounits(self.max_total_nanounits),
            "max_per_call_nanounits": self.max_per_call_nanounits,
            "max_per_call": format_nanounits(self.max_per_call_nanounits),
            "spent_nanounits": self.spent_nanounits,
            "spent": format_nanounits(self.spent_nanounits),
            "remaining_nanounits": rem,
            "remaining": format_nanounits(rem),
            "allowlist": sorted(self.allowlist),
            "pending_count": len(pending),
            "pending_idempotency_keys": [r.idempotency_key for r in pending],
            "reset_at": reset_at,
            "retry_after_seconds": retry_after,
            "kill_switch_events_count": len(self.kill_switch_events),
            "kill_switch_reconciliations_count": len(self.kill_switch_reconciliations),
        }

    @_guard_locked
    def reserve(
        self,
        *,
        idempotency_key: str,
        target: str,
        amount: Union[str, int, Decimal],
        resource: str = "/",
        resolver_endpoint: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        now: Optional[int] = None,
    ) -> GuardReservation:
        """Atomically reserve spend headroom BEFORE executing a paid API or tool call."""
        ts = int(time.time()) if now is None else int(now)
        if self._maybe_reset_window(ts):
            self._save_meta()

        key = str(idempotency_key).strip()
        if not key:
            raise SpendGuardError(
                "idempotency_key is required",
                error_code="invalid_idempotency_key",
                rail=self.rail,
                currency=self.currency,
            )
        norm_target = str(target).strip().lower()
        if not norm_target:
            raise SpendGuardError(
                "target is required",
                error_code="invalid_target",
                rail=self.rail,
                currency=self.currency,
                idempotency_key=key,
            )

        amount_nano = parse_amount_to_nanounits(amount)
        if amount_nano <= 0:
            raise SpendGuardError(
                "amount must be positive",
                error_code="invalid_amount",
                rail=self.rail,
                currency=self.currency,
                idempotency_key=key,
            )

        prev = self.reservations.get(key)
        retry_count = 0
        if prev is not None:
            # Check completed first, then pending, so retries never bypass a settled receipt.
            if prev.status == "confirmed":
                raise SpendGuardError(
                    f"Spend already confirmed for idempotency_key={key!r}",
                    error_code="already_confirmed",
                    retryable=False,
                    rail=self.rail,
                    currency=self.currency,
                    remaining_nanounits=self.remaining_nanounits,
                    reset_at=self.reset_at,
                    idempotency_key=key,
                )
            if prev.status == "pending":
                raise SpendGuardError(
                    f"Ambiguous pending reservation for idempotency_key={key!r}; "
                    f"reconcile via guard.reconcile({key!r}, outcome=...) before retrying",
                    error_code="pending_reservation_ambiguous",
                    retryable=False,
                    rail=self.rail,
                    currency=self.currency,
                    remaining_nanounits=self.remaining_nanounits,
                    reset_at=self.reset_at,
                    idempotency_key=key,
                )
            retry_count = prev.retry_count + 1

        if self.revoked:
            raise SpendGuardError(
                "SpendGuard permanently revoked by kill switch",
                error_code="mandate_revoked",
                retryable=False,
                rail=self.rail,
                currency=self.currency,
                remaining_nanounits=0,
                reset_at=None,
                idempotency_key=key,
            )

        if self.allowlist and norm_target not in self.allowlist:
            raise SpendGuardError(
                f"Target {norm_target!r} is not in allowlist",
                error_code="target_not_allowlisted",
                retryable=False,
                rail=self.rail,
                currency=self.currency,
                remaining_nanounits=self.remaining_nanounits,
                reset_at=self.reset_at,
                idempotency_key=key,
            )

        if amount_nano > self.max_per_call_nanounits:
            raise SpendGuardError(
                f"Call amount {format_nanounits(amount_nano)} {self.currency} exceeds per-call cap "
                f"{format_nanounits(self.max_per_call_nanounits)} {self.currency}",
                error_code="per_call_cap_exceeded",
                retryable=False,
                rail=self.rail,
                currency=self.currency,
                remaining_nanounits=self.remaining_nanounits,
                reset_at=self.reset_at,
                idempotency_key=key,
            )

        if self.spent_nanounits + amount_nano > self.max_total_nanounits:
            reset_at = self.reset_at
            retry_after = max(1, reset_at - ts) if reset_at is not None else None
            raise SpendGuardError(
                f"Cumulative spend would exceed {format_nanounits(self.max_total_nanounits)} {self.currency} cap",
                error_code="budget_exhausted",
                retryable=reset_at is not None,
                rail=self.rail,
                currency=self.currency,
                remaining_nanounits=self.remaining_nanounits,
                reset_at=reset_at,
                retry_after_seconds=retry_after,
                idempotency_key=key,
            )

        self.spent_nanounits += amount_nano
        res = GuardReservation(
            idempotency_key=key,
            target=norm_target,
            resource=str(resource),
            rail=self.rail,
            currency=self.currency,
            reserved_nanounits=amount_nano,
            settled_nanounits=None,
            status="pending",
            created_at=ts,
            updated_at=ts,
            retry_count=retry_count,
            resolver_endpoint=(
                str(resolver_endpoint).strip()
                if resolver_endpoint is not None and str(resolver_endpoint).strip()
                else None
            ),
            metadata=dict(metadata) if metadata else {},
        )
        self.reservations[key] = res
        self._save_reservation_and_meta(res)
        return res

    def _find_open_kill_switch_parent(self, idempotency_key: str) -> Optional[str]:
        for ev in reversed(self.kill_switch_events):
            if idempotency_key in ev.pending_idempotency_keys:
                return ev.event_id
        return None

    @_guard_locked
    def confirm(
        self,
        idempotency_key: str,
        *,
        actual_amount: Optional[Union[str, int, Decimal]] = None,
        external_ref: Optional[str] = None,
        now: Optional[int] = None,
    ) -> GuardReservation:
        """Confirm a pending reservation after upstream execution completes.

        If ``actual_amount`` is provided and lower than the reserved estimate (e.g. actual
        LLM token spend), unused headroom is refunded accurately.
        """
        ts = int(time.time()) if now is None else int(now)
        key = str(idempotency_key).strip()
        res = self.reservations.get(key)
        if res is None:
            raise SpendGuardError(f"Unknown idempotency_key: {key!r}", error_code="unknown_reservation")
        if res.status == "released":
            raise SpendGuardError(
                f"Cannot confirm already released reservation: {key!r}",
                error_code="invalid_state_transition",
            )
        if res.status == "confirmed":
            return res

        settled_nano = (
            parse_amount_to_nanounits(actual_amount)
            if actual_amount is not None
            else res.reserved_nanounits
        )
        delta = settled_nano - res.reserved_nanounits
        if delta > 0:
            if self.spent_nanounits + delta > self.max_total_nanounits:
                # Record full actual spend (truthful accounting), even if upstream over-billed.
                self.spent_nanounits += delta
            else:
                self.spent_nanounits += delta
        elif delta < 0:
            self.spent_nanounits = max(0, self.spent_nanounits + delta)

        res.settled_nanounits = settled_nano
        res.status = "confirmed"
        res.updated_at = ts
        if external_ref is not None:
            res.external_ref = str(external_ref).strip() or None

        rec_row: Optional[GuardKillSwitchReconciliation] = None
        parent_id = self._find_open_kill_switch_parent(key)
        if parent_id is not None:
            rec_row = GuardKillSwitchReconciliation(
                reconciliation_id=secrets.token_hex(12),
                parent_event_id=parent_id,
                idempotency_key=key,
                resolved_at=ts,
                outcome="settled",
                settled_nanounits=settled_nano,
                external_ref=res.external_ref,
            )
            self.kill_switch_reconciliations.append(rec_row)

        self._save_reservation_and_meta(res, reconciliation_row=rec_row)
        return res

    @_guard_locked
    def release(
        self,
        idempotency_key: str,
        *,
        external_ref: Optional[str] = None,
        now: Optional[int] = None,
    ) -> GuardReservation:
        """Release a pending reservation ONLY after proving the upstream call did not settle."""
        ts = int(time.time()) if now is None else int(now)
        key = str(idempotency_key).strip()
        res = self.reservations.get(key)
        if res is None:
            raise SpendGuardError(f"Unknown idempotency_key: {key!r}", error_code="unknown_reservation")
        if res.status != "pending":
            raise SpendGuardError(
                f"Can only release pending reservation (status is {res.status!r})",
                error_code="invalid_state_transition",
            )
        res.status = "released"
        res.settled_nanounits = 0
        res.updated_at = ts
        if external_ref is not None:
            res.external_ref = str(external_ref).strip() or None
        self.spent_nanounits = max(0, self.spent_nanounits - res.reserved_nanounits)

        rec_row: Optional[GuardKillSwitchReconciliation] = None
        parent_id = self._find_open_kill_switch_parent(key)
        if parent_id is not None:
            rec_row = GuardKillSwitchReconciliation(
                reconciliation_id=secrets.token_hex(12),
                parent_event_id=parent_id,
                idempotency_key=key,
                resolved_at=ts,
                outcome="proven_not_settled",
                settled_nanounits=0,
                external_ref=res.external_ref,
            )
            self.kill_switch_reconciliations.append(rec_row)

        self._save_reservation_and_meta(res, reconciliation_row=rec_row)
        return res

    @_guard_locked
    def reconcile(
        self,
        idempotency_key: str,
        outcome: str,
        *,
        actual_amount: Optional[Union[str, int, Decimal]] = None,
        external_ref: Optional[str] = None,
        now: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Resolve an ambiguous pending reservation via explicit 3-state lookup."""
        key = str(idempotency_key).strip()
        res = self.reservations.get(key)
        if res is None:
            raise SpendGuardError(f"Unknown idempotency_key: {key!r}", error_code="unknown_reservation")
        norm = str(outcome).strip().lower()
        if norm == "settled":
            confirmed = self.confirm(key, actual_amount=actual_amount, external_ref=external_ref, now=now)
            return {
                "idempotency_key": key,
                "status": confirmed.status,
                "resolution": "settled",
                "action": "replay_stored_result",
                "settled": format_nanounits(confirmed.settled_nanounits or 0),
                "resolver_endpoint": confirmed.resolver_endpoint,
            }
        if norm == "proven_not_settled":
            released = self.release(key, external_ref=external_ref, now=now)
            return {
                "idempotency_key": key,
                "status": released.status,
                "resolution": "proven_not_settled",
                "action": "safe_to_retry",
                "settled": "0.00",
                "resolver_endpoint": released.resolver_endpoint,
            }
        if norm == "could_not_check":
            return {
                "idempotency_key": key,
                "status": res.status,
                "resolution": "unknown" if res.status == "pending" else res.status,
                "action": "stay_locked_unknown" if res.status == "pending" else "already_terminal",
                "resolver_endpoint": res.resolver_endpoint,
            }
        raise SpendGuardError(
            f"Unsupported reconciliation outcome {outcome!r}; expected 'settled', "
            f"'proven_not_settled', or 'could_not_check'",
            error_code="invalid_reconciliation_outcome",
        )

    @_guard_locked
    def kill_switch(
        self,
        *,
        reason: str = "manual_revoke",
        triggered_by: str = "operator",
        metadata: Optional[Dict[str, Any]] = None,
        now: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Permanently lock out all future spend and append an immutable decision-time snapshot."""
        ts = int(time.time()) if now is None else int(now)
        already = self.revoked
        pending = sorted(
            (r for r in self.reservations.values() if r.status == "pending"),
            key=lambda x: x.created_at,
        )
        confirmed = [r for r in self.reservations.values() if r.status == "confirmed"]
        recent_targets = tuple(
            dict.fromkeys(
                r.target
                for r in sorted(self.reservations.values(), key=lambda x: x.created_at, reverse=True)
            )
        )[:10]
        event = GuardKillSwitchEvent(
            event_id=secrets.token_hex(12),
            timestamp=ts,
            reason=str(reason).strip() or "manual_revoke",
            triggered_by=str(triggered_by).strip() or "operator",
            rail=self.rail,
            currency=self.currency,
            already_revoked=already,
            spent_nanounits=self.spent_nanounits,
            remaining_nanounits=self.remaining_nanounits,
            pending_idempotency_keys=tuple(r.idempotency_key for r in pending),
            pending_amount_nanounits=sum(r.reserved_nanounits for r in pending),
            confirmed_count=len(confirmed),
            recent_targets=recent_targets,
            metadata=dict(metadata) if metadata else {},
        )
        self.revoked = True
        self.kill_switch_events.append(event)
        self._save_kill_switch_and_meta(event)
        return event.to_dict()

    def execute(
        self,
        *,
        idempotency_key: str,
        target: str,
        amount: Union[str, int, Decimal],
        fn: Callable[[], Any],
        resource: str = "/",
        cost_extractor: Optional[Callable[[Any], Optional[Union[str, int, Decimal]]]] = None,
        ref_extractor: Optional[Callable[[Any], Optional[str]]] = None,
        resolver_endpoint: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Run any paid sync callable behind a fail-closed SQLite WAL reservation lock."""
        self.reserve(
            idempotency_key=idempotency_key,
            target=target,
            amount=amount,
            resource=resource,
            resolver_endpoint=resolver_endpoint,
            metadata=metadata,
        )
        try:
            result = fn()
        except NeverDispatchedError:
            self.release(idempotency_key)
            raise
        except Exception:
            # Fail closed: keep reservation locked in 'pending' until reconciled.
            raise
        actual = cost_extractor(result) if cost_extractor is not None else None
        ext_ref = ref_extractor(result) if ref_extractor is not None else None
        self.confirm(idempotency_key, actual_amount=actual, external_ref=ext_ref)
        return result

    async def execute_async(
        self,
        *,
        idempotency_key: str,
        target: str,
        amount: Union[str, int, Decimal],
        fn: Callable[[], Awaitable[Any]],
        resource: str = "/",
        cost_extractor: Optional[Callable[[Any], Optional[Union[str, int, Decimal]]]] = None,
        ref_extractor: Optional[Callable[[Any], Optional[str]]] = None,
        resolver_endpoint: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Run any paid async callable behind a fail-closed SQLite WAL reservation lock."""
        self.reserve(
            idempotency_key=idempotency_key,
            target=target,
            amount=amount,
            resource=resource,
            resolver_endpoint=resolver_endpoint,
            metadata=metadata,
        )
        try:
            result = await fn()
        except NeverDispatchedError:
            self.release(idempotency_key)
            raise
        except Exception:
            raise
        actual = cost_extractor(result) if cost_extractor is not None else None
        ext_ref = ref_extractor(result) if ref_extractor is not None else None
        self.confirm(idempotency_key, actual_amount=actual, external_ref=ext_ref)
        return result

    def guarded_http_request(
        self,
        url: str,
        *,
        amount: Union[str, int, Decimal],
        idempotency_key: Optional[str] = None,
        method: str = "POST",
        headers: Optional[Dict[str, str]] = None,
        body: Optional[bytes] = None,
        timeout: float = 15.0,
        http_sender: Optional[Callable[[str, str, Dict[str, str], Optional[bytes], float], Tuple[int, Dict[str, str], bytes]]] = None,
    ) -> Tuple[int, Dict[str, str], bytes]:
        """1-line drop-in HTTP spend guard for OpenAI, Anthropic, Stripe, USDC/x402, or NYX APIs.

        Attaches ``Idempotency-Key`` and ``X-NYX-Guard-Rail`` headers, reserves budget before
        dispatch, auto-releases strictly on HTTP 400/401/403/404/422 (never settled), and fails
        closed on network timeouts or 5xx responses so retries cannot double-charge.
        """
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise SpendGuardError(f"Invalid target URL: {url!r}", error_code="invalid_target")
        host = parsed.hostname.lower()
        resource = parsed.path or "/"
        idem_key = (
            str(idempotency_key).strip()
            if idempotency_key is not None and str(idempotency_key).strip()
            else hashlib.sha3_256(
                f"{method}:{url}:{len(body or b'')}:{time.time_ns()}:{secrets.token_hex(8)}".encode("utf-8")
            ).hexdigest()[:24]
        )
        req_headers = dict(headers or {})
        req_headers.setdefault("Idempotency-Key", idem_key)
        req_headers.setdefault("X-NYX-Guard-Rail", self.rail)

        self.reserve(
            idempotency_key=idem_key,
            target=host,
            amount=amount,
            resource=resource,
        )

        def _default_sender(
            u: str, m: str, hdrs: Dict[str, str], data: Optional[bytes], to: float
        ) -> Tuple[int, Dict[str, str], bytes]:
            req = urllib.request.Request(u, data=data, headers=hdrs, method=m)
            try:
                with urllib.request.urlopen(req, timeout=to) as resp:
                    return int(resp.status), dict(resp.headers.items()), resp.read()
            except urllib.error.HTTPError as err:
                return int(err.code), dict(err.headers.items()) if err.headers else {}, err.read()

        sender = http_sender or _default_sender
        try:
            status_code, resp_headers, resp_body = sender(url, method.upper(), req_headers, body, timeout)
        except Exception:
            # Timeout / connection reset: fail closed (stays pending until reconciled).
            raise

        if 200 <= status_code < 300:
            self.confirm(idem_key, external_ref=resp_headers.get("X-Request-Id") or resp_headers.get("x-request-id"))
        elif status_code in (400, 401, 403, 404, 422):
            # Deterministic client rejection before billing settlement.
            self.release(idem_key, external_ref=f"http_{status_code}")
        # 5xx / 408 / 429 / 402 stay pending (fail-closed) unless reconciled.
        return status_code, resp_headers, resp_body


def deterministic_idempotency_key(*parts: Any) -> str:
    """Create a collision-resistant deterministic idempotency key from framework run/step/tool args."""
    payload = json.dumps([str(p) for p in parts], separators=(",", ":"), sort_keys=True).encode("utf-8")
    return "nyx_" + hashlib.sha3_256(payload).hexdigest()[:24]


__all__ = [
    "GuardKillSwitchEvent",
    "GuardKillSwitchReconciliation",
    "GuardReservation",
    "NANOUNITS_PER_UNIT",
    "NeverDispatchedError",
    "SUPPORTED_RAILS",
    "SpendGuard",
    "SpendGuardError",
    "deterministic_idempotency_key",
    "format_nanounits",
    "parse_amount_to_nanounits",
]
