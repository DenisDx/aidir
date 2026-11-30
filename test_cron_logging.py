"""Regression tests for cron logging maintenance behavior."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from core import cron


class _FakeRedis:
    """Minimal async Redis stub for cron tests."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.closed = False

    async def get(self, key: str):
        return self.data.get(key)

    async def set(self, key: str, value: str, ex=None):
        self.data[key] = value

    async def scan(self, cursor, match, count):
        return 0, list(self.data)

    async def delete(self, key):
        self.data.pop(key, None)

    async def aclose(self):
        self.closed = True


class _DummyConfig:
    """Config stub implementing get/raw used by cron module."""

    def __init__(self, data: dict) -> None:
        self._data = data

    def get(self, key: str, default=None):
        node = self._data
        for part in key.split("."):
            if not isinstance(node, dict):
                return default
            node = node.get(part)
            if node is None:
                return default
        return node

    def raw(self) -> dict:
        return self._data


class TestCronLogging(unittest.TestCase):
    """Validate cron trim/wipe behavior for all logs and per-log overrides."""

    def setUp(self) -> None:
        self.orig_logs_dir = cron.logs_dir
        self.orig_config = cron.config
        self.orig_should_run = cron._should_run

    def tearDown(self) -> None:
        cron.logs_dir = self.orig_logs_dir
        cron.config = self.orig_config
        cron._should_run = self.orig_should_run

    def test_trim_applies_global_size_to_log_and_jsonl(self) -> None:
        """Trims both .log and .jsonl files using global max_log_size."""
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            cron.logs_dir = lambda: logs_dir
            cron.config = _DummyConfig({
                "instance": "aidir",
                "logging": {
                    "wipe_period": 1,
                    "max_log_size": 200,
                },
            })

            async def _always(*_args, **_kwargs):
                return True

            cron._should_run = _always

            # Build oversized files with complete lines.
            (logs_dir / "worker.log").write_text(("line\n" * 200), encoding="utf-8")
            (logs_dir / "openaix_call_log.jsonl").write_text(("{\"x\":1}\n" * 200), encoding="utf-8")

            redis = _FakeRedis()
            asyncio.run(cron.trim_logs_by_size(redis))

            self.assertLessEqual((logs_dir / "worker.log").stat().st_size, 200)
            self.assertLessEqual((logs_dir / "openaix_call_log.jsonl").stat().st_size, 200)

    def test_trim_uses_per_log_override_when_defined(self) -> None:
        """Uses override max_log_size for matching log file while keeping global defaults."""
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            cron.logs_dir = lambda: logs_dir
            cron.config = _DummyConfig({
                "instance": "aidir",
                "logging": {
                    "wipe_period": 1,
                    "max_log_size": 300,
                    "logs": {
                        "worker.log": {
                            "max_log_size": 120,
                        }
                    },
                },
            })

            async def _always(*_args, **_kwargs):
                return True

            cron._should_run = _always

            (logs_dir / "worker.log").write_text(("line\n" * 200), encoding="utf-8")
            (logs_dir / "all.log").write_text(("line\n" * 200), encoding="utf-8")

            redis = _FakeRedis()
            asyncio.run(cron.trim_logs_by_size(redis))

            # Override is stricter than global value.
            self.assertLessEqual((logs_dir / "worker.log").stat().st_size, 120)
            self.assertLessEqual((logs_dir / "all.log").stat().st_size, 300)

    def test_trim_runs_when_age_wipe_is_disabled(self) -> None:
        """Uses trim_period rather than wipe_period to schedule size trimming."""
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            cron.logs_dir = lambda: logs_dir
            cron.config = _DummyConfig({
                "instance": "aidir",
                "logging": {
                    "wipe_period": 0,
                    "trim_period": 1,
                    "max_log_size": 100,
                },
            })

            async def _always(*_args, **_kwargs):
                return True

            cron._should_run = _always
            log_file = logs_dir / "worker.log"
            log_file.write_text("line\n" * 200, encoding="utf-8")

            asyncio.run(cron.trim_logs_by_size(_FakeRedis()))

            self.assertLessEqual(log_file.stat().st_size, 100)

    def test_trim_uses_per_file_size_override(self) -> None:
        """Uses a larger cap configured for one ordinary log file."""
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            cron.logs_dir = lambda: logs_dir
            cron.config = _DummyConfig({
                "instance": "aidir",
                "logging": {
                    "trim_period": 1,
                    "max_log_size": 100,
                    "logs": {
                        "large.jsonl": {"max_log_size": 200},
                    },
                },
            })

            async def _always(*_args, **_kwargs):
                return True

            cron._should_run = _always
            raw_log = logs_dir / "large.jsonl"
            normal_log = logs_dir / "worker.log"
            raw_log.write_text("line\n" * 200, encoding="utf-8")
            normal_log.write_text("line\n" * 200, encoding="utf-8")

            asyncio.run(cron.trim_logs_by_size(_FakeRedis()))

            self.assertLessEqual(raw_log.stat().st_size, 200)
            self.assertGreater(raw_log.stat().st_size, 100)
            self.assertLessEqual(normal_log.stat().st_size, 100)

    def test_trim_discards_partial_first_line_from_bounded_tail(self) -> None:
        """Keeps only complete lines when the retained tail starts mid-record."""
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "large.jsonl"
            log_file.write_bytes(b"old\n" + b"x" * 300 + b"\nrecent\n")

            removed = cron._trim_log_file(log_file, 32)

            self.assertGreater(removed, 0)
            self.assertEqual(log_file.read_bytes(), b"recent\n")

    def test_trim_preserves_inode_for_open_log_writers(self) -> None:
        """Keeps active child-process output attached to the visible log path."""
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "local_llama_cpp.log"
            log_file.write_bytes(b"old\n" + b"x" * 300 + b"\nrecent\n")
            original_inode = log_file.stat().st_ino

            with log_file.open("ab", buffering=0) as writer:
                removed = cron._trim_log_file(log_file, 32)
                writer.write(b"new process output\n")

            self.assertGreater(removed, 0)
            self.assertEqual(log_file.stat().st_ino, original_inode)
            self.assertEqual(log_file.read_bytes(), b"recent\nnew process output\n")

    def test_maintenance_core_does_not_own_task_recovery(self) -> None:
        """The cron Core must not mark live tasks as interrupted by a restart."""
        maintenance = cron.Core.__new__(cron.Core)
        maintenance._loop_workers_only = True
        primary = cron.Core.__new__(cron.Core)
        primary._loop_workers_only = False

        self.assertFalse(maintenance._owns_task_recovery())
        self.assertTrue(primary._owns_task_recovery())

    def test_loop_workers_cycle_does_not_manage_local_servers(self) -> None:
        """Cron loop workers must not stop production-owned llama.cpp servers."""
        class _MaintenanceCore:
            """Minimal cron Core recording lifecycle ownership mode."""

            created_with: list[bool] = []
            started = False
            stopped = False

            def __init__(self, *, manage_local_servers: bool, loop_workers_only: bool) -> None:
                """Record requested cron Core isolation modes."""
                type(self).created_with.append(
                    manage_local_servers is False and loop_workers_only is True
                )
                self.loop_workers = []

            async def start(self) -> None:
                """Record temporary Core startup."""
                type(self).started = True

            async def stop(self) -> None:
                """Record temporary Core shutdown."""
                type(self).stopped = True

        with patch("core.cron.Core", _MaintenanceCore):
            asyncio.run(cron.run_loop_workers_cycle(object()))

        self.assertEqual(_MaintenanceCore.created_with, [True])
        self.assertTrue(_MaintenanceCore.started)
        self.assertTrue(_MaintenanceCore.stopped)

    def test_loop_workers_cycle_uses_live_core_without_restarting_it(self) -> None:
        """Runs loop workers on the supplied Core without creating a second instance."""
        class _LiveCore:
            """Minimal live Core exposing one maintenance worker."""

            def __init__(self) -> None:
                """Initialize the worker loop state."""
                self.loop_workers = [("worker", object())]
                self.called_with = None

            async def run_loop_workers_cycle(self, start_index: int) -> int:
                """Record the selected worker and return the next index."""
                self.called_with = start_index
                return 0

        class _Redis:
            """Minimal Redis store for loop worker rotation."""

            def __init__(self) -> None:
                """Initialize an empty key store."""
                self.data: dict[str, str] = {}

            async def get(self, key: str):
                """Return one stored value."""
                return self.data.get(key)

            async def set(self, key: str, value: str):
                """Store one value."""
                self.data[key] = value

        live_core = _LiveCore()
        redis = _Redis()

        asyncio.run(cron.run_loop_workers_cycle(redis, core=live_core))

        self.assertEqual(live_core.called_with, 0)
        self.assertEqual(redis.data[f"{cron.config.get('instance')}:cron:loop_workers:start"], "0")

    def test_main_runs_remaining_jobs_when_one_fails(self) -> None:
        """Keeps running remaining cron jobs even if one of them raises an exception."""

        class _CloseOnlyRedis:
            def __init__(self):
                self.closed = False
                self.data: dict[str, str] = {}

            async def aclose(self):
                self.closed = True

            async def set(self, key: str, value: str):
                self.data[key] = value

        redis = _CloseOnlyRedis()
        calls: list[str] = []

        async def _connect():
            return redis

        async def _fail(_redis):
            calls.append("loop")
            raise RuntimeError("boom")

        async def _ok(name):
            calls.append(name)

        # Keep originals and restore manually in finally for this test scope.
        orig_connect = cron._connect_redis
        orig_run_loop = cron.run_loop_workers_cycle
        orig_refresh = cron.refresh_external_mcp_tools
        orig_wipe = cron.wipe_logs
        orig_trim = cron.trim_logs_by_size
        orig_health = cron.health_check
        orig_cleanup_stale = cron.cleanup_stale_tasks
        orig_offload = cron.offload_task_bodies
        orig_cleanup_expired = cron.cleanup_expired_tasks
        orig_prune_envid = cron.prune_envid_contexts
        orig_keep_alive = cron.keep_alive_ping
        orig_log = cron.log

        try:
            cron._connect_redis = _connect
            cron.run_loop_workers_cycle = _fail
            cron.refresh_external_mcp_tools = lambda r: _ok("refresh")
            cron.wipe_logs = lambda r: _ok("wipe")
            cron.trim_logs_by_size = lambda r: _ok("trim")
            cron.health_check = lambda r: _ok("health")
            cron.cleanup_stale_tasks = lambda r: _ok("cleanup_stale")
            cron.offload_task_bodies = lambda r: _ok("offload")
            cron.cleanup_expired_tasks = lambda r: _ok("cleanup_expired")
            cron.prune_envid_contexts = lambda r: _ok("prune_envid")
            cron.keep_alive_ping = lambda r: _ok("keep_alive")
            cron.log = lambda *args, **kwargs: None

            asyncio.run(cron.main())
        finally:
            cron._connect_redis = orig_connect
            cron.run_loop_workers_cycle = orig_run_loop
            cron.refresh_external_mcp_tools = orig_refresh
            cron.wipe_logs = orig_wipe
            cron.trim_logs_by_size = orig_trim
            cron.health_check = orig_health
            cron.cleanup_stale_tasks = orig_cleanup_stale
            cron.offload_task_bodies = orig_offload
            cron.cleanup_expired_tasks = orig_cleanup_expired
            cron.prune_envid_contexts = orig_prune_envid
            cron.keep_alive_ping = orig_keep_alive
            cron.log = orig_log

        self.assertEqual(calls, [
            "loop",
            "refresh",
            "wipe",
            "trim",
            "health",
            "cleanup_stale",
            "offload",
            "cleanup_expired",
            "prune_envid",
            "keep_alive",
        ])
        self.assertTrue(redis.closed)
        self.assertNotIn(f"{cron.config.get('instance')}:cron:last_success_at", redis.data)

    def test_main_records_heartbeat_after_successful_cycle(self) -> None:
        """Records one heartbeat only when every cron job completes successfully."""

        class _Redis:
            def __init__(self):
                self.data: dict[str, str] = {}

            async def aclose(self):
                pass

            async def set(self, key: str, value: str):
                self.data[key] = value

        redis = _Redis()

        async def _connect():
            return redis

        async def _ok(_redis):
            return None

        originals = {
            "_connect_redis": cron._connect_redis,
            "run_loop_workers_cycle": cron.run_loop_workers_cycle,
            "refresh_external_mcp_tools": cron.refresh_external_mcp_tools,
            "wipe_logs": cron.wipe_logs,
            "trim_logs_by_size": cron.trim_logs_by_size,
            "retain_audit_logs": cron.retain_audit_logs,
            "health_check": cron.health_check,
            "cleanup_stale_tasks": cron.cleanup_stale_tasks,
            "offload_task_bodies": cron.offload_task_bodies,
            "cleanup_expired_tasks": cron.cleanup_expired_tasks,
            "prune_envid_contexts": cron.prune_envid_contexts,
            "keep_alive_ping": cron.keep_alive_ping,
        }
        try:
            cron._connect_redis = _connect
            cron.run_loop_workers_cycle = _ok
            cron.refresh_external_mcp_tools = _ok
            cron.wipe_logs = _ok
            cron.trim_logs_by_size = _ok
            cron.retain_audit_logs = _ok
            cron.health_check = _ok
            cron.cleanup_stale_tasks = _ok
            cron.offload_task_bodies = _ok
            cron.cleanup_expired_tasks = _ok
            cron.prune_envid_contexts = _ok
            cron.keep_alive_ping = _ok
            asyncio.run(cron.main())
        finally:
            for name, original in originals.items():
                setattr(cron, name, original)

        self.assertIn(f"{cron.config.get('instance')}:cron:last_success_at", redis.data)


