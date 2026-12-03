"""Base class for all MCP tools."""

from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, Type, Optional
from pydantic import BaseModel, ValidationError as PydanticValidationError
from exchangelib import Account
import asyncio
from datetime import datetime, timezone
from contextvars import ContextVar
from uuid import uuid4
import logging
import time

from ..ews_client import EWSClient
from ..exceptions import (
    AuthenticationError, ExchangeBusyError, ExchangeThrottledError, ToolExecutionError,
    ToolOutcomeUnknownError, ToolTimeoutError, ValidationError,
)
from ..exchange_errors import exchange_error
from ..ews_workers import check_tool_deadline, tool_deadline
from ..utils import format_error_response, redact_error_message, safe_json_dumps
from ..logging_system import get_logger
from ..middleware.circuit_breaker import get_circuit_breaker


class ToolRun:
    """State shared by a request and its Exchange worker."""

    def __init__(self):
        self.started = False
        self.partial_result: Callable[[], dict | None] | None = None


_tool_run: ContextVar[ToolRun | None] = ContextVar("tool_run", default=None)


def register_partial_result(snapshot: Callable[[], dict | None]) -> None:
    """Allow the request to read collected results while its worker is blocked."""
    run = _tool_run.get()
    if run is not None:
        run.partial_result = snapshot


