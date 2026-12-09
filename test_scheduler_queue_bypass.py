"""Regression tests for scheduling independent work behind blocked tasks."""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from core.resource_monitor import ResourceMonitor
from core.scheduler import Scheduler
from core.task import STATUS_QUEUED
from core.task_types.task_agent import Task_agent
from core.worker import WorkerResult
from core.resources import Resources


class _Queue:
    """Minimal priority queue double for scheduler dispatch tests."""

    def __init__(self, tasks: list[Task_agent]) -> None:
        """Store tasks in their configured priority order."""
        self._tasks = {task.id: task for task in tasks}
        self._queued = sorted(tasks, key=lambda task: task.priority)
        self.completed: list[str] = []

    async def pop_next(self, task_type: str) -> str | None:
        """Remove and return the next task of the requested type."""
        for index, task in enumerate(self._queued):
            if task.type == task_type:
                return self._queued.pop(index).id
        return None

    def get_task(self, task_id: str) -> Task_agent | None:
        """Return a queued task by identifier."""
        return self._tasks.get(task_id)

    async def add_task(self, task: Task_agent) -> None:
        """Return a deferred task to the priority queue."""
        task.status = STATUS_QUEUED
        self._queued.append(task)
        self._queued.sort(key=lambda queued_task: queued_task.priority)

    async def mark_running(self, task_id: str, worker_id: str) -> None:
        """Accept the running transition required by Scheduler."""

    async def mark_completed(self, task: Task_agent) -> None:
        """Record a successfully executed task."""
        self.completed.append(task.id)

    async def mark_failed(self, task: Task_agent, error: dict) -> None:
        """Accept failures not expected by this regression."""

    async def mark_canceled(self, task: Task_agent) -> None:
        """Accept cancellations not expected by this regression."""


class _Worker:
    """Worker double that records every dispatched task."""

    id = "openaix"
    task_type = "agent"
    enabled = True

    def __init__(self, started: asyncio.Event) -> None:
        """Store the event used to observe dispatch."""
        self.started = started
        self.executed: list[str] = []

    async def execute(self, task: Task_agent, emit_chunk=None) -> WorkerResult:
        """Record the task and return a successful result."""
        self.executed.append(task.id)
        self.started.set()
        return WorkerResult(ok=True, data={})


class _BlockingWorker(_Worker):
    """Worker double that holds active reservations until the test releases it."""

    def __init__(self, expected_tasks: int) -> None:
        """Create start and release events for a known number of tasks."""
        super().__init__(asyncio.Event())
        self.expected_tasks = expected_tasks
        self.release = asyncio.Event()

    async def execute(self, task: Task_agent, emit_chunk=None) -> WorkerResult:
        """Record dispatch and retain the reservation until explicitly released."""
        self.executed.append(task.id)
        if len(self.executed) >= self.expected_tasks:
            self.started.set()
        await self.release.wait()
        return WorkerResult(ok=True, data={})


def _model_config(max_concurrent: int) -> dict:
    """Build a config with one model that has no resource requirements."""
    return {
        "models": {
            "providers": {
                "p": {
                    "api": "ollama",
                    "models": [{
                        "id": "m",
                        "name": "m",
                        "maxConcurrentRequests": max_concurrent,
                    }],
                },
            },
        },
    }


def _model_task(model_id: str, priority: int) -> Task_agent:
    """Build an agent task routed to one concrete local model."""
    task = Task_agent(payload={"model": model_id}, stream=False)
    task.priority = priority
    task.config = {
        "route": {
            "resolved_provider": "p",
            "resolved_model": model_id,
        },
    }
    return task


async def _wait_for_count(items: list, expected: int, timeout: float = 3.0) -> None:
    """Wait until a list reaches the expected length or the timeout expires."""
    deadline = asyncio.get_running_loop().time() + timeout
    while len(items) < expected and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.02)


