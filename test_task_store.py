"""Tests for the split task metadata/body layout."""
from __future__ import annotations

import unittest

from core.task_store import (
    BODY_FIELDS,
    BODY_FORMAT_NONE,
    BODY_FORMAT_ZLIB,
    TaskStore,
    decode_body,
    encode_body,
    offload_terminal_task_bodies,
    split_task_fields,
)


class FakePipeline:
    """Minimal async pipeline used by TaskStore."""

    def __init__(self, redis: "FakeRedis") -> None:
        self._redis = redis
        self._ops: list[tuple] = []

    def hset(self, key, mapping=None, field=None, value=None):
        self._ops.append(("hset", key, mapping, field, value))
        return self

    def hdel(self, key, *fields):
        self._ops.append(("hdel", key, fields))
        return self

    def delete(self, *keys):
        self._ops.append(("delete", keys))
        return self

    def zadd(self, key, mapping):
        self._ops.append(("zadd", key, mapping))
        return self

    def sadd(self, key, *members):
        self._ops.append(("sadd", key, members))
        return self

    def rpush(self, key, *values):
        self._ops.append(("rpush", key, values))
        return self

    def zrem(self, key, *members):
        self._ops.append(("zrem", key, members))
        return self

    def set(self, key, value):
        self._ops.append(("set", key, value))
        return self

    def get(self, key):
        self._ops.append(("get", key))
        return self

    def hget(self, key, field):
        self._ops.append(("hget", key, field))
        return self

    def hmget(self, key, *fields):
        self._ops.append(("hmget", key, fields))
        return self

    async def watch(self, *keys):
        self._ops = []
        return True

    async def unwatch(self):
        self._ops = []
        return True

    def multi(self):
        return self

    async def reset(self):
        self._ops = []

    def hgetall(self, key):
        return self._redis.hgetall(key)

    def pexpire(self, key, ttl_ms):
        self._ops.append(("pexpire", key, ttl_ms))
        return self

    async def execute(self):
        result = []
        for op in self._ops:
            name = op[0]
            if name == "hset":
                result.append(await self._redis.hset(op[1], mapping=op[2], field=op[3], value=op[4]))
            elif name == "hdel":
                result.append(await self._redis.hdel(op[1], *op[2]))
            elif name == "delete":
                result.append(await self._redis.delete(*op[1]))
            elif name == "set":
                result.append(await self._redis.set(op[1], op[2]))
            elif name == "zadd":
                result.append(await self._redis.zadd(op[1], op[2]))
            elif name == "sadd":
                result.append(await self._redis.sadd(op[1], *op[2]))
            elif name == "rpush":
                result.append(await self._redis.rpush(op[1], *op[2]))
            elif name == "zrem":
                result.append(await self._redis.zrem(op[1], *op[2]))
            elif name == "get":
                result.append(await self._redis.get(op[1]))
            elif name == "hget":
                result.append(await self._redis.hget(op[1], op[2]))
            elif name == "hmget":
                result.append(await self._redis.hmget(op[1], *op[2]))
            elif name == "pexpire":
                result.append(await self._redis.pexpire(op[1], op[2]))
        self._ops = []
        return result


