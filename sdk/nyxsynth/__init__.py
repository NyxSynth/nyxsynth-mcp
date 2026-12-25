"""NyxSynth (NYX) 3-Line Machine Economy SDK (Zero External Dependencies).

Enables any AI agent, bot, API, or MCP tool to charge and settle natively in NYX
over HTTP 402 with exact 9-decimal int64 (`nNYX`) accounting, scoped spend caps,
recipient allowlists, idempotent retry reservations, and a 1-call kill switch.

Quickstart (3 lines):
    from nyxsynth import Nyx402Paywall, NyxAgentWallet

    paywall = Nyx402Paywall(price_nyx="0.001", recipient="bcp1provider...")
    proof = agent_wallet.pay_402(paywall.challenge(resource="/v1/inference"), idempotency_key="req-001")
    receipt = paywall.verify_payment(proof)
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import time
import warnings
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, Optional, Set, Tuple, Union

NNYX_PER_NYX = 1_000_000_000
MAX_SUPPLY_NNYX = 1_000_000_000 * NNYX_PER_NYX


def parse_nyx_to_nnyx(amount_str: str | int | Decimal) -> int:
    if isinstance(amount_str, bool) or isinstance(amount_str, float):
        raise TypeError("Pass str, int, or Decimal (floats forbidden)")
    dec = Decimal(str(amount_str).strip())
    if not dec.is_finite() or dec < 0:
        raise ValueError(f"Invalid amount: {amount_str!r}")
    scaled = dec * NNYX_PER_NYX
    if scaled != int(scaled):
        raise ValueError("Max 9 decimals (nNYX)")
    val = int(scaled)
    if val > MAX_SUPPLY_NNYX:
        raise ValueError("Exceeds 1B NYX fixed supply")
    return val


def format_nnyx(nnyx: int) -> str:
    w, f = divmod(int(nnyx), NNYX_PER_NYX)
    return f"{w}.{f:09d}"


def split_fee_nnyx(fee_nnyx: int) -> Tuple[int, int, int]:
    burn = (fee_nnyx * 2000) // 10_000
    treasury = (fee_nnyx * 1000) // 10_000
    return fee_nnyx - burn - treasury, burn, treasury


def _locked(fn):
    @functools.wraps(fn)
    def wrapped(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapped


class NyxPaymentError(ValueError):
    """Raised when an HTTP 402 NYX payment or mandate policy check fails.

    Exposes structured fields (`error_code`, `retryable`, `remaining_nnyx`,
    `reset_at`, `retry_after_seconds`) via `.to_dict()` so autonomous agent
    loops can distinguish cap exhaustion from revoked mandates or upstream
    errors without string-parsing or blind polling.
    """

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "payment_error",
        retryable: bool = False,
        remaining_nnyx: Optional[int] = None,
        reset_at: Optional[int] = None,
        retry_after_seconds: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.retryable = bool(retryable)
        self.remaining_nnyx = remaining_nnyx
        self.reset_at = reset_at
        self.retry_after_seconds = retry_after_seconds

    def to_dict(self) -> Dict[str, Any]:
        return {
            "error": str(self),
            "error_code": self.error_code,
            "retryable": self.retryable,
            "remaining_nnyx": self.remaining_nnyx,
            "remaining_nyx": format_nnyx(self.remaining_nnyx) if self.remaining_nnyx is not None else None,
            "reset_at": self.reset_at,
            "retry_after_seconds": self.retry_after_seconds,
        }


@dataclass(frozen=True)
class Nyx402Challenge:
    challenge_id: str
    resource: str
    recipient: str
    price_nnyx: int
    fee_nnyx: int
    expires_at: int
    network: str = "nyxsynth-testnet-2"
    resolver_endpoint: Optional[str] = None

    def to_headers(self) -> Dict[str, str]:
        headers = {
            "WWW-Authenticate": f'NYX402 challenge="{self.challenge_id}", network="{self.network}"',
            "X-NYX-Challenge-Id": self.challenge_id,
            "X-NYX-Resource": self.resource,
            "X-NYX-Recipient": self.recipient,
            "X-NYX-Price-NNYX": str(self.price_nnyx),
            "X-NYX-Price-NYX": format_nnyx(self.price_nnyx),
            "X-NYX-Fee-NNYX": str(self.fee_nnyx),
            "X-NYX-Fee-Split": "70/20/10",
            "X-NYX-Expires-At": str(self.expires_at),
            "X-NYX-Network": self.network,
        }
        if self.resolver_endpoint:
            headers["X-NYX-Resolver-Endpoint"] = self.resolver_endpoint
        return headers

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "status": 402,
            "error": "payment_required",
            "challenge_id": self.challenge_id,
            "resource": self.resource,
            "recipient": self.recipient,
            "price_nnyx": self.price_nnyx,
            "price_nyx": format_nnyx(self.price_nnyx),
            "fee_nnyx": self.fee_nnyx,
            "fee_split": {"validator_bps": 7000, "burn_bps": 2000, "treasury_bps": 1000},
            "expires_at": self.expires_at,
            "network": self.network,
        }
        if self.resolver_endpoint:
            payload["resolver_endpoint"] = self.resolver_endpoint
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "Nyx402Challenge":
        return cls(
            challenge_id=str(payload["challenge_id"]),
            resource=str(payload.get("resource", "/")),
            recipient=str(payload["recipient"]),
            price_nnyx=int(payload["price_nnyx"]),
            fee_nnyx=int(payload.get("fee_nnyx", 0)),
            expires_at=int(payload["expires_at"]),
            network=str(payload.get("network", "nyxsynth-testnet-2")),
            resolver_endpoint=(
                str(payload["resolver_endpoint"]).strip()
                if payload.get("resolver_endpoint")
                else None
            ),
        )


@dataclass
class PaymentAttempt:
    """Recorded reservation against wallet balance and mandate cap for fail-closed retry safety."""

    idempotency_key: str
    voucher_id: str
    challenge_id: str
    resource: str
    recipient: str
    amount_nnyx: int
    fee_nnyx: int
    mandate_id: Optional[str]
    created_at: int
    proof: Dict[str, Any]
    status: str = "pending"  # "pending" | "confirmed" | "released"
    retry_count: int = 0
    resolver_endpoint: Optional[str] = None


@dataclass(frozen=True)
class KillSwitchEvent:
    """Decision-time audit record captured whenever an operator or guard pulls the kill switch."""

    event_id: str
    timestamp: int
    reason: str
    triggered_by: str
    mandate_id: Optional[str]
    already_revoked: bool
    balance_nnyx: int
    spent_nnyx: int
    remaining_nnyx: Optional[int]
    pending_attempts_count: int
    pending_amount_nnyx: int
    confirmed_attempts_count: int
    total_retries: int
    recent_recipients: Tuple[str, ...]
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "timestamp": self.timestamp,
            "reason": self.reason,
            "triggered_by": self.triggered_by,
            "mandate_id": self.mandate_id,
            "already_revoked": self.already_revoked,
            "balance_nnyx": self.balance_nnyx,
            "balance_nyx": format_nnyx(self.balance_nnyx),
            "spent_nnyx": self.spent_nnyx,
            "spent_nyx": format_nnyx(self.spent_nnyx),
            "remaining_nnyx": self.remaining_nnyx,
            "remaining_nyx": format_nnyx(self.remaining_nnyx) if self.remaining_nnyx is not None else None,
            "pending_attempts_count": self.pending_attempts_count,
            "pending_amount_nnyx": self.pending_amount_nnyx,
            "confirmed_attempts_count": self.confirmed_attempts_count,
            "total_retries": self.total_retries,
            "recent_recipients": list(self.recent_recipients),
            "metadata": dict(self.metadata),
        }


@dataclass
class AgentMandatePolicy:
    mandate_id: str
    owner_address: str
    max_total_nnyx: int
    max_per_tx_nnyx: int
    allowlist: Set[str] = field(default_factory=set)
    spent_nnyx: int = 0
    revoked: bool = False
    window_seconds: Optional[int] = None
    window_started_at: int = field(default_factory=lambda: int(time.time()))

    @property
    def remaining_nnyx(self) -> int:
        return max(0, self.max_total_nnyx - self.spent_nnyx)

    @property
    def reset_at(self) -> Optional[int]:
        if self.window_seconds is None or self.window_seconds <= 0:
            return None
        return self.window_started_at + self.window_seconds

    def maybe_reset_window(self, now: Optional[int] = None) -> bool:
        if self.window_seconds is None or self.window_seconds <= 0:
            return False
        ts = int(time.time()) if now is None else int(now)
        if ts >= self.window_started_at + self.window_seconds:
            elapsed_windows = (ts - self.window_started_at) // self.window_seconds
            self.window_started_at += elapsed_windows * self.window_seconds
            self.spent_nnyx = 0
            return True
        return False

    def revoke(self) -> None:
        self.revoked = True


class NyxAgentWallet:
    """Autonomous AI agent wallet with hard int64 nNYX spend caps, idempotency reservations & kill switch.

    Pass optional ``state_path`` (SQLite WAL file path) to persist wallet balance,
    mandate state, pending/confirmed/released reservations, and kill-switch audit
    snapshots across process crashes and restarts with zero external dependencies.
    """

    def __init__(
        self,
        address: Optional[str] = None,
        secret_key: Optional[bytes] = None,
        balance_nyx: str | int | Decimal = "100",
        state_path: Optional[Union[str, Path]] = None,
        ephemeral_ok: bool = False,
    ) -> None:
        self._secret = secret_key or secrets.token_bytes(32)
        pub_hash = hashlib.sha3_256(self._secret).hexdigest()[:36]
        self.address = address or f"bcp1{pub_hash}"
        self.balance_nnyx: int = parse_nyx_to_nnyx(balance_nyx)
        self.nonce: int = 0
        self.mandate: Optional[AgentMandatePolicy] = None
        self.attempts: Dict[str, PaymentAttempt] = {}
        self.kill_switch_events: list[KillSwitchEvent] = []
        self._lock = threading.RLock()
        self._state_path: Optional[str] = str(state_path) if state_path is not None else None
        self._conn: Optional[sqlite3.Connection] = None
        if self._state_path is not None:
            self._init_db()
        elif not ephemeral_ok:
            warnings.warn(
                "NyxAgentWallet running in memory-only mode (state_path=None): pending reservations, "
                "mandate spend, and kill-switch audit logs will NOT survive process restarts. Pass "
                "state_path='wallet.db' for SQLite WAL durability or ephemeral_ok=True to silence.",
                RuntimeWarning,
                stacklevel=2,
            )

    def _init_db(self) -> None:
        assert self._state_path is not None
        conn = sqlite3.connect(self._state_path, isolation_level=None, timeout=10.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS wallet_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                address TEXT NOT NULL,
                balance_nnyx INTEGER NOT NULL,
                nonce INTEGER NOT NULL,
                mandate_json TEXT
            );
            CREATE TABLE IF NOT EXISTS payment_attempts (
                idempotency_key TEXT PRIMARY KEY,
                voucher_id TEXT NOT NULL,
                challenge_id TEXT NOT NULL,
                resource TEXT NOT NULL,
                recipient TEXT NOT NULL,
                amount_nnyx INTEGER NOT NULL,
                fee_nnyx INTEGER NOT NULL,
                mandate_id TEXT,
                created_at INTEGER NOT NULL,
                proof_json TEXT NOT NULL,
                status TEXT NOT NULL,
                retry_count INTEGER NOT NULL,
                resolver_endpoint TEXT
            );
            CREATE TABLE IF NOT EXISTS kill_switch_events (
                event_id TEXT PRIMARY KEY,
                timestamp INTEGER NOT NULL,
                payload_json TEXT NOT NULL
            );
            """
        )
        cols = {row[1] for row in conn.execute("PRAGMA table_info(payment_attempts)").fetchall()}
        if "resolver_endpoint" not in cols:
            conn.execute("ALTER TABLE payment_attempts ADD COLUMN resolver_endpoint TEXT")
        self._conn = conn
        row = conn.execute(
            "SELECT address, balance_nnyx, nonce, mandate_json FROM wallet_meta WHERE id = 1"
        ).fetchone()
        if row is None:
            self._save_meta()
        else:
            self.address = str(row[0])
            self.balance_nnyx = int(row[1])
            self.nonce = int(row[2])
            if row[3]:
                md = json.loads(row[3])
                self.mandate = AgentMandatePolicy(
                    mandate_id=md["mandate_id"],
                    owner_address=md["owner_address"],
                    max_total_nnyx=int(md["max_total_nnyx"]),
                    max_per_tx_nnyx=int(md["max_per_tx_nnyx"]),
                    allowlist=set(md.get("allowlist") or ()),
                    spent_nnyx=int(md.get("spent_nnyx", 0)),
                    revoked=bool(md.get("revoked", False)),
                    window_seconds=md.get("window_seconds"),
                    window_started_at=int(md.get("window_started_at", int(time.time()))),
                )
            for arow in conn.execute(
                "SELECT idempotency_key, voucher_id, challenge_id, resource, recipient, "
                "amount_nnyx, fee_nnyx, mandate_id, created_at, proof_json, status, retry_count, "
                "resolver_endpoint FROM payment_attempts"
            ).fetchall():
                att = PaymentAttempt(
                    idempotency_key=arow[0],
                    voucher_id=arow[1],
                    challenge_id=arow[2],
                    resource=arow[3],
                    recipient=arow[4],
                    amount_nnyx=int(arow[5]),
                    fee_nnyx=int(arow[6]),
                    mandate_id=arow[7],
                    created_at=int(arow[8]),
                    proof=json.loads(arow[9]),
                    status=arow[10],
                    retry_count=int(arow[11]),
                    resolver_endpoint=arow[12],
                )
                self.attempts[att.idempotency_key] = att
            for erow in conn.execute(
                "SELECT payload_json FROM kill_switch_events ORDER BY timestamp ASC"
            ).fetchall():
                ed = json.loads(erow[0])
                self.kill_switch_events.append(
                    KillSwitchEvent(
                        event_id=ed["event_id"],
                        timestamp=int(ed["timestamp"]),
                        reason=ed["reason"],
                        triggered_by=ed["triggered_by"],
                        mandate_id=ed.get("mandate_id"),
                        already_revoked=bool(ed.get("already_revoked", False)),
                        balance_nnyx=int(ed["balance_nnyx"]),
                        spent_nnyx=int(ed["spent_nnyx"]),
                        remaining_nnyx=ed.get("remaining_nnyx"),
                        pending_attempts_count=int(ed["pending_attempts_count"]),
                        pending_amount_nnyx=int(ed["pending_amount_nnyx"]),
                        confirmed_attempts_count=int(ed["confirmed_attempts_count"]),
                        total_retries=int(ed["total_retries"]),
                        recent_recipients=tuple(ed.get("recent_recipients") or ()),
                        metadata=dict(ed.get("metadata") or {}),
                    )
                )

    def _mandate_json(self) -> Optional[str]:
        if self.mandate is None:
            return None
        return json.dumps(
            {
                "mandate_id": self.mandate.mandate_id,
                "owner_address": self.mandate.owner_address,
                "max_total_nnyx": self.mandate.max_total_nnyx,
                "max_per_tx_nnyx": self.mandate.max_per_tx_nnyx,
                "allowlist": sorted(self.mandate.allowlist),
                "spent_nnyx": self.mandate.spent_nnyx,
                "revoked": self.mandate.revoked,
                "window_seconds": self.mandate.window_seconds,
                "window_started_at": self.mandate.window_started_at,
            },
            sort_keys=True,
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

    def _save_meta(self) -> None:
        if self._conn is None:
            return
        with self._tx_immediate() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO wallet_meta (id, address, balance_nnyx, nonce, mandate_json) "
                "VALUES (1, ?, ?, ?, ?)",
                (self.address, self.balance_nnyx, self.nonce, self._mandate_json()),
            )

    def _save_attempt_and_meta(self, att: PaymentAttempt) -> None:
        if self._conn is None:
            return
        with self._tx_immediate() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO wallet_meta (id, address, balance_nnyx, nonce, mandate_json) "
                "VALUES (1, ?, ?, ?, ?)",
                (self.address, self.balance_nnyx, self.nonce, self._mandate_json()),
            )
            conn.execute(
                "INSERT OR REPLACE INTO payment_attempts "
                "(idempotency_key, voucher_id, challenge_id, resource, recipient, amount_nnyx, "
                "fee_nnyx, mandate_id, created_at, proof_json, status, retry_count, resolver_endpoint) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    att.idempotency_key,
                    att.voucher_id,
                    att.challenge_id,
                    att.resource,
                    att.recipient,
                    att.amount_nnyx,
                    att.fee_nnyx,
                    att.mandate_id,
                    att.created_at,
                    json.dumps(att.proof, sort_keys=True),
                    att.status,
                    att.retry_count,
                    att.resolver_endpoint,
                ),
            )

    def _save_kill_switch_and_meta(self, event: KillSwitchEvent) -> None:
        if self._conn is None:
            return
        with self._tx_immediate() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO wallet_meta (id, address, balance_nnyx, nonce, mandate_json) "
                "VALUES (1, ?, ?, ?, ?)",
                (self.address, self.balance_nnyx, self.nonce, self._mandate_json()),
            )
            conn.execute(
                "INSERT OR REPLACE INTO kill_switch_events (event_id, timestamp, payload_json) "
                "VALUES (?, ?, ?)",
                (event.event_id, event.timestamp, json.dumps(event.to_dict(), sort_keys=True)),
            )

    @_locked
    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "NyxAgentWallet":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    @property
    def signing_key_hex(self) -> str:
        return hashlib.sha3_256(b"NYX-PUBKEY:" + self._secret).hexdigest()

    @_locked
    def attach_mandate(
        self,
        *,
        max_total_nyx: str | int | Decimal,
        max_per_tx_nyx: str | int | Decimal,
        allowlist: Iterable[str] = (),
        owner_address: Optional[str] = None,
        window_seconds: Optional[int] = None,
        now: Optional[int] = None,
    ) -> AgentMandatePolicy:
        win = int(window_seconds) if window_seconds is not None else None
        if win is not None and win <= 0:
            raise NyxPaymentError("window_seconds must be positive", error_code="invalid_mandate")
        started = int(time.time()) if now is None else int(now)
        self.mandate = AgentMandatePolicy(
            mandate_id=secrets.token_hex(16),
            owner_address=owner_address or self.address,
            max_total_nnyx=parse_nyx_to_nnyx(max_total_nyx),
            max_per_tx_nnyx=parse_nyx_to_nnyx(max_per_tx_nyx),
            allowlist={str(x).strip() for x in allowlist if str(x).strip()},
            window_seconds=win,
            window_started_at=started,
        )
        self._save_meta()
        return self.mandate

    @_locked
    def budget_status(self, *, now: Optional[int] = None) -> Dict[str, Any]:
        ts = int(time.time()) if now is None else int(now)
        pending = [a for a in self.attempts.values() if a.status == "pending"]
        if self.mandate is None:
            return {
                "address": self.address,
                "balance_nnyx": self.balance_nnyx,
                "balance_nyx": format_nnyx(self.balance_nnyx),
                "mandate_active": False,
                "revoked": False,
                "remaining_nnyx": self.balance_nnyx,
                "remaining_nyx": format_nnyx(self.balance_nnyx),
                "reset_at": None,
                "retry_after_seconds": None,
                "pending_attempts": len(pending),
            }
        if self.mandate.maybe_reset_window(ts):
            self._save_meta()
        rem = min(self.balance_nnyx, self.mandate.remaining_nnyx)
        reset_at = self.mandate.reset_at
        retry_after = max(0, reset_at - ts) if (reset_at is not None and rem == 0) else None
        return {
            "address": self.address,
            "mandate_id": self.mandate.mandate_id,
            "balance_nnyx": self.balance_nnyx,
            "balance_nyx": format_nnyx(self.balance_nnyx),
            "mandate_active": not self.mandate.revoked,
            "revoked": self.mandate.revoked,
            "max_total_nnyx": self.mandate.max_total_nnyx,
            "max_per_tx_nnyx": self.mandate.max_per_tx_nnyx,
            "spent_nnyx": self.mandate.spent_nnyx,
            "remaining_nnyx": rem,
            "remaining_nyx": format_nnyx(rem),
            "reset_at": reset_at,
            "retry_after_seconds": retry_after,
            "pending_attempts": len(pending),
        }

    @_locked
    def kill_switch(
        self,
        *,
        reason: str = "manual_revoke",
        triggered_by: str = "operator",
        metadata: Optional[Dict[str, Any]] = None,
        now: Optional[int] = None,
    ) -> Dict[str, Any]:
        ts = int(time.time()) if now is None else int(now)
        already_revoked = bool(self.mandate.revoked) if self.mandate is not None else False
        spent = self.mandate.spent_nnyx if self.mandate is not None else 0
        rem = self.mandate.remaining_nnyx if self.mandate is not None else None
        pending = [a for a in self.attempts.values() if a.status == "pending"]
        confirmed = [a for a in self.attempts.values() if a.status == "confirmed"]
        recent_recips = tuple(
            dict.fromkeys(
                a.recipient for a in sorted(self.attempts.values(), key=lambda x: x.created_at, reverse=True)
            )
        )[:10]
        event = KillSwitchEvent(
            event_id=secrets.token_hex(12),
            timestamp=ts,
            reason=str(reason).strip() or "manual_revoke",
            triggered_by=str(triggered_by).strip() or "operator",
            mandate_id=self.mandate.mandate_id if self.mandate is not None else None,
            already_revoked=already_revoked,
            balance_nnyx=self.balance_nnyx,
            spent_nnyx=spent,
            remaining_nnyx=rem,
            pending_attempts_count=len(pending),
            pending_amount_nnyx=sum(a.amount_nnyx for a in pending),
            confirmed_attempts_count=len(confirmed),
            total_retries=sum(a.retry_count for a in self.attempts.values()),
            recent_recipients=recent_recips,
            metadata=dict(metadata) if metadata else {},
        )
        if self.mandate is not None:
            self.mandate.revoke()
        self.kill_switch_events.append(event)
        self._save_kill_switch_and_meta(event)
        return event.to_dict()

    @_locked
    def get_attempt(self, idempotency_key: str) -> Optional[PaymentAttempt]:
        return self.attempts.get(str(idempotency_key).strip())

    @_locked
    def confirm_attempt(self, idempotency_key: str) -> PaymentAttempt:
        """Mark a pending reservation confirmed after verifying settlement receipt."""
        key = str(idempotency_key).strip()
        attempt = self.attempts.get(key)
        if attempt is None:
            raise NyxPaymentError(f"Unknown idempotency_key: {key!r}")
        if attempt.status == "released":
            raise NyxPaymentError(f"Cannot confirm already released attempt: {key!r}")
        attempt.status = "confirmed"
        self._save_attempt_and_meta(attempt)
        return attempt

    @_locked
    def release_attempt(self, idempotency_key: str) -> PaymentAttempt:
        """Release a pending reservation ONLY after verifying the payment never settled."""
        key = str(idempotency_key).strip()
        attempt = self.attempts.get(key)
        if attempt is None:
            raise NyxPaymentError(f"Unknown idempotency_key: {key!r}")
        if attempt.status != "pending":
            raise NyxPaymentError(
                f"Can only release pending attempt (idempotency_key={key!r} is {attempt.status!r})"
            )
        attempt.status = "released"
        self.balance_nnyx += attempt.amount_nnyx + attempt.fee_nnyx
        if self.mandate is not None and attempt.mandate_id == self.mandate.mandate_id:
            self.mandate.spent_nnyx = max(0, self.mandate.spent_nnyx - attempt.amount_nnyx)
        self._save_attempt_and_meta(attempt)
        return attempt

    @_locked
    def reconcile_attempt(self, idempotency_key: str, outcome: str) -> Dict[str, Any]:
        """Resolve a pending reservation using an explicit 3-state lookup result."""
        key = str(idempotency_key).strip()
        attempt = self.attempts.get(key)
        if attempt is None:
            raise NyxPaymentError(f"Unknown idempotency_key: {key!r}", error_code="unknown_attempt")
        norm = str(outcome).strip().lower()
        if norm == "settled":
            confirmed = self.confirm_attempt(key)
            return {
                "idempotency_key": key,
                "voucher_id": confirmed.voucher_id,
                "status": confirmed.status,
                "resolution": "settled",
                "action": "replay_stored_result",
                "resolver_endpoint": confirmed.resolver_endpoint,
            }
        if norm == "proven_not_settled":
            released = self.release_attempt(key)
            return {
                "idempotency_key": key,
                "voucher_id": released.voucher_id,
                "status": released.status,
                "resolution": "proven_not_settled",
                "action": "safe_to_retry",
                "resolver_endpoint": released.resolver_endpoint,
            }
        if norm == "could_not_check":
            if attempt.status != "pending":
                return {
                    "idempotency_key": key,
                    "voucher_id": attempt.voucher_id,
                    "status": attempt.status,
                    "resolution": attempt.status,
                    "action": "already_terminal",
                    "resolver_endpoint": attempt.resolver_endpoint,
                }
            return {
                "idempotency_key": key,
                "voucher_id": attempt.voucher_id,
                "status": "pending",
                "resolution": "unknown",
                "action": "stay_locked_unknown",
                "resolver_endpoint": attempt.resolver_endpoint,
            }
        raise NyxPaymentError(
            f"Unsupported reconciliation outcome {outcome!r}; expected 'settled', 'proven_not_settled', or 'could_not_check'",
            error_code="invalid_reconciliation_outcome",
        )

    @_locked
    def pay_402(
        self,
        challenge: Nyx402Challenge,
        *,
        idempotency_key: Optional[str] = None,
        resolver_endpoint: Optional[str] = None,
        now: Optional[int] = None,
    ) -> Dict[str, Any]:
        ts = int(time.time()) if now is None else int(now)
        if self.mandate is not None:
            self.mandate.maybe_reset_window(ts)
        rem_budget = (
            min(self.balance_nnyx, self.mandate.remaining_nnyx)
            if self.mandate is not None
            else self.balance_nnyx
        )
        reset_at = self.mandate.reset_at if self.mandate is not None else None

        if ts > challenge.expires_at:
            raise NyxPaymentError(
                "Challenge expired",
                error_code="challenge_expired",
                retryable=True,
                remaining_nnyx=rem_budget,
                reset_at=reset_at,
            )

        idem_key = (
            str(idempotency_key).strip()
            if idempotency_key is not None and str(idempotency_key).strip()
            else f"challenge:{challenge.challenge_id}"
        )
        prev = self.attempts.get(idem_key)
        retry_count = 0
        if prev is not None:
            if prev.status == "confirmed":
                raise NyxPaymentError(
                    f"Payment already confirmed for idempotency_key={idem_key!r} (voucher_id={prev.voucher_id})",
                    error_code="already_confirmed",
                    retryable=False,
                    remaining_nnyx=rem_budget,
                    reset_at=reset_at,
                )
            if prev.status == "pending":
                resolver_hint = (
                    f" via resolver_endpoint={prev.resolver_endpoint!r}"
                    if prev.resolver_endpoint
                    else " via paywall.lookup_receipt()"
                )
                raise NyxPaymentError(
                    f"Ambiguous pending payment for idempotency_key={idem_key!r} "
                    f"(voucher_id={prev.voucher_id}); reconcile{resolver_hint} "
                    f"then call reconcile_attempt() / confirm_attempt() / release_attempt() before retrying",
                    error_code="pending_payment_ambiguous",
                    retryable=False,
                    remaining_nnyx=rem_budget,
                    reset_at=reset_at,
                )
            retry_count = prev.retry_count + 1

        total_debit = challenge.price_nnyx + challenge.fee_nnyx
        if total_debit > self.balance_nnyx:
            raise NyxPaymentError(
                "Insufficient nNYX balance",
                error_code="insufficient_balance",
                retryable=False,
                remaining_nnyx=self.balance_nnyx,
                reset_at=reset_at,
            )

        if self.mandate is not None:
            if self.mandate.revoked:
                raise NyxPaymentError(
                    "Agent mandate revoked by kill-switch",
                    error_code="mandate_revoked",
                    retryable=False,
                    remaining_nnyx=0,
                    reset_at=None,
                )
            if challenge.price_nnyx > self.mandate.max_per_tx_nnyx:
                raise NyxPaymentError(
                    f"Exceeds per-TX mandate cap ({format_nnyx(challenge.price_nnyx)} > {format_nnyx(self.mandate.max_per_tx_nnyx)} NYX)",
                    error_code="per_tx_cap_exceeded",
                    retryable=False,
                    remaining_nnyx=rem_budget,
                    reset_at=reset_at,
                )
            if self.mandate.spent_nnyx + challenge.price_nnyx > self.mandate.max_total_nnyx:
                retry_after = max(1, reset_at - ts) if reset_at is not None else None
                raise NyxPaymentError(
                    "Exceeds cumulative mandate spend cap",
                    error_code="budget_exhausted",
                    retryable=reset_at is not None,
                    remaining_nnyx=self.mandate.remaining_nnyx,
                    reset_at=reset_at,
                    retry_after_seconds=retry_after,
                )
            if self.mandate.allowlist and challenge.recipient not in self.mandate.allowlist:
                raise NyxPaymentError(
                    f"Recipient {challenge.recipient} not in mandate allowlist",
                    error_code="recipient_not_allowlisted",
                    retryable=False,
                    remaining_nnyx=rem_budget,
                    reset_at=reset_at,
                )

        self.balance_nnyx -= total_debit
        if self.mandate is not None:
            self.mandate.spent_nnyx += challenge.price_nnyx
        tx_nonce = self.nonce
        self.nonce += 1

        val_nnyx, burn_nnyx, treas_nnyx = split_fee_nnyx(challenge.fee_nnyx)
        body = {
            "challenge_id": challenge.challenge_id,
            "idempotency_key": idem_key,
            "network": challenge.network,
            "payer": self.address,
            "recipient": challenge.recipient,
            "resource": challenge.resource,
            "amount_nnyx": challenge.price_nnyx,
            "fee_nnyx": challenge.fee_nnyx,
            "fee_split_nnyx": {
                "validator": val_nnyx,
                "burn": burn_nnyx,
                "treasury": treas_nnyx,
            },
            "nonce": tx_nonce,
            "mandate_id": self.mandate.mandate_id if self.mandate else None,
            "timestamp": ts,
        }
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        sig = hmac.new(self._secret, canonical, hashlib.sha3_256).hexdigest()
        voucher_id = hashlib.sha3_256(canonical + sig.encode("ascii")).hexdigest()[:32]
        proof = {
            "body": body,
            "payer_pubkey_hash": self.signing_key_hex,
            "signature": sig,
            "voucher_id": voucher_id,
        }
        effective_resolver = (
            str(resolver_endpoint).strip()
            if resolver_endpoint is not None and str(resolver_endpoint).strip()
            else challenge.resolver_endpoint
        )
        att = PaymentAttempt(
            idempotency_key=idem_key,
            voucher_id=voucher_id,
            challenge_id=challenge.challenge_id,
            resource=challenge.resource,
            recipient=challenge.recipient,
            amount_nnyx=challenge.price_nnyx,
            fee_nnyx=challenge.fee_nnyx,
            mandate_id=self.mandate.mandate_id if self.mandate else None,
            created_at=ts,
            proof=proof,
            status="pending",
            retry_count=retry_count,
            resolver_endpoint=effective_resolver,
        )
        self.attempts[idem_key] = att
        self._save_attempt_and_meta(att)
        return proof