class BaseTool(ABC):
    """Base class for all MCP tools with integrated logging."""

    # Most handlers use synchronous Exchange APIs throughout their coroutine.
    # Async orchestrators can opt out and submit their blocking calls directly.
    run_on_worker = True
    mutates = False

    def is_mutating(self, arguments: dict) -> bool:
        return self.mutates

    def __init__(self, ews_client: EWSClient):
        self.ews_client = ews_client
        self.logger = logging.getLogger(self.__class__.__name__)
        self.log_manager = get_logger()

    @abstractmethod
    def get_schema(self) -> Dict[str, Any]:
        """Return tool schema for MCP registration."""
        pass

    @abstractmethod
    async def execute(self, **kwargs) -> Dict[str, Any]:
        """Execute tool operation."""
        pass

    def validate_input(self, model: Type[BaseModel], **kwargs) -> BaseModel:
        """Validate input using Pydantic model. Returns human-readable errors."""
        try:
            return model(**kwargs)
        except PydanticValidationError as e:
            # Simplify Pydantic errors to single actionable lines
            errors = e.errors()
            messages = []
            for err in errors[:3]:  # Max 3 errors to keep it short
                field = ".".join(str(loc) for loc in err["loc"])
                msg = err["msg"]
                if "Value error, " in msg:
                    msg = msg.replace("Value error, ", "")
                messages.append(f"{field}: {msg}")
            short_msg = "; ".join(messages)
            raise ValidationError(short_msg)

    def get_account(self, target_mailbox: Optional[str] = None) -> Account:
        """Get Exchange account for operations."""
        return self.ews_client.get_account(target_mailbox)

    def get_mailbox_info(self, target_mailbox: Optional[str] = None) -> str:
        """Get mailbox identifier for response."""
        if target_mailbox and target_mailbox.lower() != self.ews_client.config.ews_email.lower():
            return target_mailbox
        return self.ews_client.config.ews_email

    def get_memory_store(self):
        """Return the persistent memory store for the primary authenticated mailbox.

        Agentic features (commitments, approvals, rules, voice profile, OOF
        policy) are intentionally stored against the *primary* mailbox, not
        the impersonated ``target_mailbox``. The primary mailbox is the
        operator whose server is running; per-target state would either leak
        across service-account boundaries or require a per-target-mailbox DB
        each call, which we don't want yet.
        """
        from ..memory import MemoryStore
        return MemoryStore.for_mailbox(self.ews_client.config.ews_email)

    async def safe_execute(self, **kwargs) -> Dict[str, Any]:
        result, _ = await self.safe_execute_serialized(kwargs)
        return result

    async def safe_execute_serialized(self, arguments, serialize=safe_json_dumps):
        """Return the tool result and its wire payload, serialized once off the event loop."""
        result, metrics = await self._execute_timed(arguments)
        payload = await asyncio.to_thread(serialize, result)
        metrics["response_bytes"] = len(payload.encode("utf-8") if isinstance(payload, str) else payload)
        self._log_execution(metrics, result)
        return result, payload

    async def _execute_timed(self, arguments):
        """Execute under one deadline and log metadata for every outcome."""
        start = time.monotonic()
        started_at = datetime.now(timezone.utc).isoformat()
        cb = get_circuit_breaker()
        run = ToolRun()
        mutates = self.is_mutating(arguments)
        failure = None
        try:
            cb.check()
        except ToolExecutionError as error:
            failure = error
            result = format_error_response(error)
            outcome = "circuit_open"
        else:
            deadline = min(
                tool_deadline.get() or float("inf"),
                start + self.ews_client.config.ews_tool_deadline_seconds,
            )
            deadline_token = tool_deadline.set(deadline)
            run_token = _tool_run.set(run)

            async def execute():
                check_tool_deadline()
                run.started = True
                return await self.execute(**arguments)

            try:
                timeout = asyncio.timeout(max(0, deadline - time.monotonic()))
                try:
                    async with timeout:
                        if self.run_on_worker:
                            result = await self.ews_client.workers.run_tool(execute)
                        else:
                            result = await execute()
                        if not mutates:
                            check_tool_deadline()
                except TimeoutError as error:
                    if timeout.expired():
                        raise ToolTimeoutError() from error
                    raise
            except asyncio.CancelledError:
                self._log_execution(self._execution_metrics(start, started_at, "cancelled"), None)
                raise
            except Exception as error:
                failure = exchange_error(error) or error
                result = None
                if isinstance(failure, ToolTimeoutError) and run.partial_result is not None:
                    result = run.partial_result()
                if result is not None:
                    failure = None
                    outcome = "success"
                    cb.record_success()
                else:
                    if isinstance(failure, ToolTimeoutError) and mutates and run.started:
                        failure = ToolOutcomeUnknownError()
                    outcome = self._failure_status(failure, cb)
                    result = format_error_response(failure)
                    if isinstance(failure, ExchangeThrottledError) and failure.retry_after_seconds is not None:
                        result["retry_after_seconds"] = failure.retry_after_seconds
            else:
                outcome = "success"
                cb.record_success()
            finally:
                _tool_run.reset(run_token)
                tool_deadline.reset(deadline_token)
        metrics = self._execution_metrics(start, started_at, outcome)
        if failure is not None:
            metrics["error_type"] = type(failure).__name__
            metrics["error_message"] = redact_error_message(str(failure))
        return result, metrics

    @staticmethod
    def _failure_status(failure, cb):
        if isinstance(failure, (ToolTimeoutError, ToolOutcomeUnknownError)):
            return "timeout"
        if isinstance(failure, ExchangeBusyError):
            return "busy"
        if isinstance(failure, ExchangeThrottledError):
            return "throttled"
        if isinstance(failure, AuthenticationError):
            return "authentication_failed"
        if isinstance(failure, ValidationError):
            return "validation_error"
        if not isinstance(failure, ToolExecutionError) or any(
            word in str(failure).lower()
            for word in ("connect", "timeout", "unavailable", "transport")
        ):
            cb.record_failure()
        return "failed"

    @staticmethod
    def _execution_metrics(start, started_at, outcome):
        return {
            "started_at": started_at,
            "duration_ms": int((time.monotonic() - start) * 1000),
            "status": outcome,
            "response_bytes": 0,
        }

    def _log_execution(self, metrics, result):
        tool_name = self.get_schema()["name"]
        module_name = self.__class__.__module__.split(".")[-1]
        context = {"tool": tool_name, "request_id": uuid4().hex}
        outcome = metrics["status"]
        if result is not None and "error_type" in result:
            metrics.setdefault("error_type", result["error_type"])
        self.log_manager.log_activity(
            level="INFO" if outcome == "success" else "ERROR",
            module=module_name,
            action=f"{tool_name.upper()}_{'SUCCESS' if outcome == 'success' else 'ERROR'}",
            data={},
            result=metrics,
            context=context,
        )
        self.log_manager.log_performance(metric="api_call", **context, **metrics)
        if self.ews_client.config.enable_audit_log:
            self.log_manager.log_audit(
                user=self.ews_client.config.ews_email,
                action=tool_name,
                resource=f"{tool_name}_operation",
                result=outcome,
                details={"request_id": context["request_id"], "duration_ms": metrics["duration_ms"]},
            )
