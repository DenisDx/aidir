"""Response fidelity regressions for native protocols, conversion, and internal tools."""
from __future__ import annotations

import gzip
import asyncio
import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from core.context import Context
from core.app import Core
from core.endpoints.endpoint_anthropic import Endpoint_anthropic
from core.endpoints.endpoint_ollama import Endpoint_ollama
from core.endpoints.endpoint_openaix import Endpoint_openaix
from core.queue_manager import QueueManager
from core.scheduler import Scheduler
from core.task import STATUS_CANCELED, STATUS_COMPLETED, STATUS_FAILED, STATUS_QUEUED, STATUS_RUNNING, Task
from core.task_store import TaskStore
from test_task_store import FakeRedis
from test_scheduler_queue_bypass import _Queue
from core.task_types.task_agent import Task_agent
from core.upstream_response import UpstreamChunk, capture_response, original_payload, original_response
from core.worker import WorkerResult
from workers.agent.call_llama_cpp.app import CallLlamaCppWorker
from workers.agent.call_ollama.app import CallOllamaWorker
from workers.agent.openaix.app import OpenAIxWorker


class _FragmentedStream(httpx.AsyncByteStream):
    """Return arbitrary byte fragments, including split UTF-8 and SSE delimiters."""

    def __init__(self, body: bytes) -> None:
        """Store the exact executor stream."""
        self.body = body

    async def __aiter__(self):
        """Yield small fragments that must not alter the client-visible stream."""
        for offset in range(0, len(self.body), 7):
            yield self.body[offset:offset + 7]


class _StreamRaceQueue(_Queue):
    """Track real scheduler transitions while allowing deterministic stream races."""

    def __init__(self, task: Task_agent) -> None:
        """Store the queued task and signal endpoint cleanup."""
        super().__init__([task])
        self.deleted = asyncio.Event()
        self.persisting = asyncio.Event()
        self.allow_persist = asyncio.Event()
        self.allow_persist.set()

    async def mark_running(self, task_id: str, worker_id: str) -> None:
        """Record the start of the selected task."""
        task = self._tasks[task_id]
        task.status = STATUS_RUNNING
        task.started_at = datetime.now(timezone.utc)
        task.worker_id = worker_id

    async def mark_completed(self, task: Task_agent) -> None:
        """Signal successful execution to the endpoint."""
        task.status = STATUS_COMPLETED
        self.persisting.set()
        await self.allow_persist.wait()
        task._done_event.set()
        await task._chunk_queue.put(None)

    async def mark_failed(self, task: Task_agent, error: dict) -> None:
        """Signal a worker failure to the endpoint."""
        task.status = STATUS_FAILED
        task.error = error
        task._done_event.set()
        await task._chunk_queue.put(None)

    async def mark_canceled(self, task: Task_agent) -> None:
        """Signal cancellation to the endpoint."""
        task.status = STATUS_CANCELED
        task._done_event.set()
        await task._chunk_queue.put(None)

    async def delete_task(self, task_id: str) -> None:
        """Record cleanup without deleting the test task."""
        self.deleted.set()


class _StreamRaceWorker:
    """Emit supplied chunks and pause before returning the final worker result."""

    id = "openaix"
    task_type = "agent"
    enabled = True

    def __init__(self, chunks: list[dict], *, fail: bool = False) -> None:
        """Store chunks and the chosen post-stream worker outcome."""
        self.chunks = chunks
        self.fail = fail
        self.emitted = asyncio.Event()
        self.finish = asyncio.Event()

    async def execute(self, task: Task_agent, emit_chunk=None) -> WorkerResult:
        """Emit chunks, then wait for the test to permit finalization."""
        for chunk in self.chunks:
            await emit_chunk(chunk)
        self.emitted.set()
        await self.finish.wait()
        if self.fail:
            return WorkerResult(ok=False, error={"code": "UPSTREAM_ERROR", "message": "late failure"})
        return WorkerResult(ok=True, data={})