class TestSchedulerQueueBypass(unittest.IsolatedAsyncioTestCase):
    """Verify independent work can pass a blocked queue head."""

    def test_changed_deferral_drops_old_slot_owners(self) -> None:
        """Do not show a previous admission owner after the waiting reason changes."""
        task = _model_task("m", 0)
        scheduler = Scheduler(queue=_Queue([task]), workers={})
        scheduler._note_deferral(task, "model concurrency")
        scheduler._deferred[task.id]["concurrency"] = {"owners": [{"task_id": "previous"}]}
        scheduler._note_deferral(task, "insufficient resources")
        self.assertNotIn("concurrency", scheduler.defer_reason_for(task.id))

    async def test_prestart_cancellation_releases_admission_for_next_task(self) -> None:
        """Cancel an admitted runner before entry and execute its successor without a timeout."""
        first, second = _model_task("m", 0), _model_task("m", 5)
        queue = _Queue([first, second])
        queue.mark_canceled = AsyncMock()
        resources = Resources([])
        resources.set_full_config(_model_config(1))
        worker = _Worker(asyncio.Event())
        scheduler = Scheduler(queue=queue, workers={worker.id: worker}, resources=resources)
        create_task = asyncio.create_task

        def cancel_before_entry(coro, **kwargs) -> asyncio.Task:
            """Cancel only the first dispatched runner before the event loop enters it."""
            run = create_task(coro, **kwargs)
            if kwargs.get("name") == f"task:{first.id}:{worker.id}":
                run.cancel()
            return run

        with patch("core.scheduler.asyncio.create_task", side_effect=cancel_before_entry):
            service = asyncio.create_task(scheduler.run())
            try:
                await asyncio.wait_for(worker.started.wait(), timeout=2)
                self.assertTrue(await scheduler.wait_for_active_tasks(timeout=1))
            finally:
                scheduler.stop()
                await service
        self.assertEqual(worker.executed, [second.id])
        queue.mark_canceled.assert_awaited_once_with(first)
        self.assertTrue(resources.model_slot_available("p", "m"))
        self.assertEqual(resources.model_active_count("p", "m"), 0)

    async def test_running_transition_failure_does_not_leak_admission(self) -> None:
        """Release admission if the queue fails before the worker starts."""
        first, second = _model_task("m", 0), _model_task("m", 5)
        queue = _Queue([first, second])
        queue.mark_running = AsyncMock(side_effect=[RuntimeError("Redis transition failed"), None])
        queue.mark_failed = AsyncMock()
        resources = Resources([])
        resources.set_full_config(_model_config(1))
        worker = _Worker(asyncio.Event())
        scheduler = Scheduler(queue=queue, workers={worker.id: worker}, resources=resources)
        service = asyncio.create_task(scheduler.run())
        try:
            await asyncio.wait_for(worker.started.wait(), timeout=2)
            self.assertTrue(await scheduler.wait_for_active_tasks(timeout=1))
        finally:
            scheduler.stop()
            await service
        self.assertEqual(worker.executed, [second.id])
        queue.mark_failed.assert_awaited_once()
        self.assertTrue(resources.model_slot_available("p", "m"))

    async def test_cancel_during_running_transition_releases_admission(self) -> None:
        """Cancel a runner blocked in mark_running and let the next model request run."""
        first, second = _model_task("m", 0), _model_task("m", 5)
        queue = _Queue([first, second])
        transitioning = asyncio.Event()

        async def mark_running(task_id: str, worker_id: str) -> None:
            """Block only the first task's transition until its runner is canceled."""
            if task_id == first.id:
                transitioning.set()
                await asyncio.Event().wait()

        queue.mark_running = mark_running
        resources = Resources([])
        resources.set_full_config(_model_config(1))
        worker = _Worker(asyncio.Event())
        scheduler = Scheduler(queue=queue, workers={worker.id: worker}, resources=resources)
        service = asyncio.create_task(scheduler.run())
        try:
            await asyncio.wait_for(transitioning.wait(), timeout=1)
            self.assertTrue(await scheduler.cancel_task(first.id))
            await asyncio.wait_for(worker.started.wait(), timeout=2)
            self.assertTrue(await scheduler.wait_for_active_tasks(timeout=1))
        finally:
            scheduler.stop()
            await service
        self.assertEqual(worker.executed, [second.id])
        self.assertTrue(resources.model_slot_available("p", "m"))

    async def test_repeated_cancellation_cannot_interrupt_resource_cleanup(self) -> None:
        """Keep cleanup tracked and finish its count decrement after a second cancellation."""
        first, second = _model_task("m", 0), _model_task("m", 5)
        queue = _Queue([first, second])
        resources = Resources([])
        resources.set_full_config(_model_config(1))
        release_started, allow_release = asyncio.Event(), asyncio.Event()
        original_release = resources.release_for

        async def release_for(*args, **kwargs) -> None:
            """Pause cleanup after slot release, as a slow activity write would."""
            await original_release(*args, **kwargs)
            release_started.set()
            await allow_release.wait()

        resources.release_for = release_for
        worker = _BlockingWorker(expected_tasks=1)
        scheduler = Scheduler(queue=queue, workers={worker.id: worker}, resources=resources)
        service = asyncio.create_task(scheduler.run())
        try:
            await asyncio.wait_for(worker.started.wait(), timeout=1)
            run = next(run for run in scheduler._active_runs if first.id in run.get_name())
            run.cancel()
            await asyncio.wait_for(release_started.wait(), timeout=1)
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
            self.assertFalse(await scheduler.wait_for_active_tasks(timeout=0.01))
            self.assertEqual(resources.model_active_count("p", "m"), 1)
            self.assertEqual(worker.executed, [first.id])
            self.assertTrue(scheduler.admission_snapshot()["runners"][0]["cleaning_up"])
            allow_release.set()
            worker.release.set()
            await _wait_for_count(worker.executed, 2)
            self.assertTrue(await scheduler.wait_for_active_tasks(timeout=1))
        finally:
            allow_release.set()
            worker.release.set()
            scheduler.stop()
            await service
        self.assertEqual(worker.executed, [first.id, second.id])
        self.assertEqual(resources.model_active_count("p", "m"), 0)
        self.assertTrue(resources.model_slot_available("p", "m"))

    async def test_cleanup_uses_admitted_identity_not_request_alias(self) -> None:
        """Track the routed model even when the payload retains a smart model name."""
        task = _model_task("m", 0)
        task.payload["model"] = "smart-alias"
        resources = Resources([])
        resources.set_full_config(_model_config(1))
        queue = _Queue([task])
        worker = _Worker(asyncio.Event())

        async def execute(task, emit_chunk=None) -> WorkerResult:
            """Inspect the actual admitted count and mutate the route before cleanup."""
            self.assertEqual(resources.model_active_count("p", "m"), 1)
            self.assertEqual(resources.model_active_count("p", "smart-alias"), 0)
            task.config["route"]["resolved_model"] = "different-model"
            return WorkerResult(ok=True, data={})

        worker.execute = execute
        scheduler = Scheduler(queue=queue, workers={worker.id: worker}, resources=resources)
        service = asyncio.create_task(scheduler.run())
        try:
            await _wait_for_count(queue.completed, 1)
            self.assertTrue(await scheduler.wait_for_active_tasks(timeout=1))
        finally:
            scheduler.stop()
            await service
        self.assertEqual(queue.completed, [task.id])
        self.assertEqual(resources.model_active_count("p", "m"), 0)
        self.assertEqual(resources.model_admission_snapshot("p", "m")["owners"], [])

    async def test_embedding_runs_behind_resource_blocked_llama_task(self) -> None:
        """Dispatch an embedding task while a higher-priority llama task waits for VRAM."""
        llama_task = Task_agent(payload={"model": "llama"}, stream=False)
        llama_task.priority = 0
        llama_task.resource_requirements = {"local_machine": {"VRAM": 22000}}
        embedding_task = Task_agent(payload={"model": "embedding"}, stream=False)
        embedding_task.priority = 5
        embedding_task.resource_requirements = {}
        queue = _Queue([llama_task, embedding_task])
        resources = Resources([{"id": "local_machine", "type": "cuda", "limits": {"VRAM": 22000}}])
        await resources.reserve_blind_for({"local_machine": {"VRAM": 22000}}, consumer_id="active-llama")
        started = asyncio.Event()
        worker = _Worker(started)
        scheduler = Scheduler(
            queue=queue,
            workers={worker.id: worker},
            resources=resources,
        )

        scheduler_task = asyncio.create_task(scheduler.run())
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
        finally:
            scheduler.stop()
            await scheduler_task

        self.assertEqual(worker.executed, [embedding_task.id])
        self.assertIn(llama_task, queue._queued)

    async def test_tasks_within_one_resource_capacity_start_together(self) -> None:
        """Start queued tasks whose combined VRAM demand exactly fits one resource."""
        first_task = Task_agent(payload={"model": "first"}, stream=False)
        first_task.priority = 0
        first_task.resource_requirements = {"gpu": {"VRAM": 6}}
        second_task = Task_agent(payload={"model": "second"}, stream=False)
        second_task.priority = 5
        second_task.resource_requirements = {"gpu": {"VRAM": 4}}
        queue = _Queue([first_task, second_task])
        resources = Resources([{"id": "gpu", "type": "cuda", "limits": {"VRAM": 10}}])
        worker = _BlockingWorker(expected_tasks=2)
        scheduler = Scheduler(queue=queue, workers={worker.id: worker}, resources=resources)

        scheduler_task = asyncio.create_task(scheduler.run())
        try:
            await asyncio.wait_for(worker.started.wait(), timeout=1)
            self.assertCountEqual(worker.executed, [first_task.id, second_task.id])
            self.assertEqual(resources.get("gpu").used["VRAM"], 10)
        finally:
            worker.release.set()
            await scheduler.wait_for_active_tasks(timeout=1)
            scheduler.stop()
            await scheduler_task

    async def test_tasks_on_independent_resources_start_together(self) -> None:
        """Start queued tasks that each fully consume a distinct resource."""
        local_task = Task_agent(payload={"model": "local"}, stream=False)
        local_task.priority = 0
        local_task.resource_requirements = {"local_gpu": {"VRAM": 10}}
        remote_task = Task_agent(payload={"model": "remote"}, stream=False)
        remote_task.priority = 5
        remote_task.resource_requirements = {"remote_gpu": {"VRAM": 10}}
        queue = _Queue([local_task, remote_task])
        resources = Resources([
            {"id": "local_gpu", "type": "cuda", "limits": {"VRAM": 10}},
            {"id": "remote_gpu", "type": "cuda", "limits": {"VRAM": 10}},
        ])
        worker = _BlockingWorker(expected_tasks=2)
        scheduler = Scheduler(queue=queue, workers={worker.id: worker}, resources=resources)

        scheduler_task = asyncio.create_task(scheduler.run())
        try:
            await asyncio.wait_for(worker.started.wait(), timeout=1)
            self.assertCountEqual(worker.executed, [local_task.id, remote_task.id])
        finally:
            worker.release.set()
            await scheduler.wait_for_active_tasks(timeout=1)
            scheduler.stop()
            await scheduler_task

    async def test_command_availability_is_refreshed_before_dispatch(self) -> None:
        """Dispatch only when a fresh command availability observation fits the task."""
        task = Task_agent(payload={"model": "observed"}, stream=False)
        task.resource_requirements = {"gpu": {"VRAM": 6}}
        queue = _Queue([task])
        resources = Resources([{
            "id": "gpu",
            "type": "cuda",
            "limits": {"VRAM": 10},
            "availability": {
                "command": "nvidia-smi",
                "metric": "VRAM",
            },
        }])
        monitor = ResourceMonitor(resources)
        monitor._run_command = AsyncMock(return_value="6")  # type: ignore[method-assign]
        started = asyncio.Event()
        worker = _Worker(started)
        scheduler = Scheduler(
            queue=queue,
            workers={worker.id: worker},
            resources=resources,
            resource_monitor=monitor,
        )

        scheduler_task = asyncio.create_task(scheduler.run())
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
        finally:
            scheduler.stop()
            await scheduler_task

        self.assertEqual(worker.executed, [task.id])
        self.assertEqual(monitor._run_command.await_count, 1)

    async def test_single_request_model_without_resources_is_serialized(self) -> None:
        """Enforce maxConcurrentRequests=1 even when the model has no resources."""
        first = _model_task("m", priority=0)
        second = _model_task("m", priority=1)
        queue = _Queue([first, second])
        config = _model_config(max_concurrent=1)
        resources = Resources([])
        resources.set_full_config(config)
        worker = _BlockingWorker(expected_tasks=1)
        scheduler = Scheduler(
            queue=queue,
            workers={worker.id: worker},
            resources=resources,
            full_config=config,
        )

        scheduler_task = asyncio.create_task(scheduler.run())
        try:
            await asyncio.wait_for(worker.started.wait(), timeout=1)
            await asyncio.sleep(0.05)
            self.assertEqual(worker.executed, [first.id])
        finally:
            worker.release.set()
            await _wait_for_count(worker.executed, 2)
            scheduler.stop()
            await scheduler_task

        self.assertCountEqual(worker.executed, [first.id, second.id])

    async def test_parallel_model_without_resources_honors_the_limit(self) -> None:
        """Run only maxConcurrentRequests tasks without resources and defer the rest."""
        tasks = [_model_task("m", priority=index) for index in range(3)]
        queue = _Queue(tasks)
        config = _model_config(max_concurrent=2)
        resources = Resources([])
        resources.set_full_config(config)
        worker = _BlockingWorker(expected_tasks=2)
        scheduler = Scheduler(
            queue=queue,
            workers={worker.id: worker},
            resources=resources,
            full_config=config,
        )

        scheduler_task = asyncio.create_task(scheduler.run())
        try:
            await asyncio.wait_for(worker.started.wait(), timeout=1)
            await asyncio.sleep(0.05)
            self.assertEqual(len(worker.executed), 2)
        finally:
            worker.release.set()
            await _wait_for_count(worker.executed, 3)
            scheduler.stop()
            await scheduler_task

        self.assertEqual(len(worker.executed), 3)

    async def test_failed_command_availability_defers_dispatch(self) -> None:
        """Keep a task queued when its required command availability probe fails."""
        task = Task_agent(payload={"model": "observed"}, stream=False)
        task.resource_requirements = {"gpu": {"VRAM": 1}}
        queue = _Queue([task])
        resources = Resources([{
            "id": "gpu",
            "type": "cuda",
            "limits": {"VRAM": 10},
            "availability": {
                "command": "nvidia-smi",
                "metric": "VRAM",
            },
        }])
        monitor = ResourceMonitor(resources)
        monitor._run_command = AsyncMock(return_value="unavailable")  # type: ignore[method-assign]
        worker = _Worker(asyncio.Event())
        scheduler = Scheduler(
            queue=queue,
            workers={worker.id: worker},
            resources=resources,
            resource_monitor=monitor,
        )

        scheduler_task = asyncio.create_task(scheduler.run())
        try:
            await asyncio.sleep(0.05)
        finally:
            scheduler.stop()
            await scheduler_task

        self.assertEqual(worker.executed, [])
        self.assertIn(task, queue._queued)
        self.assertEqual(resources.snapshot()[0]["availability"]["status"], "error")

    async def test_loaded_model_runs_when_command_availability_probe_fails(self) -> None:
        """Reuse a tracked warm model when a hardware sensor is temporarily unavailable."""
        task = Task_agent(payload={"model": "m"}, stream=False)
        task.resource_requirements = {"gpu": {"VRAM": 10}}
        task.config = {
            "route": {
                "resolved_provider": "p",
                "resolved_model": "m",
            },
        }
        queue = _Queue([task])
        resources = Resources([{
            "id": "gpu",
            "type": "cuda",
            "limits": {"VRAM": 10},
            "availability": {
                "command": "nvidia-smi",
                "metric": "VRAM",
            },
        }])
        await resources.get("gpu").release(
            {"VRAM": 10},
            model_id="m",
            provider_id="p",
            persistent=True,
        )
        monitor = ResourceMonitor(resources)
        monitor._run_command = AsyncMock(return_value="unavailable")  # type: ignore[method-assign]
        started = asyncio.Event()
        worker = _Worker(started)
        scheduler = Scheduler(
            queue=queue,
            workers={worker.id: worker},
            resources=resources,
            resource_monitor=monitor,
        )

        scheduler_task = asyncio.create_task(scheduler.run())
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
        finally:
            scheduler.stop()
            await scheduler_task

        self.assertEqual(worker.executed, [task.id])
        self.assertEqual(resources.snapshot()[0]["availability"]["status"], "error")


if __name__ == "__main__":
    unittest.main(verbosity=2)