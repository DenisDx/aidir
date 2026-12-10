"""Base Endpoint class. Subclasses implement specific API protocols."""
from __future__ import annotations

import asyncio
import hmac
from abc import ABC, abstractmethod
from datetime import datetime, timezone
import json
from typing import TYPE_CHECKING, Any, AsyncGenerator, Awaitable

from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from core import log
from core.task import STATUS_COMPLETED, STATUS_FAILED
from core.upstream_response import sse_data

if TYPE_CHECKING:
    from core.app import Core


class ClientDisconnectedResponse(Response):
    """Internal placeholder when no client remains to receive a response."""


class BaseEndpoint(ABC):
    """Abstract base for all endpoints."""

    id: str = ""
    api: str = ""

    def __init__(self, endpoint_cfg: dict | None = None) -> None:
        endpoint_cfg = endpoint_cfg if isinstance(endpoint_cfg, dict) else {}
        self.id = str(endpoint_cfg.get("id") or "")
        self._cfg = endpoint_cfg if isinstance(endpoint_cfg, dict) else {}
        self._core: "Core | None" = None
        # When true, every route of this endpoint needs a valid API token. The
        # default is false: an existing deployment keeps working, and the
        # operator turns the protection on where it is wanted.
        self._require_auth = bool(self._cfg.get("require_auth", False))

    def _attach_ingress_logging(self, app: Any) -> None:
        """Log every incoming HTTP request before endpoint processing."""
        @app.middleware("http")
        async def ingress_logging_middleware(request, call_next):
            log(
                "http",
                "info",
                f"Incoming request method={request.method} path={request.url.path}",
                self.id or None,
            )
            return await call_next(request)

    def _warn_deprecated_request_timeout(self, endpoint_cfg: dict) -> None:
        """Warn when deprecated endpoint-level request_timeout is still configured."""
        if not isinstance(endpoint_cfg, dict) or "request_timeout" not in endpoint_cfg:
            return
        log(
            "http",
            "warning",
            (
                f"Endpoint {self.id} uses deprecated config field endpoints.*.request_timeout; "
                "task lifetime is controlled by tasks.queue_timeout/tasks.run_timeout, "
                "and one upstream call is controlled by worker request_timeout"
            ),
            self.id or None,
        )

    @staticmethod
    def _extract_bearer_token(request: Request) -> str:
        """Extract the Bearer token from the Authorization header."""
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return ""
        return auth_header[7:].strip()

    @classmethod
    def _extract_incoming_token(cls, request: Request) -> str:
        """Return the x-api-key or the Bearer token supplied by a client."""
        api_key = str(request.headers.get("x-api-key") or "").strip()
        if api_key:
            return api_key
        return cls._extract_bearer_token(request)

    def _find_api_user_by_token(self, token: str) -> dict | None:
        """Find the API account whose token matches, comparing in constant time."""
        users_cfg = self._core.config.get("users", {}) if self._core else {}
        items = users_cfg.get("items") if isinstance(users_cfg, dict) else None

        # Backward compatibility for the legacy list format.
        if isinstance(users_cfg, list):
            items = users_cfg

        if not isinstance(items, list):
            return None

        for item in items:
            if not isinstance(item, dict):
                continue
            raw_token = item.get("token")
            if not isinstance(raw_token, str):
                continue
            if hmac.compare_digest(raw_token, token):
                return item
        return None

    def _authorize_request(self, request: Request) -> JSONResponse | None:
        """Return a 401 response when this endpoint requires a token and none is valid.

        The endpoints that carry the inference traffic have always accepted an
        anonymous request, and that stays the default. The introspection and the
        tool surfaces turn the requirement on explicitly.
        """
        if not self._require_auth:
            return None
        token = self._extract_incoming_token(request)
        if token and self._find_api_user_by_token(token) is not None:
            return None
        return JSONResponse(
            {"error": {"code": "UNAUTHORIZED", "message": "This endpoint requires a valid API token"}},
            status_code=401,
        )

    def _default_peer_auth_mode(self) -> str:
        """Return the configured default peer mode; unknown values fail closed."""
        core = getattr(self, "_core", None)
        raw = core.config.get("default_auth_mode", "endpoint") if core else "endpoint"
        tokens = str(raw or "endpoint").strip().lower().split()
        if "endpoint" in tokens:
            return "endpoint"
        if "disabled" in tokens:
            return "disabled"
        log(
            "http",
            "warning",
            f"Invalid default_auth_mode {raw!r}; using endpoint",
            self.id or None,
        )
        return "endpoint"

    def _peer_auth_mode(self, block: object, default: str = "disabled") -> str:
        """Return the publication mode of a peer block.

        An explicit `auth_mode` wins. Otherwise the root `default_auth_mode`
        applies. `disabled` publishes read-only state on a trusted network;
        `endpoint` requires the normal token.
        """
        config = block if isinstance(block, dict) else {}
        mode = str(config.get("auth_mode") or default).strip().lower()
        if mode in {"disabled", "endpoint"}:
            return mode
        log(
            "http",
            "warning",
            f"Invalid peer auth_mode {mode!r}; using {default}",
            self.id or None,
        )
        return default if default in {"disabled", "endpoint"} else "endpoint"

    @staticmethod
    def _normalize_utc(value: datetime | None) -> datetime | None:
        """Return a timezone-aware UTC datetime or None when unavailable."""
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _task_timeout_phase(self, task) -> tuple[str, float | None]:
        """Return the active timeout phase and seconds remaining for the task."""
        now = datetime.now(timezone.utc)
        started_at = self._normalize_utc(getattr(task, "started_at", None))
        if started_at is not None:
            try:
                limit = int(getattr(task, "run_timeout", 0) or 0)
            except (TypeError, ValueError):
                limit = 0
            if limit <= 0:
                return "run", None
            elapsed = max(0.0, (now - started_at).total_seconds())
            return "run", float(limit) - elapsed

        created_at = self._normalize_utc(getattr(task, "created_at", None))
        try:
            limit = int(getattr(task, "queue_timeout", 0) or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0 or created_at is None:
            return "queue", None
        elapsed = max(0.0, (now - created_at).total_seconds())
        return "queue", float(limit) - elapsed

    async def _wait_for_task_terminal(self, task) -> str | None:
        """Wait until task finishes, returning timeout phase when a phase deadline expires."""
        while not task._done_event.is_set():
            phase, remaining = self._task_timeout_phase(task)
            if remaining is not None and remaining <= 0:
                return phase

            wait_timeout = 1.0 if remaining is None else max(0.01, min(remaining, 1.0))
            try:
                await asyncio.wait_for(task._done_event.wait(), timeout=wait_timeout)
            except asyncio.TimeoutError:
                continue
        return None

    async def _response_until_disconnect(self, request: Request, task, response: Awaitable[Response]) -> Response:
        """Wait for an HTTP response or cancel its task when the client disconnects."""
        async def wait_for_disconnect() -> None:
            """Consume ASGI messages until the client disconnects."""
            while (await request.receive()).get("type") != "http.disconnect":
                pass

        response_waiter = asyncio.ensure_future(response)
        disconnect_waiter = asyncio.create_task(wait_for_disconnect())
        handed_off = False
        try:
            done, _ = await asyncio.wait(
                (response_waiter, disconnect_waiter), return_when=asyncio.FIRST_COMPLETED,
            )
            if disconnect_waiter in done:
                disconnect_waiter.result()
                if response_waiter.done() and not response_waiter.cancelled():
                    completed_response = response_waiter.result()
                    if isinstance(completed_response, StreamingResponse):
                        await completed_response.body_iterator.aclose()
                return ClientDisconnectedResponse(status_code=499)
            result = response_waiter.result()
            handed_off = True
            return result
        finally:
            for waiter in (response_waiter, disconnect_waiter):
                if not waiter.done():
                    waiter.cancel()
            await asyncio.gather(response_waiter, disconnect_waiter, return_exceptions=True)
            if not handed_off:
                await self._core.terminate_task(task.id)

    @staticmethod
    def _is_stream_terminal_event(
        protocol: str, chunk: bytes, finished_choices: set[int], expected_choices: int,
    ) -> bool:
        """Identify a protocol's successful final event without changing its bytes."""
        if protocol == "ollama":
            raw = chunk.strip()
        else:
            raw = sse_data(chunk)
            if raw is None:
                return False
            if protocol == "openai" and raw.strip() == b"[DONE]":
                return True
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return False
        if not isinstance(data, dict):
            return False
        if protocol == "ollama":
            return data.get("done") is True
        if protocol == "anthropic":
            delta = data.get("delta")
            return data.get("type") == "message_stop" or (
                data.get("type") == "message_delta"
                and isinstance(delta, dict)
                and delta.get("stop_reason") is not None
            )
        if protocol == "openai":
            choices = data.get("choices")
            if isinstance(choices, list):
                for choice in choices:
                    if not isinstance(choice, dict) or choice.get("finish_reason") is None:
                        continue
                    index = choice.get("index", 0)
                    if isinstance(index, int) and index >= 0:
                        finished_choices.add(index)
                return len(finished_choices) >= expected_choices
        return False

    async def _completion_safe_stream(
        self, task, stream: AsyncGenerator[bytes, None], protocol: str, expected_choices: int = 1,
    ) -> AsyncGenerator[bytes, None]:
        """Delay success events until task finalization while preserving disconnect cancellation."""
        finished_choices: set[int] = set()
        audit_log = getattr(self._core, "audit_log", None)
        audit_context = getattr(task, "_audit_client_context", None)
        spool = audit_log.open_body_spool() if audit_log is not None and isinstance(audit_context, dict) else None
        content_type = "application/x-ndjson" if protocol == "ollama" else "text/event-stream"
        try:
            async for chunk in stream:
                if self._is_stream_terminal_event(protocol, chunk, finished_choices, expected_choices):
                    if not task._done_event.is_set():
                        timeout_phase = await self._wait_for_task_terminal(task)
                        if timeout_phase is not None:
                            continue
                    error_terminator = (
                        protocol == "openai"
                        and sse_data(chunk) == b"[DONE]"
                        and task.status == STATUS_FAILED
                    )
                    if task.status != STATUS_COMPLETED and not error_terminator:
                        continue
                if spool is not None:
                    spool.write(chunk)
                yield chunk
        finally:
            try:
                await stream.aclose()
            finally:
                if spool is not None:
                    try:
                        event = audit_log.finalize_body_spool(
                            "client_response", spool, content_type=content_type,
                            task_id=task.id, request_id=audit_context["request_id"],
                            protocol=audit_context["protocol"], endpoint=audit_context["endpoint"],
                            worker_id=task.worker_id,
                            http={"status_code": 200, "content_type": content_type},
                            terminal_status=task.status,
                        )
                        queue = getattr(self._core, "queue", None)
                        reconcile = getattr(queue, "record_client_response_reconciliation", None)
                        if callable(reconcile):
                            reconcile(task, event["event_id"])
                    except Exception as exc:
                        log("audit", "error", f"Failed to audit {protocol} stream response task={task.id}: {exc}", self.id)

    async def _terminate_task_on_timeout(self, task) -> None:
        """Terminate a live task through Core when available, otherwise mark it canceled."""
        core = getattr(self, "_core", None)
        if core is not None:
            await core.terminate_task(task.id)
            return

        queue = getattr(core, "queue", None)
        if queue is not None:
            await queue.mark_canceled(task)

    async def _read_json_body(self, request: Any) -> tuple[Any, bytes]:
        """Read one JSON-object request body with its original bytes."""
        raw_body = await request.body()
        body = json.loads(raw_body)
        if not isinstance(body, dict):
            raise ValueError("Request body must be a JSON object")
        return body, raw_body

    def _audit_pre_task_rejection(
        self,
        request: Any,
        *,
        protocol: str,
        status_code: int,
        error_code: str,
        reason: str,
    ) -> None:
        """Record one compact rejection that occurred before task creation."""
        core = getattr(self, "_core", None)
        audit_log = getattr(core, "audit_log", None)
        if audit_log is None:
            return
        try:
            from core.error_logging import get_or_create_request_id

            audit_log.record_rejected_request(
                request_id=get_or_create_request_id(request),
                protocol=protocol,
                endpoint=request.url.path,
                http={"method": request.method, "status_code": status_code},
                error_code=error_code,
                reason=reason,
            )
        except Exception as exc:
            log("audit", "error", f"Failed to audit pre-task rejection: {exc}", self.id or None)

    def _audit_rejection_response(
        self,
        request: Any,
        protocol: str,
        response: Any,
        reason: str,
    ) -> None:
        """Record compact rejection metadata from a JSON error response."""
        error_code = "INVALID_REQUEST"
        try:
            response_body = json.loads(response.body)
            error = response_body.get("error") if isinstance(response_body, dict) else {}
            if isinstance(error, dict) and error.get("code"):
                error_code = str(error["code"])
        except Exception:
            pass
        self._audit_pre_task_rejection(
            request,
            protocol=protocol,
            status_code=int(getattr(response, "status_code", 400)),
            error_code=error_code,
            reason=reason,
        )

    @abstractmethod
    def create_app(self, core: "Core") -> Any:
        """Create and return a FastAPI app for this endpoint."""

    @abstractmethod
    async def initialize(self, core: "Core") -> None:
        """Called once at startup."""