class ResponseTransparencyTests(unittest.IsolatedAsyncioTestCase):
    """Verify executor response fidelity rather than a subset of copied fields."""

    def setUp(self) -> None:
        """Create rich executor responses and isolated endpoint cleanup."""
        self.openai = {
            "id": "executor-completion",
            "object": "chat.completion",
            "created": 123456,
            "model": "real-model",
            "system_fingerprint": "executor-fingerprint",
            "choices": [
                {"index": 0, "finish_reason": "length", "logprobs": {"content": []}, "message": {
                    "role": "assistant", "content": "", "reasoning_content": "model reasoning",
                    "reasoning_details": [{"text": "detail"}], "refusal": None, "vendor_message": {"a": 1},
                }},
                {"index": 1, "finish_reason": "stop", "message": {"role": "assistant", "content": "alternative"}},
            ],
            "usage": {"prompt_tokens": 7, "completion_tokens": 9, "total_tokens": 16, "completion_tokens_details": {"reasoning_tokens": 5}},
            "vendor_response": {"enabled": True},
        }
        self.ollama = {
            "model": "real-model", "created_at": "2026-10-03T16:00:00Z",
            "message": {"role": "assistant", "content": "", "thinking": "model reasoning", "vendor_message": {"a": 1}},
            "done": True, "done_reason": "length", "total_duration": 456,
            "prompt_eval_count": 7, "eval_count": 9, "vendor_response": {"enabled": True},
        }
        self.core = SimpleNamespace(delete_task=AsyncMock())

    async def _race_stream(
        self, protocol: str, chunks: list[dict], *, fail: bool = False, request_body: dict | None = None,
    ):
        """Start the real scheduler and endpoint around a controlled worker."""
        task = Task_agent(payload={"model": "model"}, stream=True)
        queue = _StreamRaceQueue(task)
        worker = _StreamRaceWorker(chunks, fail=fail)
        scheduler = Scheduler(queue, {worker.id: worker})
        core = SimpleNamespace(queue=queue, scheduler=scheduler, audit_log=None)

        async def delete_task(task_id: str) -> None:
            """Use the production disconnect cleanup path."""
            await Core.delete_task(core, task_id)

        core.delete_task = delete_task
        endpoint = Endpoint_anthropic({"id": "test"}) if protocol == "anthropic" else Endpoint_openaix({"id": "test"})
        endpoint._core = core
        service = asyncio.create_task(scheduler.run())
        self.addAsyncCleanup(self._stop_race, scheduler, service, worker)
        await asyncio.wait_for(worker.emitted.wait(), 1)
        if protocol == "anthropic":
            response = await endpoint._messages_streaming_response(task, {})
        elif protocol == "ollama":
            response = await endpoint._streaming_response(task)
        else:
            response = await endpoint._openai_streaming_response(task, request_body or {})
        return task, queue, worker, scheduler, response.body_iterator

    async def _stop_race(self, scheduler: Scheduler, service: asyncio.Task, worker: _StreamRaceWorker) -> None:
        """Unblock the test worker and stop its scheduler."""
        worker.finish.set()
        await scheduler.wait_for_active_tasks(timeout=1)
        scheduler.stop()
        await service

    async def test_final_stream_events_wait_for_scheduler_completion(self) -> None:
        """Closing immediately after a protocol's final marker cannot cancel a completed task."""
        events = [
            ("openai", UpstreamChunk({}, protocol="openai", raw=b'data: {"choices":[{"finish_reason":"stop"}]}\n\n', content_type="text/event-stream", original={"choices": [{"finish_reason": "stop"}]})),
            ("openai", UpstreamChunk({}, protocol="openai", raw=b"data: [DONE]\n\n", content_type="text/event-stream", original=None)),
            ("ollama", UpstreamChunk({"done": True}, protocol="ollama", raw=b'{"done":true}\n', content_type="application/x-ndjson", original={"done": True})),
            ("anthropic", UpstreamChunk({"done": True}, protocol="anthropic", raw=b'event: message_stop\ndata: {"type":"message_stop"}\n\n', content_type="text/event-stream", original={"type": "message_stop"})),
            ("anthropic", UpstreamChunk({}, protocol="anthropic", raw=b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n', content_type="text/event-stream", original={"type": "message_delta", "delta": {"stop_reason": "end_turn"}})),
            ("openai", {"message": {"content": "answer"}, "done": True, "done_reason": "stop"}),
            ("ollama", {"message": {"content": "answer"}, "done": True, "done_reason": "stop"}),
        ]
        for protocol, event in events:
            with self.subTest(protocol=protocol, event=event):
                task, queue, worker, scheduler, stream = await self._race_stream(protocol, [event])
                terminal = asyncio.create_task(anext(stream))
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(terminal), 0.03)
                self.assertEqual(task.status, STATUS_RUNNING)
                worker.finish.set()
                chunk = await asyncio.wait_for(terminal, 1)
                self.assertTrue(chunk)
                if isinstance(event, UpstreamChunk):
                    self.assertEqual(chunk, event.raw)
                self.assertEqual(task.status, STATUS_COMPLETED)
                await stream.aclose()
                await asyncio.wait_for(queue.deleted.wait(), 1)
                self.assertTrue(await scheduler.wait_for_active_tasks(timeout=1))
                self.assertEqual(task.status, STATUS_COMPLETED)

    async def test_synthesized_anthropic_stop_waits_for_completion(self) -> None:
        """A converted final chunk may stream content, but not its stop reason early."""
        task, queue, worker, scheduler, stream = await self._race_stream(
            "anthropic", [{"message": {"content": "answer"}, "done": True, "done_reason": "stop"}],
        )
        events = []
        pending = None
        while pending is None:
            next_event = asyncio.create_task(anext(stream))
            try:
                events.append(await asyncio.wait_for(asyncio.shield(next_event), 0.03))
            except asyncio.TimeoutError:
                pending = next_event
        self.assertTrue(any(b"answer" in event for event in events))
        self.assertFalse(any(b"message_delta" in event for event in events))
        self.assertEqual(task.status, STATUS_RUNNING)
        worker.finish.set()
        self.assertIn(b"message_delta", await asyncio.wait_for(pending, 1))
        await stream.aclose()
        await asyncio.wait_for(queue.deleted.wait(), 1)
        self.assertTrue(await scheduler.wait_for_active_tasks(timeout=1))
        self.assertEqual(task.status, STATUS_COMPLETED)

    async def test_disconnect_before_stream_terminal_still_cancels_worker(self) -> None:
        """Closing before completion still releases a genuinely abandoned request."""
        progress = UpstreamChunk(
            {}, protocol="openai", raw=b'data: {"choices":[{"delta":{"content":"x"},"finish_reason":null}]}\n\n',
            content_type="text/event-stream", original={"choices": [{"finish_reason": None}]},
        )
        task, queue, worker, scheduler, stream = await self._race_stream("openai", [progress])
        self.assertIn(b'"content":"x"', await asyncio.wait_for(anext(stream), 1))
        await stream.aclose()
        await asyncio.wait_for(queue.deleted.wait(), 1)
        self.assertTrue(await scheduler.wait_for_active_tasks(timeout=1))
        self.assertEqual(task.status, STATUS_CANCELED)

    async def test_asgi_disconnect_before_first_response_cancels_running_task(self) -> None:
        """Real HTTP middleware observes disconnects while handlers await output."""
        cases = (
            (Endpoint_ollama, "/api/chat", "ollama"),
            (Endpoint_openaix, "/api/chat", "ollama"),
            (Endpoint_openaix, "/v1/chat/completions", "openai"),
            (Endpoint_anthropic, "/v1/messages", "anthropic"),
            (Endpoint_openaix, "/v1/embeddings", "embedding"),
            (Endpoint_openaix, "/api/embed", "embedding"),
        )
        for endpoint_type, path, protocol in cases:
            for streaming in (False, True):
                if protocol == "embedding" and streaming:
                    continue
                with self.subTest(path=path, endpoint=endpoint_type.__name__, streaming=streaming):
                    task = Task_agent(payload={"model": "model"}, stream=streaming, external=True)
                    task.config = {"route": {"resolved_provider": "p", "resolved_model": "model"}}
                    queue = _StreamRaceQueue(task)
                    worker = _StreamRaceWorker([])
                    scheduler = Scheduler(queue, {worker.id: worker})
                    config = SimpleNamespace(get=lambda key, default=None: default)
                    core = SimpleNamespace(queue=queue, scheduler=scheduler, audit_log=None, config=config, workers={})
                    core.on_task_added = AsyncMock()

                    async def terminate_task(task_id: str):
                        """Exercise the actual production cancellation path."""
                        return await Core.terminate_task(core, task_id)

                    core.terminate_task = terminate_task
                    core.delete_task = AsyncMock()
                    endpoint = endpoint_type({"id": "test"})
                    endpoint._build_task_for_payload_async = AsyncMock(return_value=task)
                    endpoint._find_provider_model_cfg = lambda *args: None
                    app = endpoint.create_app(core)
                    service = asyncio.create_task(scheduler.run())
                    self.addAsyncCleanup(self._stop_race, scheduler, service, worker)
                    await asyncio.wait_for(worker.emitted.wait(), 1)

                    body = {"model": "model", "messages": [{"role": "user", "content": "hi"}], "stream": streaming}
                    if protocol == "anthropic":
                        body["max_tokens"] = 16
                    if protocol == "embedding":
                        body = {"model": "model", "input": "hello"}
                    incoming = asyncio.Queue()
                    await incoming.put({"type": "http.request", "body": json.dumps(body).encode(), "more_body": False})
                    sent = []

                    async def send(message):
                        """Capture messages returned to the ASGI server."""
                        sent.append(message)

                    scope = {
                        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                        "http_version": "1.1", "method": "POST", "scheme": "http",
                        "path": path, "raw_path": path.encode(), "query_string": b"",
                        "headers": [(b"content-type", b"application/json")],
                        "client": ("127.0.0.1", 1), "server": ("localhost", 80),
                    }
                    request = asyncio.create_task(app(scope, incoming.get, send))
                    for _ in range(100):
                        if core.on_task_added.await_count:
                            break
                        await asyncio.sleep(0.01)
                    self.assertEqual(core.on_task_added.await_count, 1)
                    self.assertFalse(sent)
                    await incoming.put({"type": "http.disconnect"})
                    await asyncio.wait_for(request, 2)
                    self.assertTrue(await scheduler.wait_for_active_tasks(timeout=1))
                    self.assertEqual(task.status, STATUS_CANCELED)

    async def test_disconnect_while_queued_cancels_task(self) -> None:
        """A disconnected client cannot leave a waiting task in the queue."""
        from fastapi import Request

        task = Task_agent(payload={"model": "model"}, stream=True, external=True)
        task.status = STATUS_QUEUED
        queue = _StreamRaceQueue(task)
        core = SimpleNamespace(queue=queue, scheduler=None)

        async def terminate_task(task_id: str):
            """Use production queued-task cancellation."""
            return await Core.terminate_task(core, task_id)

        core.terminate_task = terminate_task
        endpoint = Endpoint_openaix({"id": "test"})
        endpoint._core = core
        incoming = asyncio.Queue()
        request = Request({"type": "http", "method": "POST", "path": "/"}, incoming.get)
        response = asyncio.create_task(
            endpoint._response_until_disconnect(request, task, endpoint._openai_streaming_response(task, {}))
        )
        await incoming.put({"type": "http.disconnect"})
        self.assertEqual((await asyncio.wait_for(response, 1)).status_code, 499)
        self.assertEqual(task.status, STATUS_CANCELED)
        self.assertTrue(queue.deleted.is_set())

    async def test_multiple_choices_continue_streaming_until_all_are_finished(self) -> None:
        """One finished choice must not hold back the remaining choice's deltas."""
        def chunk(data: dict) -> UpstreamChunk:
            """Encode one native OpenAI SSE event."""
            return UpstreamChunk(
                {}, protocol="openai", raw=b"data: " + json.dumps(data).encode() + b"\n\n",
                content_type="text/event-stream", original=data,
            )

        first = chunk({"choices": [{"index": 0, "finish_reason": "stop"}]})
        progress = chunk({"choices": [{"index": 1, "delta": {"content": "next"}, "finish_reason": None}]})
        last = chunk({"choices": [{"index": 1, "finish_reason": "stop"}]})
        task, queue, worker, scheduler, stream = await self._race_stream(
            "openai", [first, progress, last], request_body={"n": 2},
        )
        self.assertEqual(await asyncio.wait_for(anext(stream), 1), first.raw)
        self.assertEqual(await asyncio.wait_for(anext(stream), 1), progress.raw)
        pending = asyncio.create_task(anext(stream))
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(pending), 0.03)
        worker.finish.set()
        self.assertEqual(await asyncio.wait_for(pending, 1), last.raw)
        await stream.aclose()
        await asyncio.wait_for(queue.deleted.wait(), 1)
        self.assertEqual(task.status, STATUS_COMPLETED)

    async def test_disconnect_while_final_event_waits_still_cancels_worker(self) -> None:
        """A terminal event not yet delivered does not protect an abandoned task."""
        final = UpstreamChunk(
            {}, protocol="openai", raw=b"data: [DONE]\n\n",
            content_type="text/event-stream", original=None,
        )
        task, queue, worker, scheduler, stream = await self._race_stream("openai", [final])
        pending = asyncio.create_task(anext(stream))
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(pending), 0.03)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        await asyncio.wait_for(queue.deleted.wait(), 1)
        self.assertTrue(await scheduler.wait_for_active_tasks(timeout=1))
        self.assertEqual(task.status, STATUS_CANCELED)

    async def test_final_event_waits_for_terminal_persistence(self) -> None:
        """Do not publish success merely because status changed before its terminal write."""
        final = UpstreamChunk(
            {}, protocol="openai", raw=b"data: [DONE]\n\n",
            content_type="text/event-stream", original=None,
        )
        task, queue, worker, scheduler, stream = await self._race_stream("openai", [final])
        queue.allow_persist.clear()
        worker.finish.set()
        await asyncio.wait_for(queue.persisting.wait(), 1)
        pending = asyncio.create_task(anext(stream))
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(pending), 0.03)
        queue.allow_persist.set()
        self.assertEqual(await asyncio.wait_for(pending, 1), final.raw)
        await stream.aclose()
        await asyncio.wait_for(queue.deleted.wait(), 1)
        self.assertTrue(await scheduler.wait_for_active_tasks(timeout=1))
        self.assertEqual(task.status, STATUS_COMPLETED)

    async def test_late_worker_failure_is_not_sent_as_success(self) -> None:
        """Suppress an early success event if the worker instead finishes with an error."""
        final = UpstreamChunk(
            {}, protocol="openai", raw=b'data: {"choices":[{"finish_reason":"stop"}]}\n\n',
            content_type="text/event-stream", original={"choices": [{"finish_reason": "stop"}]},
        )
        task, queue, worker, scheduler, stream = await self._race_stream("openai", [final], fail=True)
        worker.finish.set()
        chunks = [chunk async for chunk in stream]
        self.assertEqual(task.status, STATUS_FAILED)
        self.assertNotIn(final.raw, chunks)
        self.assertTrue(any(b"late failure" in chunk for chunk in chunks))

    @staticmethod
    def complete(task: Task_agent, result: WorkerResult) -> None:
        """Transfer worker data and transport to a completed endpoint task."""
        task.result = result.data
        task.upstream_response = result.upstream_response
        task.status = STATUS_COMPLETED
        task._done_event.set()
        task._chunk_queue.put_nowait(None)

    async def sync_result(self, worker, payload: dict) -> tuple[Task_agent, WorkerResult, bytes]:
        """Execute a worker against a deterministic JSON executor without a network."""
        body = b" \n" + json.dumps(payload, ensure_ascii=False, indent=2).encode() + b"\n"
        content_type = "application/json; charset=utf-8"

        async def respond(request: httpx.Request) -> httpx.Response:
            """Return the original executor JSON bytes."""
            return httpx.Response(200, content=body, headers={"content-type": content_type})

        task = Task_agent(payload={"model": "alias", "messages": []})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            result = await worker._forward_sync(client, "http://executor/chat", {}, task=task)
        self.assertTrue(result.ok)
        self.complete(task, result)
        return task, result, body

    async def test_native_sync_bodies_match_exactly_and_survive_persistence(self) -> None:
        """Preserve complete native response bytes, reasoning, choices, and content type."""
        for worker, payload, protocol in (
            (CallLlamaCppWorker(), self.openai, "openai"),
            (CallOllamaWorker(), self.ollama, "ollama"),
            (OpenAIxWorker(), self.ollama, "ollama"),
        ):
            with self.subTest(worker=type(worker).__name__):
                task, result, body = await self.sync_result(worker, payload)
                endpoint = Endpoint_openaix({"id": "test"})
                endpoint._core = self.core
                response = await endpoint._openai_sync_response(task, {}) if protocol == "openai" else await endpoint._sync_response(task)
                self.assertEqual(response.body, body)
                self.assertEqual(response.headers["content-type"], "application/json; charset=utf-8")
                restored = Task.from_redis_hash(task.to_redis_hash())
                self.assertEqual(original_response(restored.upstream_response, protocol).body, body)
                self.assertEqual(result.upstream_response, restored.upstream_response)

    async def test_native_streams_match_exactly_with_fragmentation(self) -> None:
        """Keep SSE/NDJSON bytes, all fields, controls, Unicode, and one original terminator."""
        event = {**self.openai, "object": "chat.completion.chunk", "choices": [
            {"index": 0, "delta": {"content": None, "reasoning_content": "caf\u00e9", "vendor_delta": 12}, "finish_reason": None},
            {"index": 1, "delta": {"content": "second"}, "finish_reason": "length"},
        ]}
        sse = b": keepalive\r\n\r\nevent: chunk\r\nid: executor-event\r\n"
        sse += b"".join(b"data: " + line.encode() + b"\r\n" for line in json.dumps(event, ensure_ascii=False, indent=2).splitlines())
        sse += b"\r\ndata: {\"choices\":[],\"usage\":{\"completion_tokens_details\":{\"reasoning_tokens\":5}}}\r\n\r\ndata: [DONE]\r\n\r\n: final comment\r\n\r\n"
        ndjson = b"\r\n" + json.dumps(self.ollama, ensure_ascii=False, separators=(", ", ": ")).encode() + b"\r\n"
        for worker, body, protocol in (
            (CallLlamaCppWorker(), sse, "openai"),
            (CallOllamaWorker(), ndjson, "ollama"),
            (OpenAIxWorker(), ndjson, "ollama"),
        ):
            with self.subTest(worker=type(worker).__name__):
                content_type = "text/event-stream; charset=utf-8" if protocol == "openai" else "application/x-ndjson; charset=utf-8"

                async def respond(request: httpx.Request) -> httpx.Response:
                    """Return an unread, fragmented executor stream."""
                    return httpx.Response(200, stream=_FragmentedStream(body), headers={"content-type": content_type})

                task = Task_agent(payload={"model": "alias"}, stream=True)

                async def emit(chunk: dict) -> None:
                    """Push worker output through the ordinary endpoint queue."""
                    await task._chunk_queue.put(chunk)

                async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                    result = await worker._forward_stream(client, "http://executor/chat", {}, emit_chunk=emit, task=task)
                self.assertTrue(result.ok)
                self.complete(task, result)
                endpoint = Endpoint_openaix({"id": "test"})
                endpoint._core = self.core
                response = await endpoint._openai_streaming_response(task, {}) if protocol == "openai" else await endpoint._streaming_response(task)
                output = b"".join([chunk async for chunk in response.body_iterator])
                self.assertEqual(output, body)
                self.assertEqual(response.headers["content-type"], content_type)

    async def test_cross_protocol_sync_keeps_reasoning_and_extra_fields(self) -> None:
        """Translate envelopes without substituting reasoning for an empty answer."""
        endpoint = Endpoint_openaix({"id": "test"})
        endpoint._core = self.core
        task, _, _ = await self.sync_result(CallOllamaWorker(), self.ollama)
        converted = json.loads((await endpoint._openai_sync_response(task, {})).body)
        self.assertEqual(converted["choices"][0]["message"]["content"], "")
        self.assertEqual(converted["choices"][0]["message"]["reasoning_content"], "model reasoning")
        self.assertEqual(converted["choices"][0]["message"]["vendor_message"], {"a": 1})
        self.assertEqual(converted["choices"][0]["finish_reason"], "length")
        self.assertEqual(converted["vendor_response"], {"enabled": True})
        self.assertNotIn("total_duration", converted)
        self.assertNotIn("prompt_eval_count", converted)
        self.assertEqual(converted["usage"]["prompt_tokens"], 7)
        self.assertEqual(converted["usage"]["completion_tokens"], 9)
        self.assertEqual(converted["usage"]["total_tokens"], 16)
        task, _, _ = await self.sync_result(CallLlamaCppWorker(), self.openai)
        converted = json.loads((await endpoint._sync_response(task)).body)
        self.assertEqual(converted["message"]["content"], "")
        self.assertEqual(converted["message"]["thinking"], "model reasoning")
        self.assertEqual(converted["message"]["reasoning_details"], [{"text": "detail"}])
        self.assertEqual(converted["choices"], self.openai["choices"])
        self.assertEqual(converted["usage"], self.openai["usage"])
        self.assertEqual(converted["system_fingerprint"], "executor-fingerprint")

    async def test_cross_protocol_stream_keeps_reasoning_and_finish_reason(self) -> None:
        """Convert original Ollama stream payload, not its legacy normalized content."""
        body = json.dumps(self.ollama).encode() + b"\n"

        async def respond(request: httpx.Request) -> httpx.Response:
            """Return one Ollama event containing reasoning and an empty answer."""
            return httpx.Response(200, stream=_FragmentedStream(body))

        task = Task_agent(payload={}, stream=True)
        worker = CallOllamaWorker()

        async def emit(chunk: dict) -> None:
            """Queue executor chunks for OpenAI conversion."""
            await task._chunk_queue.put(chunk)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            result = await worker._forward_stream(client, "http://executor/chat", {}, emit_chunk=emit, task=task)
        self.complete(task, result)
        endpoint = Endpoint_openaix({"id": "test"})
        endpoint._core = self.core
        response = await endpoint._openai_streaming_response(task, {})
        chunks = [chunk async for chunk in response.body_iterator]
        converted = json.loads(chunks[0].decode().removeprefix("data: "))
        self.assertEqual(converted["choices"][0]["delta"]["content"], "")
        self.assertEqual(converted["choices"][0]["delta"]["reasoning_content"], "model reasoning")
        self.assertEqual(converted["choices"][0]["finish_reason"], "length")
        self.assertEqual(converted["vendor_response"], {"enabled": True})
        self.assertNotIn("total_duration", converted)
        self.assertNotIn("prompt_eval_count", converted)
        self.assertEqual(converted["usage"]["prompt_tokens"], 7)
        self.assertEqual(converted["usage"]["completion_tokens"], 9)
        self.assertEqual(chunks[-1], b"data: [DONE]\n\n")

    async def test_openai_stream_to_ollama_keeps_reasoning_and_extensions(self) -> None:
        """Convert OpenAI deltas without emitting SSE controls as empty Ollama messages."""
        payload = {**self.openai, "choices": [
            {"index": 0, "delta": {"role": "assistant", "content": "", "reasoning": "trace", "vendor_delta": 12}, "finish_reason": "length"},
        ]}
        body = b": keepalive\n\ndata: " + json.dumps(payload).encode() + b"\n\ndata: [DONE]\n\n"

        async def respond(request: httpx.Request) -> httpx.Response:
            """Return OpenAI reasoning and control events."""
            return httpx.Response(200, stream=_FragmentedStream(body))

        task = Task_agent(payload={}, stream=True)

        async def emit(chunk: dict) -> None:
            """Queue executor deltas and transport controls."""
            await task._chunk_queue.put(chunk)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            result = await CallLlamaCppWorker()._forward_stream(client, "http://executor/chat", {}, emit, task=task)
        self.complete(task, result)
        endpoint = Endpoint_openaix({"id": "test"})
        endpoint._core = self.core
        response = await endpoint._streaming_response(task)
        chunks = [chunk async for chunk in response.body_iterator]
        self.assertEqual(len(chunks), 1)
        converted = json.loads(chunks[0])
        self.assertEqual(converted["message"]["content"], "")
        self.assertEqual(converted["message"]["thinking"], "trace")
        self.assertEqual(converted["message"]["vendor_delta"], 12)
        self.assertEqual(converted["done_reason"], "length")
        self.assertEqual(converted["usage"], self.openai["usage"])
        self.assertEqual(converted["choices"], payload["choices"])

    async def test_compressed_native_streams_preserve_decoded_events(self) -> None:
        """Handle HTTP compression without treating compressed bytes as JSON/SSE text."""
        for protocol, worker, payload in (
            ("openai", CallLlamaCppWorker(), self.openai),
            ("ollama", CallOllamaWorker(), self.ollama),
        ):
            body = b"data: " + json.dumps(payload).encode() + b"\n\ndata: [DONE]\n\n" if protocol == "openai" else json.dumps(payload).encode() + b"\n"

            async def respond(request: httpx.Request) -> httpx.Response:
                """Return a gzip-encoded executor stream."""
                return httpx.Response(200, stream=_FragmentedStream(gzip.compress(body)), headers={"content-encoding": "gzip"})

            emitted = []

            async def emit(chunk: dict) -> None:
                """Capture original decoded stream transport."""
                emitted.append(chunk.raw)

            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                result = await worker._forward_stream(client, "http://executor/chat", {}, emit_chunk=emit, task=Task_agent(payload={}, stream=True))
            self.assertTrue(result.ok)
            self.assertEqual(b"".join(emitted), body)

    async def test_invalid_sse_event_is_an_explicit_failure(self) -> None:
        """Reject malformed or non-object executor events rather than dropping them."""
        for body in (b"data: {broken}\n\n", b"data: []\n\n"):
            with self.subTest(body=body):
                async def respond(request: httpx.Request) -> httpx.Response:
                    """Return an invalid executor chat event."""
                    return httpx.Response(200, stream=_FragmentedStream(body))

                async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                    result = await CallLlamaCppWorker()._forward_stream(client, "http://executor/chat", {}, None)
                self.assertFalse(result.ok)
                self.assertEqual(result.error["code"], "UPSTREAM_INVALID_JSON")

    async def test_internal_tool_loops_return_final_answer_without_reasoning(self) -> None:
        """Strip final reasoning only after executing tools, including loop-limit fallback."""
        for protocol in ("openai", "ollama"):
            for max_turns in (1, 3):
                for stream in (False, True):
                    with self.subTest(protocol=protocol, max_turns=max_turns, stream=stream):
                        worker = CallLlamaCppWorker() if protocol == "openai" else OpenAIxWorker()
                        worker._tools_max_turns = max_turns
                        final = json.loads(json.dumps(self.openai if protocol == "openai" else self.ollama))
                        message = final["choices"][0]["message"] if protocol == "openai" else final["message"]
                        message["content"] = "final answer"
                        message["thinking"] = "private final-stage reasoning"
                        final["reasoning"] = "root reasoning"
                        initial = json.loads(json.dumps(final))
                        initial_message = initial["choices"][0]["message"] if protocol == "openai" else initial["message"]
                        initial_message["tool_calls"] = [{"id": "call-1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]
                        results = []
                        for payload in (initial, final):
                            data = worker._openai_response_to_ollama(payload) if protocol == "openai" else payload
                            results.append(WorkerResult(
                                ok=True, data=data, usage=data.get("usage"),
                                upstream_response=capture_response(protocol, 200, "application/json", json.dumps(payload)),
                            ))
                        task = Task_agent(payload={"model": "model", "messages": []}, stream=stream)
                        task.config["injected_tool_names"] = ["lookup"]
                        emitted = []

                        async def emit(chunk: dict) -> None:
                            """Capture only final user-facing tool-loop output."""
                            emitted.append(chunk)

                        with patch.object(worker, "_forward_sync", AsyncMock(side_effect=results)), patch.object(worker, "_execute_internal_tool", AsyncMock(return_value=WorkerResult(ok=True, data={"content": "tool result"}))) as execute:
                            result = await worker._run_with_internal_tools(None, "http://executor/chat", task.payload, task, emit)
                        self.assertTrue(result.ok)
                        execute.assert_awaited_once()
                        payload = original_payload(result.upstream_response, protocol, {})
                        message = payload["choices"][0]["message"] if protocol == "openai" else payload["message"]
                        self.assertEqual(message["content"], "final answer")
                        for field in ("thinking", "reasoning", "reasoning_content", "reasoning_details"):
                            self.assertNotIn(field, message)
                            self.assertNotIn(field, payload)
                            self.assertNotIn(field, result.data["message"])
                        self.assertEqual(payload["vendor_response"], {"enabled": True})
                        if protocol == "openai":
                            self.assertEqual(payload["usage"], self.openai["usage"])
                        self.assertEqual(len(emitted), 1 if stream else 0)

    async def test_caller_owned_tools_keep_original_reasoning(self) -> None:
        """Tool definitions alone do not make a request an internal multistep task."""
        worker = CallLlamaCppWorker()
        payload = json.loads(json.dumps(self.openai))
        payload["choices"][0]["message"]["tool_calls"] = [{"id": "external", "function": {"name": "caller_tool", "arguments": "{}"}}]
        raw = json.dumps(payload).encode()
        step = WorkerResult(ok=True, data=worker._openai_response_to_ollama(payload), upstream_response=capture_response("openai", 200, "application/json", raw))
        task = Task_agent(payload={"messages": [], "tools": [{"type": "function"}]})
        with patch.object(worker, "_forward_sync", AsyncMock(return_value=step)), patch.object(worker, "_execute_internal_tool", AsyncMock()) as execute:
            result = await worker._run_with_internal_tools(None, "http://executor/chat", task.payload, task, None)
        execute.assert_not_awaited()
        self.assertEqual(original_response(result.upstream_response, "openai").body, raw)

    async def test_empty_final_answer_never_contains_tool_loop_reasoning(self) -> None:
        """Do not leak reasoning through the legacy thinking-to-content normalization."""
        worker = OpenAIxWorker()
        worker._tools_max_turns = 3
        initial = {"message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "lookup", "arguments": {}}}]}}
        final = {"message": {"role": "assistant", "content": "", "thinking": "must not become final content"}, "done": True}
        steps = [
            WorkerResult(ok=True, data=worker._normalize_upstream_response_data(payload), upstream_response=capture_response("ollama", 200, "application/json", json.dumps(payload)))
            for payload in (initial, final)
        ]
        task = Task_agent(payload={"messages": []}, stream=True)
        task.config["injected_tool_names"] = ["lookup"]
        emitted = []

        async def emit(chunk: dict) -> None:
            """Capture synthesized final stream output."""
            emitted.append(chunk)

        with patch.object(worker, "_forward_sync", AsyncMock(side_effect=steps)), patch.object(worker, "_execute_internal_tool", AsyncMock(return_value=WorkerResult(ok=True, data={}))):
            result = await worker._run_with_internal_tools(None, "http://executor/chat", task.payload, task, emit)
        self.assertEqual(result.data["message"]["content"], "")
        self.assertNotIn("thinking", emitted[0]["message"])
        self.assertEqual(emitted[0]["message"]["content"], "")

    async def test_caller_owned_tools_use_native_streaming(self) -> None:
        """Do not force synchronous tool-loop transport for tools owned by the caller."""
        for worker in (CallLlamaCppWorker(), OpenAIxWorker()):
            with self.subTest(worker=type(worker).__name__):
                worker._core = SimpleNamespace(
                    config=SimpleNamespace(get=lambda key, default=None: default),
                    llama_cpp_server_manager=SimpleNamespace(ensure_running=AsyncMock()),
                )
                task = Task_agent(payload={"model": "model", "messages": [], "tools": [{"type": "function", "function": {"name": "caller_tool"}}]}, stream=True)
                with patch.object(worker, "_apply_context_chain", AsyncMock(return_value=WorkerResult(ok=True))), patch.object(worker, "_forward_stream", AsyncMock(return_value=WorkerResult(ok=True))) as streaming, patch.object(worker, "_run_with_internal_tools", AsyncMock()) as tool_loop:
                    result = await worker.execute(task)
                self.assertTrue(result.ok)
                streaming.assert_awaited_once()
                tool_loop.assert_not_awaited()

    async def test_scheduler_transfers_and_persists_original_transport(self) -> None:
        """Exercise the real scheduler and queue handoff, not just endpoint helper state."""
        redis = FakeRedis()
        queue = QueueManager(redis)
        task = Task_agent(payload={})
        queue._tasks[task.id] = task
        metadata = capture_response("openai", 200, "application/json", json.dumps(self.openai))
        worker = SimpleNamespace(id="worker", execute=AsyncMock(return_value=WorkerResult(ok=True, data={"message": {"content": ""}}, upstream_response=metadata)))
        scheduler = Scheduler(queue, {"worker": worker})
        await scheduler._run_task(task, worker)
        self.assertEqual(task.status, STATUS_COMPLETED)
        self.assertEqual(task.upstream_response, metadata)
        stored = await TaskStore(redis, "aidir").load(task.id)
        self.assertEqual(json.loads(stored["upstream_response"]), metadata)

    def test_task_hash_has_no_none_values_with_empty_context(self) -> None:
        """Serialize an empty runtime context without a None envid breaking Redis."""
        task = Task_agent(payload={"model": "model", "messages": []})
        task.context = Context.empty()
        values = task.to_redis_hash()
        self.assertEqual(values["envid"], "")
        self.assertTrue(all(isinstance(value, str) for value in values.values()))

    def test_task_hash_preserves_retry_and_fallback_state(self) -> None:
        """Restore the retry delay, fallback list and rejection policy from Redis."""
        task = Task_agent(payload={"model": "model", "messages": []})
        task.next_retry_at = 1234.5
        task.fallbacks = ["provider-a/model-a", "provider-b/model-b"]
        task.fallback_index = 1
        task.retry_attempt = 2
        task.on_reject = {"provider-a/model-a": {"action": "fallback"}}

        restored = Task.from_redis_hash(task.to_redis_hash())

        self.assertEqual(restored.next_retry_at, 1234.5)
        self.assertEqual(restored.fallbacks, task.fallbacks)
        self.assertEqual(restored.fallback_index, 1)
        self.assertEqual(restored.retry_attempt, 2)
        self.assertEqual(restored.on_reject, task.on_reject)

    async def test_scheduler_preserves_upstream_error_when_fallback_requeue_fails(self) -> None:
        """Keep the real upstream failure when smart-fallback persistence fails."""
        redis = FakeRedis()
        queue = QueueManager(redis)
        task = Task_agent(payload={"model": "local-only", "messages": []}, stream=True)
        task.config = {
            "route": {
                "requested_model": "local-only",
                "requested_alias": "local-only",
                "requested_provider": "smart",
                "resolved_provider": "llama_local",
                "resolved_model": "qwen-local",
                "selection": "smart_route",
                "resolved_worker": "openaix",
            }
        }
        queue._tasks[task.id] = task
        error = {"code": "UPSTREAM_ERROR", "message": "request exceeds the available context size"}
        worker = SimpleNamespace(
            id="openaix",
            execute=AsyncMock(return_value=WorkerResult(ok=False, error=error)),
        )
        scheduler = Scheduler(queue, {"openaix": worker})
        resolution = SimpleNamespace(route={"resolved_provider": "remote", "resolved_model": "qwen-remote", "resolved_worker": "openaix"})
        router = SimpleNamespace(resolve_route=AsyncMock(return_value=resolution))
        with patch.object(scheduler, "_provider_api", return_value="smart"), \
                patch.object(scheduler, "_make_smart_router", return_value=router), \
                patch.object(queue, "add_task", AsyncMock(side_effect=TypeError("persistence failed"))):
            await scheduler._run_task(task, worker)
        self.assertEqual(task.status, STATUS_FAILED)
        self.assertEqual(task.error, error)
        stored = await TaskStore(redis, "aidir").load(task.id)
        self.assertEqual(json.loads(stored["error"]), error)

    async def test_queue_persists_and_clears_original_response(self) -> None:
        """Persist the final transport and clear it before a subsequent attempt."""
        redis = FakeRedis()
        queue = QueueManager(redis)
        task = Task_agent(payload={})
        task.upstream_response = capture_response("openai", 200, "application/json", json.dumps(self.openai))
        queue._tasks[task.id] = task
        await queue.mark_completed(task)
        store = TaskStore(redis, "aidir")
        stored = await store.load(task.id)
        self.assertEqual(json.loads(stored["upstream_response"]), task.upstream_response)
        await queue.add_task(task, is_retry=True)
        await queue.mark_running(task.id, "worker")
        self.assertIsNone(task.upstream_response)
        cleared = await store.load(task.id)
        self.assertEqual(cleared["upstream_response"], "")

    def test_real_http_routes_keep_native_response_bytes(self) -> None:
        """Exercise actual OpenAI/Ollama HTTP routes with a completed native response."""
        for endpoint_type, route, protocol, payload in (
            (Endpoint_openaix, "/v1/chat/completions", "openai", self.openai),
            (Endpoint_openaix, "/api/chat", "ollama", self.ollama),
            (Endpoint_ollama, "/api/chat", "ollama", self.ollama),
        ):
            with self.subTest(route=route, endpoint=endpoint_type.__name__):
                body = json.dumps(payload, indent=2).encode() + b"\n"
                task = Task_agent(payload={"model": "alias"})
                self.complete(task, WorkerResult(ok=True, data={}, upstream_response=capture_response(protocol, 200, "application/json", body)))
                endpoint = endpoint_type({"id": "test"})
                core = SimpleNamespace(
                    config=SimpleNamespace(get=lambda key, default=None: default),
                    on_task_added=AsyncMock(), delete_task=AsyncMock(),
                )
                with patch.object(endpoint, "_build_task_for_payload_async", AsyncMock(return_value=task)):
                    with TestClient(endpoint.create_app(core)) as client:
                        response = client.post(route, json={"model": "alias", "messages": [], "stream": False})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, body)
                self.assertEqual(response.json(), payload)

    def test_real_http_stream_routes_keep_native_event_bytes(self) -> None:
        """Exercise actual streaming routes without exposing internal transport fields."""
        for route, protocol, payload in (
            ("/v1/chat/completions", "openai", self.openai),
            ("/api/chat", "ollama", self.ollama),
        ):
            with self.subTest(route=route):
                body = b"data: " + json.dumps(payload).encode() + b"\r\n\r\ndata: [DONE]\r\n\r\n" if protocol == "openai" else json.dumps(payload).encode() + b"\r\n"
                task = Task_agent(payload={"model": "alias"}, stream=True)
                content_type = "text/event-stream" if protocol == "openai" else "application/x-ndjson"
                task._chunk_queue.put_nowait(UpstreamChunk({}, protocol=protocol, raw=body, content_type=content_type, original=payload))
                self.complete(task, WorkerResult(ok=True))
                endpoint = Endpoint_openaix({"id": "test"})
                core = SimpleNamespace(
                    config=SimpleNamespace(get=lambda key, default=None: default),
                    on_task_added=AsyncMock(), delete_task=AsyncMock(),
                )
                with patch.object(endpoint, "_build_task_for_payload_async", AsyncMock(return_value=task)):
                    with TestClient(endpoint.create_app(core)) as client:
                        response = client.post(route, json={"model": "alias", "messages": [], "stream": True})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, body)
                self.assertEqual(response.headers["content-type"], content_type)


if __name__ == "__main__":
    unittest.main()
