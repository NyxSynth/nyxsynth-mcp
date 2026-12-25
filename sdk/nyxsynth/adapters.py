"""1-Line Drop-In Python Framework Adapters for NyxSynth (Zero Mandatory Dependencies).

Provides pure-stdlib, duck-typed integrations that work immediately with:
  - FastAPI / Starlette (ASGI 3.0 HTTP 402 paywall middleware & request dependency)
  - LangGraph (ToolNode / sync+async tool wrapper & state-aware step guard)
  - CrewAI (Crew/root-run budget guard, BaseTool wrapper & before_tool_call hook)

No FastAPI, Starlette, LangGraph, or CrewAI installation is required to import this module.
"""

from __future__ import annotations

import functools
import inspect
import json
from decimal import Decimal
from typing import Any, Awaitable, Callable, Dict, Iterable, Optional, Sequence, Union

from .guard import (
    SpendGuard,
    SpendGuardError,
    deterministic_idempotency_key,
)


# ---------------------------------------------------------------------------
# 1. FastAPI / Starlette 1-Line ASGI 3.0 HTTP 402 Paywall Middleware
# ---------------------------------------------------------------------------

class NyxPaywallASGIMiddleware:
    """Drop-in ASGI 3.0 middleware gating FastAPI/Starlette routes behind HTTP 402.

    Usage (1 line in FastAPI):
        app.add_middleware(
            NyxPaywallASGIMiddleware,
            paywall=Nyx402Paywall(price_nyx="0.01", recipient="bcp1provider", state_path="pw.db"),
            protected_prefixes=("/v1/infer", "/v1/tools"),
        )
    """

    def __init__(
        self,
        app: Callable[[Dict[str, Any], Callable[[], Awaitable[Dict[str, Any]]], Callable[[Dict[str, Any]], Awaitable[None]]], Awaitable[None]],
        *,
        paywall: Any,
        protected_prefixes: Sequence[str] = ("/",),
        payment_headers: Sequence[str] = ("x-nyx-payment", "payment-signature"),
        allow_idempotent_replay: bool = True,
    ) -> None:
        self.app = app
        self.paywall = paywall
        self.protected_prefixes = tuple(str(p) for p in protected_prefixes)
        self.payment_headers = tuple(h.lower().encode("latin-1") for h in payment_headers)
        self.allow_idempotent_replay = bool(allow_idempotent_replay)

    def _is_protected(self, path: str) -> bool:
        return any(path.startswith(prefix) for prefix in self.protected_prefixes)

    async def __call__(
        self,
        scope: Dict[str, Any],
        receive: Callable[[], Awaitable[Dict[str, Any]]],
        send: Callable[[Dict[str, Any]], Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "/")
        if not self._is_protected(path):
            await self.app(scope, receive, send)
            return

        raw_headers = dict(
            (k.lower(), v) for k, v in (scope.get("headers") or ())
        )
        raw_payment: Optional[bytes] = None
        for hdr in self.payment_headers:
            if hdr in raw_headers and raw_headers[hdr].strip():
                raw_payment = raw_headers[hdr].strip()
                break

        if raw_payment is None:
            challenge = self.paywall.challenge(resource=path)
            body = json.dumps(challenge.to_dict(), sort_keys=True).encode("utf-8")
            hdrs = [(b"content-type", b"application/json")]
            for k, v in challenge.to_headers().items():
                hdrs.append((k.lower().encode("latin-1"), str(v).encode("latin-1")))
            await send({"type": "http.response.start", "status": 402, "headers": hdrs})
            await send({"type": "http.response.body", "body": body})
            return

        try:
            proof = json.loads(raw_payment.decode("utf-8"))
            receipt = self.paywall.verify_payment(
                proof,
                allow_idempotent_replay=self.allow_idempotent_replay,
            )
        except Exception as exc:
            err_payload = (
                exc.to_dict()
                if hasattr(exc, "to_dict") and callable(exc.to_dict)
                else {"error": str(exc), "error_code": "invalid_payment_proof"}
            )
            body = json.dumps(err_payload, sort_keys=True).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 402,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        scope["nyx_receipt"] = receipt
        if isinstance(scope.get("state"), dict):
            scope["state"]["nyx_receipt"] = receipt
        await self.app(scope, receive, send)


def nyx_fastapi_paywall_dependency(
    paywall: Any,
    *,
    allow_idempotent_replay: bool = True,
) -> Callable[[Any], Dict[str, Any]]:
    """Return a FastAPI-compatible dependency verifying X-NYX-Payment on a single route."""

    def _verify_request(request: Any) -> Dict[str, Any]:
        headers = getattr(request, "headers", {}) or {}
        raw = headers.get("x-nyx-payment") or headers.get("X-NYX-Payment") or headers.get("payment-signature")
        path = str(getattr(getattr(request, "url", None), "path", "/") or "/")
        if not raw:
            challenge = paywall.challenge(resource=path)
            return {
                "status_code": 402,
                "headers": challenge.to_headers(),
                "detail": challenge.to_dict(),
                "paid": False,
            }
        proof = json.loads(raw) if isinstance(raw, str) else raw
        receipt = paywall.verify_payment(proof, allow_idempotent_replay=allow_idempotent_replay)
        return {"status_code": 200, "paid": True, "receipt": receipt}

    return _verify_request


# ---------------------------------------------------------------------------
# 2. LangGraph 1-Line Tool & Graph-Step Spend Guard
# ---------------------------------------------------------------------------

class NyxLangGraphGuard:
    """1-line spend cap, allowlist, and kill-switch guard for LangGraph agents & tools.

    Works with plain callables, LangChain/LangGraph Tool objects (`.invoke` / `.ainvoke`
    / `.__call__`), and graph state dictionaries without requiring LangGraph installed.
    """

    def __init__(
        self,
        guard: SpendGuard,
        *,
        raise_on_block: bool = False,
    ) -> None:
        self.guard = guard
        self.raise_on_block = bool(raise_on_block)

    def wrap_tool(
        self,
        tool: Any,
        *,
        cost: Union[str, int, Decimal],
        target: Optional[str] = None,
        tool_name: Optional[str] = None,
        cost_extractor: Optional[Callable[[Any], Optional[Union[str, int, Decimal]]]] = None,
    ) -> Callable[..., Any]:
        """Wrap any sync or async LangGraph tool in 1 line with SQLite WAL spend protection."""
        name = tool_name or getattr(tool, "name", None) or getattr(tool, "__name__", "tool")
        effective_target = (target or name).strip().lower()
        is_async = inspect.iscoroutinefunction(tool) or (
            hasattr(tool, "ainvoke") and not callable(tool)
        )

        if is_async:
            @functools.wraps(tool if callable(tool) else lambda *a, **kw: None)
            async def _async_wrapped(*args: Any, config: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Any:
                thread_id = (
                    ((config or {}).get("configurable") or {}).get("thread_id")
                    if isinstance(config, dict)
                    else None
                )
                idem_key = kwargs.pop("idempotency_key", None) or deterministic_idempotency_key(
                    "langgraph", thread_id or "default", name, args, kwargs
                )

                async def _call() -> Any:
                    if hasattr(tool, "ainvoke") and not inspect.iscoroutinefunction(tool):
                        return await tool.ainvoke(args[0] if len(args) == 1 else kwargs, config=config)
                    return await tool(*args, **kwargs)

                try:
                    return await self.guard.execute_async(
                        idempotency_key=idem_key,
                        target=effective_target,
                        amount=cost,
                        resource=f"langgraph:{name}",
                        fn=_call,
                        cost_extractor=cost_extractor,
                        metadata={"framework": "langgraph", "tool": name, "thread_id": thread_id},
                    )
                except SpendGuardError as err:
                    if self.raise_on_block:
                        raise
                    return {"blocked": True, **err.to_dict()}

            _async_wrapped.__name__ = name
            return _async_wrapped

        @functools.wraps(tool if callable(tool) else lambda *a, **kw: None)
        def _sync_wrapped(*args: Any, config: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Any:
            thread_id = (
                ((config or {}).get("configurable") or {}).get("thread_id")
                if isinstance(config, dict)
                else None
            )
            idem_key = kwargs.pop("idempotency_key", None) or deterministic_idempotency_key(
                "langgraph", thread_id or "default", name, args, kwargs
            )

            def _call() -> Any:
                if hasattr(tool, "invoke") and not callable(tool):
                    return tool.invoke(args[0] if len(args) == 1 else kwargs, config=config)
                return tool(*args, **kwargs)

            try:
                return self.guard.execute(
                    idempotency_key=idem_key,
                    target=effective_target,
                    amount=cost,
                    resource=f"langgraph:{name}",
                    fn=_call,
                    cost_extractor=cost_extractor,
                    metadata={"framework": "langgraph", "tool": name, "thread_id": thread_id},
                )
            except SpendGuardError as err:
                if self.raise_on_block:
                    raise
                return {"blocked": True, **err.to_dict()}

        _sync_wrapped.__name__ = name
        return _sync_wrapped

    def as_budget_gate_node(self, *, cost_per_step: Union[str, int, Decimal], target: str = "langgraph.step") -> Callable[[Dict[str, Any]], Dict[str, Any]]:
        """Return a LangGraph node function that enforces per-step budget and kill-switch checks."""

        def _gate_node(state: Dict[str, Any]) -> Dict[str, Any]:
            thread_id = str(state.get("thread_id") or "default")
            step = int(state.get("step", 0))
            idem_key = deterministic_idempotency_key("langgraph_step", thread_id, step)
            try:
                self.guard.reserve(
                    idempotency_key=idem_key,
                    target=target,
                    amount=cost_per_step,
                    resource=f"langgraph:step:{step}",
                    metadata={"framework": "langgraph", "step": step},
                )
                self.guard.confirm(idem_key)
                return {
                    **state,
                    "step": step + 1,
                    "nyx_budget": self.guard.status(),
                    "nyx_blocked": False,
                }
            except SpendGuardError as err:
                if self.raise_on_block:
                    raise
                return {
                    **state,
                    "nyx_blocked": True,
                    "nyx_error": err.to_dict(),
                }

        return _gate_node


def guard_langgraph_tool(
    tool: Any,
    *,
    guard: SpendGuard,
    cost: Union[str, int, Decimal],
    target: Optional[str] = None,
    raise_on_block: bool = False,
) -> Callable[..., Any]:
    """1-line helper wrapping a single LangGraph tool with a SpendGuard."""
    return NyxLangGraphGuard(guard, raise_on_block=raise_on_block).wrap_tool(
        tool, cost=cost, target=target
    )


# ---------------------------------------------------------------------------
# 3. CrewAI 1-Line Root-Run & Tool Budget Guard
# ---------------------------------------------------------------------------

class NyxCrewAIGuard:
    """1-line spend cap, root-run reservation, and kill-switch guard for CrewAI crews & tools.

    Designed for multi-agent delegation: all agents and subtasks in a Crew share one
    SQLite WAL SpendGuard scoped by ``crew_run_id``, so delegated retries cannot multiply
    total spend past the hard ceiling.
    """

    def __init__(
        self,
        guard: SpendGuard,
        *,
        crew_run_id: Optional[str] = None,
        raise_on_block: bool = False,
    ) -> None:
        self.guard = guard
        self.crew_run_id = crew_run_id or f"crew_{guard.guard_id}"
        self.raise_on_block = bool(raise_on_block)

    def wrap_tool(
        self,
        tool: Any,
        *,
        cost: Union[str, int, Decimal],
        target: Optional[str] = None,
        tool_name: Optional[str] = None,
        cost_extractor: Optional[Callable[[Any], Optional[Union[str, int, Decimal]]]] = None,
    ) -> Any:
        """Wrap a CrewAI BaseTool (`_run`/`run`) or plain callable in 1 line."""
        name = tool_name or getattr(tool, "name", None) or getattr(tool, "__name__", "crew_tool")
        effective_target = (target or name).strip().lower()
        guard = self.guard
        crew_run_id = self.crew_run_id
        raise_on_block = self.raise_on_block

        def _invoke_guarded(exec_fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            task_id = kwargs.pop("task_id", None) or "task"
            idem_key = kwargs.pop("idempotency_key", None) or deterministic_idempotency_key(
                "crewai", crew_run_id, task_id, name, args, kwargs
            )
            try:
                return guard.execute(
                    idempotency_key=idem_key,
                    target=effective_target,
                    amount=cost,
                    resource=f"crewai:{name}",
                    fn=lambda: exec_fn(*args, **kwargs),
                    cost_extractor=cost_extractor,
                    metadata={"framework": "crewai", "crew_run_id": crew_run_id, "task_id": task_id, "tool": name},
                )
            except SpendGuardError as err:
                if raise_on_block:
                    raise
                return json.dumps({"blocked": True, **err.to_dict()}, sort_keys=True)

        # Duck-typed CrewAI BaseTool wrapper preserving .name / .description / ._run / .run
        if hasattr(tool, "_run") and callable(getattr(tool, "_run")):
            class _GuardedCrewToolProxy:
                def __init__(self, inner: Any) -> None:
                    self._inner = inner
                    self.name = name
                    self.description = getattr(inner, "description", "")

                def _run(self, *args: Any, **kwargs: Any) -> Any:
                    return _invoke_guarded(self._inner._run, *args, **kwargs)

                def run(self, *args: Any, **kwargs: Any) -> Any:
                    target_fn = getattr(self._inner, "run", self._inner._run)
                    return _invoke_guarded(target_fn, *args, **kwargs)

                def __call__(self, *args: Any, **kwargs: Any) -> Any:
                    return self.run(*args, **kwargs)

            return _GuardedCrewToolProxy(tool)

        @functools.wraps(tool)
        def _wrapped_callable(*args: Any, **kwargs: Any) -> Any:
            return _invoke_guarded(tool, *args, **kwargs)

        _wrapped_callable.__name__ = name
        return _wrapped_callable

    def before_tool_call(
        self,
        *,
        tool_name: str,
        cost: Union[str, int, Decimal],
        target: Optional[str] = None,
        task_id: str = "task",
        call_index: int = 0,
    ) -> Dict[str, Any]:
        """Pre-flight reservation hook for CrewAI `before_tool_call` callbacks."""
        idem_key = deterministic_idempotency_key("crewai_hook", self.crew_run_id, task_id, tool_name, call_index)
        try:
            res = self.guard.reserve(
                idempotency_key=idem_key,
                target=(target or tool_name).strip().lower(),
                amount=cost,
                resource=f"crewai:{tool_name}",
                metadata={"framework": "crewai", "crew_run_id": self.crew_run_id, "task_id": task_id},
            )
            return {"allowed": True, "idempotency_key": res.idempotency_key, "reservation": res.to_dict()}
        except SpendGuardError as err:
            if self.raise_on_block:
                raise
            return {"allowed": False, "blocked": True, **err.to_dict()}

    def after_tool_call(
        self,
        idempotency_key: str,
        *,
        actual_amount: Optional[Union[str, int, Decimal]] = None,
        external_ref: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Confirm a pre-flight CrewAI tool reservation once execution succeeds."""
        res = self.guard.confirm(idempotency_key, actual_amount=actual_amount, external_ref=external_ref)
        return res.to_dict()


def guard_crewai_tool(
    tool: Any,
    *,
    guard: SpendGuard,
    cost: Union[str, int, Decimal],
    target: Optional[str] = None,
    crew_run_id: Optional[str] = None,
    raise_on_block: bool = False,
) -> Any:
    """1-line helper wrapping a CrewAI BaseTool or callable with a SpendGuard."""
    return NyxCrewAIGuard(guard, crew_run_id=crew_run_id, raise_on_block=raise_on_block).wrap_tool(
        tool, cost=cost, target=target
    )


__all__ = [
    "NyxCrewAIGuard",
    "NyxLangGraphGuard",
    "NyxPaywallASGIMiddleware",
    "guard_crewai_tool",
    "guard_langgraph_tool",
    "nyx_fastapi_paywall_dependency",
]