class TestKeepAliveWindow(unittest.TestCase):
    """Validate that keep-alive pings do not extend the last-use window forever."""

    def setUp(self) -> None:
        """Preserve the cron configuration replaced by each test."""
        self.orig_config = cron.config

    def tearDown(self) -> None:
        """Restore the cron configuration."""
        cron.config = self.orig_config

    def _config(self) -> _DummyConfig:
        """Return a config with one local Ollama provider."""
        return _DummyConfig({
            "instance": "aidir",
            "models": {"providers": {"ollama_local": {"api": "ollama", "baseUrl": "http://127.0.0.1:11434"}}},
        })

    def test_expired_keep_alive_record_is_deleted_without_ping(self) -> None:
        """Stop pinging after keep_alive seconds from the last real use."""
        now = time.time()
        key = "aidir:resource:gpu:activity:ollama_local:model-a"
        redis = _FakeRedis()
        redis.data[key] = json.dumps({
            "model_id": "model-a",
            "resource_id": "gpu",
            "provider": "ollama_local",
            "last_used_at": now - 6000,
            "last_ping_at": now - 300,
            "keep_alive": 5000,
            "keep_alive_period": 250,
        })
        cron.config = self._config()

        asyncio.run(cron.keep_alive_ping(redis))

        self.assertNotIn(key, redis.data)

    def test_ping_updates_last_ping_but_not_last_use(self) -> None:
        """Keep the original last-use timestamp when a keep-alive ping is due."""
        now = time.time()
        key = "aidir:resource:gpu:activity:ollama_local:model-a"
        redis = _FakeRedis()
        redis.data[key] = json.dumps({
            "model_id": "model-a",
            "resource_id": "gpu",
            "provider": "ollama_local",
            "last_used_at": now - 600,
            "last_ping_at": now - 300,
            "keep_alive": 5000,
            "keep_alive_period": 250,
        })
        cron.config = self._config()

        class _Client:
            """Record keep-alive posts without touching Ollama."""

            def __init__(self, *args, **kwargs) -> None:
                """Store constructor arguments."""
                self.kwargs = kwargs
                self.posts: list[tuple[str, dict]] = []

            async def __aenter__(self):
                """Enter the async client context."""
                return self

            async def __aexit__(self, *args) -> None:
                """Exit the async client context."""

            async def post(self, url, json=None):
                """Record one ping."""
                self.posts.append((url, json))
                return type("_Response", (), {"status_code": 200})()

        client = _Client()
        with patch("httpx.AsyncClient", return_value=client):
            asyncio.run(cron.keep_alive_ping(redis))

        record = json.loads(redis.data[key])
        self.assertAlmostEqual(record["last_used_at"], now - 600, delta=1)
        self.assertGreater(record["last_ping_at"], now - 10)
        self.assertEqual(client.posts[0][1]["keep_alive"], 500)


if __name__ == "__main__":
    unittest.main(verbosity=2)