class Nyx402Paywall:
    """Zero-dependency HTTP 402 NYX paywall with idempotent receipt lookup and replay protection.

    Pass optional ``state_path`` (SQLite WAL file path) to persist active challenges,
    settled vouchers, and idempotency receipts across server restarts.
    """

    def __init__(
        self,
        *,
        price_nyx: str | int | Decimal,
        recipient: str,
        fee_nyx: str | int | Decimal = "0.0001",
        ttl_sec: int = 300,
        network: str = "nyxsynth-testnet-2",
        state_path: Optional[Union[str, Path]] = None,
        ephemeral_ok: bool = False,
    ) -> None:
        self.price_nnyx = parse_nyx_to_nnyx(price_nyx)
        if self.price_nnyx <= 0:
            raise NyxPaymentError("price_nyx must be positive")
        self.fee_nnyx = parse_nyx_to_nnyx(fee_nyx)
        self.recipient = str(recipient).strip()
        if not self.recipient:
            raise NyxPaymentError("recipient must not be empty")
        self.ttl_sec = max(10, int(ttl_sec))
        self.network = network
        self._active_challenges: Dict[str, Nyx402Challenge] = {}
        self._settled_vouchers: Set[str] = set()
        self._receipts_by_voucher: Dict[str, Dict[str, Any]] = {}
        self._receipts_by_payer_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.total_earned_nnyx: int = 0
        self.total_burned_nnyx: int = 0
        self._lock = threading.RLock()
        self._state_path: Optional[str] = str(state_path) if state_path is not None else None
        self._conn: Optional[sqlite3.Connection] = None
        if self._state_path is not None:
            self._init_db()
        elif not ephemeral_ok:
            warnings.warn(
                "Nyx402Paywall running in memory-only mode (state_path=None): settled receipts and "
                "replay protection will NOT survive server restarts. Pass state_path='paywall.db' "
                "for SQLite WAL durability or ephemeral_ok=True to silence.",
                RuntimeWarning,
                stacklevel=2,
            )

    def _init_db(self) -> None:
        assert self._state_path is not None
        conn = sqlite3.connect(self._state_path, isolation_level=None, timeout=10.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS paywall_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                total_earned_nnyx INTEGER NOT NULL,
                total_burned_nnyx INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS active_challenges (
                challenge_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settled_receipts (
                voucher_id TEXT PRIMARY KEY,
                payer TEXT NOT NULL,
                idempotency_key TEXT,
                receipt_json TEXT NOT NULL
            );
            """
        )
        self._conn = conn
        row = conn.execute(
            "SELECT total_earned_nnyx, total_burned_nnyx FROM paywall_meta WHERE id = 1"
        ).fetchone()
        if row is None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO paywall_meta (id, total_earned_nnyx, total_burned_nnyx) VALUES (1, 0, 0)"
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        else:
            self.total_earned_nnyx = int(row[0])
            self.total_burned_nnyx = int(row[1])
        for crow in conn.execute("SELECT payload_json FROM active_challenges").fetchall():
            cd = json.loads(crow[0])
            ch = Nyx402Challenge(
                challenge_id=cd["challenge_id"],
                resource=cd["resource"],
                recipient=cd["recipient"],
                price_nnyx=int(cd["price_nnyx"]),
                fee_nnyx=int(cd["fee_nnyx"]),
                expires_at=int(cd["expires_at"]),
                network=cd["network"],
            )
            self._active_challenges[ch.challenge_id] = ch
        for rrow in conn.execute(
            "SELECT voucher_id, payer, idempotency_key, receipt_json FROM settled_receipts"
        ).fetchall():
            vid, payer, idem_key, rjson = rrow
            rec = json.loads(rjson)
            self._settled_vouchers.add(vid)
            self._receipts_by_voucher[vid] = rec
            if payer and idem_key:
                self._receipts_by_payer_key[(payer, idem_key)] = rec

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

    @_locked
    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "Nyx402Paywall":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    @_locked
    def challenge(self, resource: str = "/") -> Nyx402Challenge:
        cid = secrets.token_hex(16)
        ch = Nyx402Challenge(
            challenge_id=cid,
            resource=str(resource),
            recipient=self.recipient,
            price_nnyx=self.price_nnyx,
            fee_nnyx=self.fee_nnyx,
            expires_at=int(time.time()) + self.ttl_sec,
            network=self.network,
        )
        self._active_challenges[cid] = ch
        if self._conn is not None:
            with self._tx_immediate() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO active_challenges (challenge_id, payload_json) VALUES (?, ?)",
                    (
                        cid,
                        json.dumps(
                            {
                                "challenge_id": ch.challenge_id,
                                "resource": ch.resource,
                                "recipient": ch.recipient,
                                "price_nnyx": ch.price_nnyx,
                                "fee_nnyx": ch.fee_nnyx,
                                "expires_at": ch.expires_at,
                                "network": ch.network,
                            },
                            sort_keys=True,
                        ),
                    ),
                )
        return ch

    @_locked
    def lookup_receipt(
        self,
        *,
        voucher_id: Optional[str] = None,
        payer: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Reconcile ambiguous timeout outcomes by looking up settled receipts without charging again."""
        if voucher_id:
            rec = self._receipts_by_voucher.get(str(voucher_id).strip())
            if rec is not None:
                return dict(rec)
        if idempotency_key:
            key = str(idempotency_key).strip()
            if payer:
                rec = self._receipts_by_payer_key.get((str(payer).strip(), key))
                if rec is not None:
                    return dict(rec)
            else:
                matches = [r for (_, k), r in self._receipts_by_payer_key.items() if k == key]
                if len(matches) == 1:
                    return dict(matches[0])
        return None

    @_locked
    def verify_payment(
        self,
        proof: Dict[str, Any],
        *,
        allow_idempotent_replay: bool = False,
    ) -> Dict[str, Any]:
        if not isinstance(proof, dict) or not isinstance(proof.get("body"), dict):
            raise NyxPaymentError("Malformed payment proof")
        body = proof["body"]
        cid = str(body.get("challenge_id", ""))
        vid = str(proof.get("voucher_id", ""))
        payer = str(body.get("payer", "")).strip()
        idem_key = str(body.get("idempotency_key", "")).strip()

        if payer and idem_key:
            cached = self._receipts_by_payer_key.get((payer, idem_key))
            if cached is not None:
                if allow_idempotent_replay and vid and vid == cached["voucher_id"]:
                    return {**cached, "idempotent_replay": True}
                if vid and vid == cached["voucher_id"]:
                    raise NyxPaymentError("Replay detected: voucher already settled")
                raise NyxPaymentError(
                    f"Idempotency key {idem_key!r} already settled under voucher_id={cached['voucher_id']}"
                )

        ch = self._active_challenges.get(cid)
        if ch is None:
            raise NyxPaymentError("Unknown or already consumed challenge_id")
        if int(time.time()) > ch.expires_at:
            self._active_challenges.pop(cid, None)
            raise NyxPaymentError("Challenge expired")
        if not vid or vid in self._settled_vouchers:
            raise NyxPaymentError("Replay detected: voucher already settled")
        if str(body.get("recipient")) != ch.recipient:
            raise NyxPaymentError("Recipient mismatch")
        if int(body.get("amount_nnyx", -1)) < ch.price_nnyx:
            raise NyxPaymentError("Underpaid nNYX amount")
        if int(body.get("fee_nnyx", -1)) < ch.fee_nnyx:
            raise NyxPaymentError("Insufficient protocol fee")

        self._active_challenges.pop(cid, None)
        self._settled_vouchers.add(vid)
        val_nnyx, burn_nnyx, treas_nnyx = split_fee_nnyx(int(body["fee_nnyx"]))
        self.total_earned_nnyx += int(body["amount_nnyx"])
        self.total_burned_nnyx += burn_nnyx
        receipt = {
            "settled": True,
            "voucher_id": vid,
            "idempotency_key": idem_key or None,
            "resource": ch.resource,
            "payer": payer,
            "recipient": ch.recipient,
            "amount_nyx": format_nnyx(int(body["amount_nnyx"])),
            "burned_nnyx": burn_nnyx,
            "validator_fee_nnyx": val_nnyx,
            "treasury_fee_nnyx": treas_nnyx,
        }
        self._receipts_by_voucher[vid] = receipt
        if payer and idem_key:
            self._receipts_by_payer_key[(payer, idem_key)] = receipt
        if self._conn is not None:
            with self._tx_immediate() as conn:
                conn.execute("DELETE FROM active_challenges WHERE challenge_id = ?", (cid,))
                conn.execute(
                    "INSERT OR REPLACE INTO settled_receipts (voucher_id, payer, idempotency_key, receipt_json) "
                    "VALUES (?, ?, ?, ?)",
                    (vid, payer, idem_key or None, json.dumps(receipt, sort_keys=True)),
                )
                conn.execute(
                    "UPDATE paywall_meta SET total_earned_nnyx = ?, total_burned_nnyx = ? WHERE id = 1",
                    (self.total_earned_nnyx, self.total_burned_nnyx),
                )
        return dict(receipt)


def nyx_paywall(
    *,
    price_nyx: str | int | Decimal,
    recipient: str,
    fee_nyx: str | int | Decimal = "0.0001",
) -> Tuple[Nyx402Paywall, Callable[[Callable[..., Any]], Callable[..., Any]]]:
    """3-line decorator factory to gate any Python tool/endpoint behind HTTP 402 NYX."""
    pw = Nyx402Paywall(price_nyx=price_nyx, recipient=recipient, fee_nyx=fee_nyx)

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(*args: Any, payment_proof: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Any:
            if payment_proof is None:
                return pw.challenge(resource=fn.__name__).to_dict()
            receipt = pw.verify_payment(payment_proof)
            return {"receipt": receipt, "result": fn(*args, **kwargs)}

        wrapped.__name__ = fn.__name__
        return wrapped

    return pw, decorator


from .guard import (
    GuardKillSwitchEvent,
    GuardKillSwitchReconciliation,
    GuardReservation,
    NANOUNITS_PER_UNIT,
    NeverDispatchedError,
    SUPPORTED_RAILS,
    SpendGuard,
    SpendGuardError,
    deterministic_idempotency_key,
    format_nanounits,
    parse_amount_to_nanounits,
)
from .adapters import (
    NyxCrewAIGuard,
    NyxLangGraphGuard,
    NyxPaywallASGIMiddleware,
    guard_crewai_tool,
    guard_langgraph_tool,
    nyx_fastapi_paywall_dependency,
)

__all__ = [
    "AgentMandatePolicy",
    "GuardKillSwitchEvent",
    "GuardKillSwitchReconciliation",
    "GuardReservation",
    "KillSwitchEvent",
    "NANOUNITS_PER_UNIT",
    "NeverDispatchedError",
    "Nyx402Challenge",
    "Nyx402Paywall",
    "NyxAgentWallet",
    "NyxCrewAIGuard",
    "NyxLangGraphGuard",
    "NyxPaymentError",
    "NyxPaywallASGIMiddleware",
    "PaymentAttempt",
    "SUPPORTED_RAILS",
    "SpendGuard",
    "SpendGuardError",
    "deterministic_idempotency_key",
    "format_nanounits",
    "guard_crewai_tool",
    "guard_langgraph_tool",
    "nyx_fastapi_paywall_dependency",
    "nyx_paywall",
    "parse_amount_to_nanounits",
]