class FakeRedis:
    """In-memory stand-in for the small Redis surface TaskStore uses."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.strings: dict[str, str] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.sets: dict[str, set[str]] = {}
        self.lists: dict[str, list[str]] = {}
        self.expiry: dict[str, int] = {}

    async def hset(self, key, mapping=None, field=None, value=None):
        target = self.hashes.setdefault(key, {})
        if mapping:
            target.update({str(k): str(v) for k, v in mapping.items()})
        if field is not None:
            target[str(field)] = str(value)
        return len(mapping or {})

    async def hdel(self, key, *fields):
        target = self.hashes.get(key, {})
        removed = 0
        for name in fields:
            if name in target:
                del target[name]
                removed += 1
        return removed

    async def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    async def hmget(self, key, *fields):
        target = self.hashes.get(key, {})
        return [target.get(name) for name in fields]

    async def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    async def get(self, key):
        return self.strings.get(key)

    async def set(self, key, value):
        self.strings[key] = value
        return True

    async def zadd(self, key, mapping):
        target = self.zsets.setdefault(key, {})
        target.update({str(member): float(score) for member, score in mapping.items()})
        return len(mapping)

    async def zrem(self, key, *members):
        target = self.zsets.get(key, {})
        removed = 0
        for member in members:
            if member in target:
                del target[member]
                removed += 1
        return removed

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            if key in self.strings:
                del self.strings[key]
                removed += 1
            if key in self.hashes:
                del self.hashes[key]
                removed += 1
            if key in self.zsets:
                del self.zsets[key]
                removed += 1
            if key in self.sets:
                del self.sets[key]
                removed += 1
            if key in self.lists:
                del self.lists[key]
                removed += 1
            self.expiry.pop(key, None)
        return removed

    async def pexpire(self, key, ttl_ms):
        if ttl_ms <= 0:
            return False
        self.expiry[key] = int(ttl_ms)
        return ttl_ms > 0

    async def type(self, key):
        if key in self.strings:
            return "string"
        if key in self.hashes:
            return "hash"
        if key in self.sets:
            return "set"
        if key in self.zsets:
            return "zset"
        if key in self.lists:
            return "list"
        return "none"

    async def pttl(self, key):
        if await self.type(key) == "none":
            return -2
        return self.expiry.get(key, -1)

    async def smembers(self, key):
        return set(self.sets.get(key, set()))

    async def sadd(self, key, *members):
        target = self.sets.setdefault(key, set())
        before = len(target)
        target.update(str(member) for member in members)
        return len(target) - before

    async def zrange(self, key, start, end, withscores=False):
        rows = sorted(self.zsets.get(key, {}).items(), key=lambda item: item[1])
        if withscores:
            return rows
        return [member for member, _ in rows]

    async def lrange(self, key, start, end):
        return list(self.lists.get(key, []))

    async def rpush(self, key, *values):
        target = self.lists.setdefault(key, [])
        target.extend(str(value) for value in values)
        return len(target)

    def pipeline(self, transaction=False):
        return FakePipeline(self)

    async def ping(self):
        return True

    async def aclose(self):
        return None

    async def scan(self, cursor, match="*", count=10):
        import fnmatch

        keys = sorted(key for key in self.hashes if fnmatch.fnmatch(key, match))
        keys += sorted(key for key in self.strings if fnmatch.fnmatch(key, match))
        start = int(cursor)
        batch = keys[start:start + int(count)]
        next_cursor = start + len(batch)
        if next_cursor >= len(keys):
            next_cursor = 0
        return next_cursor, batch


def _full_task(task_id: str, *, payload: str = '{"model":"m","messages":[]}') -> dict[str, str]:
    return {
        "id": task_id,
        "type": "agent",
        "status": "completed",
        "priority": "5",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:01+00:00",
        "finished_at": "2026-01-01T00:00:01+00:00",
        "payload": payload,
        "result": '{"answer":"ok"}',
        "upstream_response": '{"raw":"ok"}',
        "llm_call_history": '[{"call_index":1}]',
        "request_preview": "type=agent model=m messages=0",
    }


class CodecTests(unittest.TestCase):
    def test_zlib_roundtrip(self):
        marker, text = encode_body({"payload": '{"messages":["' + "x" * 1000 + '"]}'})
        self.assertEqual(marker, BODY_FORMAT_ZLIB)
        self.assertLess(len(text), 1000)
        self.assertIn("payload", decode_body(marker, text))

    def test_empty_body_marker(self):
        marker, text = encode_body({})
        self.assertEqual(marker, BODY_FORMAT_NONE)
        self.assertEqual(text, "")

    def test_split_excludes_bodies(self):
        metadata, body = split_task_fields(_full_task("t1"))
        for name in BODY_FIELDS:
            self.assertNotIn(name, metadata)
            self.assertIn(name, body)
        self.assertEqual(metadata["id"], "t1")

    def test_damaged_body_is_empty(self):
        self.assertEqual(decode_body(BODY_FORMAT_ZLIB, "not-base64"), {})


class TaskStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.redis = FakeRedis()
        self.store = TaskStore(self.redis, "aidir")

    async def test_save_terminal_moves_bodies(self):
        await self.store.save_terminal("t1", _full_task("t1"))
        meta = self.redis.hashes["aidir:task:t1"]
        for name in BODY_FIELDS:
            self.assertNotIn(name, meta)
        self.assertIn(meta["body_format"], (BODY_FORMAT_ZLIB, "j1"))
        self.assertIn("aidir:taskbody:t1", self.redis.strings)

        loaded = await self.store.load("t1")
        self.assertEqual(loaded["payload"], '{"model":"m","messages":[]}')
        self.assertEqual(loaded["result"], '{"answer":"ok"}')
        self.assertEqual(loaded["llm_call_history"], '[{"call_index":1}]')

    async def test_legacy_inline_hash_is_read(self):
        self.redis.hashes["aidir:task:t1"] = _full_task("t1")
        loaded = await self.store.load("t1")
        self.assertEqual(loaded["payload"], '{"model":"m","messages":[]}')

    async def test_load_payloads_handles_split_and_legacy(self):
        await self.store.save_terminal("split", _full_task("split"))
        self.redis.hashes["aidir:task:legacy"] = _full_task("legacy", payload='{"model":"legacy"}')
        payloads = await self.store.load_payloads(["split", "legacy", "missing"])
        self.assertIn("messages", payloads["split"])
        self.assertEqual(payloads["legacy"], '{"model":"legacy"}')
        self.assertEqual(payloads["missing"], "")

    async def test_delete_removes_both_keys(self):
        await self.store.save_terminal("t1", _full_task("t1"))
        await self.store.delete("t1")
        self.assertNotIn("aidir:task:t1", self.redis.hashes)
        self.assertNotIn("aidir:taskbody:t1", self.redis.strings)

    async def test_queue_deletes_finished_internal_task_and_body(self):
        """Removing an internal task clears its queue membership and both stored keys."""
        from core.queue_manager import QueueManager
        from core.task import Task

        queue = QueueManager(self.redis)
        task = Task(type="agent", payload={"model": "m"})
        await queue.add_task(task)
        await queue.mark_completed(task)
        await queue.delete_task(task.id)
        self.assertNotIn(task.id, self.redis.zsets["aidir:queue:agent"])
        self.assertNotIn(self.store.task_key(task.id), self.redis.hashes)
        self.assertNotIn(self.store.body_key(task.id), self.redis.strings)

    async def test_deleting_a_persisted_external_task_preserves_its_body(self):
        """A missing live registry entry must not shorten external-task retention."""
        from core.queue_manager import QueueManager

        await self.store.save_terminal("t1", {**_full_task("t1"), "external": "1"})
        await QueueManager(self.redis).delete_task("t1")
        restored = await self.store.load("t1")
        self.assertEqual(restored["status"], "completed")
        self.assertEqual(restored["result"], '{"answer":"ok"}')

    async def test_offload_converts_only_terminal_tasks(self):
        self.redis.hashes["aidir:task:done"] = _full_task("done")
        self.redis.hashes["aidir:task:running"] = {**_full_task("running"), "status": "running"}
        self.redis.hashes["aidir:task:already"] = {**_full_task("already"), "body_format": "0"}

        result = await offload_terminal_task_bodies(self.redis, "aidir", limit=10)
        self.assertEqual(result["offloaded"], 1)
        self.assertNotIn("payload", self.redis.hashes["aidir:task:done"])
        self.assertEqual(self.redis.hashes["aidir:task:running"]["payload"], '{"model":"m","messages":[]}')
        self.assertNotIn("aidir:taskbody:already", self.redis.strings)

    async def test_offload_budget_counts_skipped_keys_and_preserves_page_remainder(self):
        for index in range(120):
            task_id = f"converted-{index:03d}"
            self.redis.hashes[f"aidir:task:{task_id}"] = {
                **_full_task(task_id),
                "body_format": BODY_FORMAT_NONE,
            }
        self.redis.hashes["aidir:task:zz-eligible"] = _full_task("zz-eligible")

        passes = 0
        while passes < 100:
            result = await offload_terminal_task_bodies(
                self.redis, "aidir", limit=7
            )
            passes += 1
            self.assertLessEqual(result["processed"], 7)
            if result["offloaded"]:
                break
        self.assertLess(passes, 100)
        self.assertEqual(
            (await self.store.load("zz-eligible"))["payload"],
            '{"model":"m","messages":[]}',
        )

    async def test_stale_offload_cannot_restore_a_deleted_task(self):
        self.redis.hashes["aidir:task:t1"] = _full_task("t1")
        expected = dict(self.redis.hashes["aidir:task:t1"])
        await self.redis.delete("aidir:task:t1")
        self.assertFalse(await self.store.offload_inline_terminal("t1", expected))
        self.assertNotIn("aidir:task:t1", self.redis.hashes)
        self.assertNotIn("aidir:taskbody:t1", self.redis.strings)

    async def test_disabled_storage_discards_new_and_legacy_bodies(self):
        discard = TaskStore(self.redis, "aidir", enabled=False)
        await discard.save_terminal("new", _full_task("new"))
        self.redis.hashes["aidir:task:old"] = _full_task("old")
        result = await offload_terminal_task_bodies(
            self.redis, "aidir", limit=10, enabled=False
        )
        self.assertEqual(result["offloaded"], 1)
        for task_id in ("new", "old"):
            self.assertEqual(
                self.redis.hashes[f"aidir:task:{task_id}"]["body_format"],
                BODY_FORMAT_NONE,
            )
            for field in BODY_FIELDS:
                self.assertNotIn(field, self.redis.hashes[f"aidir:task:{task_id}"])

    async def test_cron_honors_zero_compression_without_losing_payload(self):
        """A compressible body stays plain JSON when the configured level is zero."""
        from unittest.mock import AsyncMock, patch
        from core import cron

        payload = "a" * 1000
        self.redis.hashes["aidir:task:t1"] = _full_task("t1", payload=payload)
        with patch.object(cron, "_should_run", AsyncMock(return_value=True)), patch.object(
            cron, "config", {"tasks.body_compression_level": 0}
        ):
            await cron.offload_task_bodies(self.redis)
        self.assertEqual(self.redis.hashes["aidir:task:t1"]["body_format"], "j1")
        self.assertEqual((await self.store.load("t1"))["payload"], payload)


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_scan_entries_are_copied_once(self):
        from unittest.mock import patch
        from core import migrate_datastore

        class DuplicateScan(FakeRedis):
            async def scan(self, cursor, match="*", count=10):
                return 0, ["source:list", "source:list"]

        source = DuplicateScan()
        dest = FakeRedis()
        source.lists["source:list"] = ["once"]
        with patch.object(
            migrate_datastore, "_client", side_effect=[source, dest]
        ):
            result = await migrate_datastore.migrate("", 1, "", 0, "", 2, "", 0)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(dest.lists["source:list"], ["once"])

    async def test_replaces_an_existing_list_and_matches_its_ttl(self):
        from core.migrate_datastore import _copy_key

        source = FakeRedis()
        dest = FakeRedis()
        source.lists["source:list"] = ["first", "second"]
        source.expiry["source:list"] = 45000
        dest.lists["source:list"] = ["stale", "data"]

        self.assertEqual(await _copy_key(source, dest, "source:list"), "list")
        self.assertEqual(dest.lists["source:list"], ["first", "second"])
        self.assertEqual(dest.expiry["source:list"], 45000)

    async def test_damaged_source_body_does_not_replace_destination_task(self):
        from core.migrate_datastore import _copy_key

        source = FakeRedis()
        dest = FakeRedis()
        source.hashes["aidir:task:t1"] = {
            **split_task_fields(_full_task("t1"))[0],
            "body_format": "j1",
        }
        await TaskStore(dest, "aidir").save_terminal("t1", _full_task("t1"))
        destination_before = dict(dest.hashes["aidir:task:t1"])
        body_before = dest.strings["aidir:taskbody:t1"]

        with self.assertRaisesRegex(ValueError, "body key is missing"):
            await _copy_key(source, dest, "aidir:task:t1")
        self.assertEqual(dest.hashes["aidir:task:t1"], destination_before)
        self.assertEqual(dest.strings["aidir:taskbody:t1"], body_before)

    async def test_unhandled_key_type_is_not_reported_as_copied(self):
        """A non-expired key of an unsupported type must fail the copy."""
        from unittest.mock import AsyncMock
        from core.migrate_datastore import _copy_key

        source = AsyncMock()
        source.type.return_value = "stream"
        with self.assertRaisesRegex(ValueError, "stream"):
            await _copy_key(source, AsyncMock(), "stream-key")

    async def test_partial_migration_exits_unsuccessfully(self):
        """A failed key makes the CLI unsuitable for a successful cutover."""
        from unittest.mock import AsyncMock, patch
        from core import migrate_datastore

        with patch("sys.argv", ["migrate_datastore"]), patch("builtins.print"), patch.object(
            migrate_datastore, "migrate", AsyncMock(return_value={"failed": 1, "total": 3})
        ), self.assertRaises(SystemExit) as caught:
            await migrate_datastore.main()
        self.assertEqual(caught.exception.code, 1)


if __name__ == "__main__":
    unittest.main()
