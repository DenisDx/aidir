"""
Runtime resource object.
Tracks used capacity (for example VRAM) and supports blind reservation.
Implements alive_time (soft-used window after release) and keep_alive tracking.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import time


class Resource:
    """
    Runtime resource with capacity accounting and alive-time tracking.

    alive_time: seconds a model stays in VRAM after task release (e.g. Ollama 5-min default).
                Memory is considered occupied during this window; force-unload is needed to free earlier.
    keep_alive: seconds to actively keep a model loaded after last use (via cron pings). 0=disabled.
    keep_alive_period: cron ping interval for keep_alive.
    provider: id in models.providers used to resolve API URL for force-unload calls.
    """

    def __init__(
        self,
        rid: str,
        rtype: str,
        limits: dict[str, int] | None = None,
        alive_time: int = 0,
        keep_alive: int = 0,
        keep_alive_period: int = 0,
        provider: str | None = None,
        monitoring: dict | None = None,
        availability: dict | None = None,
        units: dict | None = None,
        telemetry: dict | None = None,
        devices: list | None = None,
    ) -> None:
        self.id = rid
        self.type = rtype
        self.limits: dict[str, int] = {k: int(v) for k, v in (limits or {}).items()}
        self.devices: list[int] = self.normalize_devices(devices)
        self.used: dict[str, int] = {k: 0 for k in self.limits}
        self.consumers: dict[str, dict[str, int]] = {}
        self.alive_time: int = int(alive_time)
        self.keep_alive: int = int(keep_alive)
        self.keep_alive_period: int = int(keep_alive_period)
        self.provider: str | None = provider
        self.use: bool = True
        self.monitoring: dict = dict(monitoring) if isinstance(monitoring, dict) else {}
        self.availability: dict = dict(availability) if isinstance(availability, dict) else {}
        self.units: dict[str, str] = {
            str(metric): str(unit)
            for metric, unit in (units or {}).items()
        } if isinstance(units, dict) else {}
        self.telemetry: dict = dict(telemetry) if isinstance(telemetry, dict) else {}
        self._sensor_states: dict[str, dict] = {}
        self._availability_state: dict = {
            "source": "estimated",
            "status": "ok",
            "available": {},
            "devices": [],
            "observed_at": None,
            "error": None,
        }
        self._availability_generation = 0
        self._consumer_availability_generations: dict[str, int] = {}
        self._peer_telemetry: dict = {}
        self._peer_loaded_models: list[dict] = []
        # Soft consumers: models still in memory after task release (within alive_time window).
        # Each entry: {consumer_id, resources, released_at, model_id, provider_id}
        self._soft_used: list[dict] = []
        self._lock = asyncio.Lock()

    @staticmethod
    def normalize_devices(devices: list | None) -> list[int]:
        """Return unique non-negative device indices in their configured order."""
        normalized: list[int] = []
        for value in devices or []:
            try:
                index = int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"device index must be an integer: {value!r}") from exc
            if index < 0:
                raise ValueError(f"device index must be non-negative: {index}")
            if index not in normalized:
                normalized.append(index)
        return normalized

    def has_command_availability(self) -> bool:
        """Return whether this resource has a configured command availability probe."""
        return isinstance(self.availability.get("command"), str) and bool(self.availability["command"].strip())

    def availability_configuration(self) -> dict:
        """Return the configured availability probe for internal execution."""
        return dict(self.availability)

    def record_observed_availability(
        self,
        source: str,
        available: dict[str, int | float],
        devices: list[dict] | None = None,
    ) -> None:
        """Store a successful availability observation and start its reservation generation."""
        self._availability_generation += 1
        self._availability_state = {
            "source": source,
            "status": "ok",
            "available": {
                str(metric): float(value)
                for metric, value in available.items()
            },
            "devices": [
                {
                    "device": int(item["device"]),
                    "available": {
                        str(metric): float(value)
                        for metric, value in (item.get("available") or {}).items()
                    },
                }
                for item in (devices or [])
                if isinstance(item, dict) and "device" in item
            ],
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "error": None,
        }

    def record_availability_error(self, source: str, error: str) -> None:
        """Store a failed availability observation while retaining any previous reading."""
        previous = self._availability_state
        self._availability_state = {
            "source": source,
            "status": "error",
            "available": dict(previous.get("available") or {}),
            "devices": [dict(item) for item in (previous.get("devices") or []) if isinstance(item, dict)],
            "observed_at": previous.get("observed_at"),
            "error": error,
        }

    def clear_availability_failure(self, source: str | None = None) -> None:
        """Return to estimated availability when a failed probe no longer applies."""
        state = self._availability_state
        if state.get("status") != "error":
            return
        if source is not None and state.get("source") != source:
            return
        self._availability_state = {
            "source": "estimated",
            "status": "ok",
            "available": {},
            "devices": [],
            "observed_at": None,
            "error": None,
        }

    def availability_snapshot(self) -> dict:
        """Return public availability state without executable configuration."""
        state = dict(self._availability_state)
        if state["source"] == "estimated":
            soft = self._compute_soft_used()
            state["available"] = {
                metric: max(0, int(limit) - int(self.used.get(metric, 0)) - int(soft.get(metric, 0)))
                for metric, limit in self.limits.items()
            }
        devices = [
            {
                "device": int(item.get("device", 0)),
                "available": {
                    str(metric): float(value)
                    for metric, value in (item.get("available") or {}).items()
                },
            }
            for item in state.get("devices") or []
            if isinstance(item, dict)
        ]
        if devices:
            state["devices"] = devices
        else:
            state.pop("devices", None)
        return state

    def telemetry_snapshot(self) -> dict:
        """Return configured safe sensor readings without executable sensor configuration."""
        if self._peer_telemetry:
            return {
                "sensors": [
                    dict(reading)
                    for reading in self._peer_telemetry.get("sensors", [])
                    if isinstance(reading, dict)
                ]
            }
        sensor_ids = self.telemetry.get("sensors")
        if not isinstance(sensor_ids, list):
            return {}
        readings: list[dict] = []
        for sensor_id in sensor_ids:
            normalized_id = str(sensor_id or "").strip()
            if not normalized_id:
                continue
            sensor_config = next(
                (item for item in self.sensor_configurations() if str(item.get("id") or "").strip() == normalized_id),
                None,
            )
            if sensor_config is None:
                continue
            state = self._sensor_states.get(normalized_id, {})
            reading = {
                "id": normalized_id,
                "label": str(sensor_config.get("label") or normalized_id),
                "unit": str(sensor_config.get("unit") or ""),
                "status": str(state.get("status") or "pending"),
                "value": state.get("value"),
                "updated_at": state.get("updated_at"),
                "error": state.get("error"),
            }
            if state.get("devices"):
                reading["devices"] = [
                    dict(item)
                    for item in state["devices"]
                    if isinstance(item, dict)
                ]
            readings.append(reading)
        return {"sensors": readings}

    def record_peer_telemetry(self, telemetry: dict) -> None:
        """Store already-sanitized telemetry received from a compatible resource peer."""
        configured_sensor_ids = {
            str(sensor_id).strip()
            for sensor_id in self.telemetry.get("sensors", [])
            if str(sensor_id).strip()
        }
        remote_readings = telemetry.get("sensors") if isinstance(telemetry, dict) else None
        if not configured_sensor_ids or not isinstance(remote_readings, list):
            self._peer_telemetry = {}
            return
        sensors: list[dict] = []
        for reading in remote_readings:
            if not isinstance(reading, dict) or str(reading.get("id") or "").strip() not in configured_sensor_ids:
                continue
            item = {
                key: reading.get(key)
                for key in ("id", "label", "unit", "status", "value", "updated_at", "error")
            }
            if isinstance(reading.get("devices"), list):
                item["devices"] = [
                    {
                        key: device.get(key)
                        for key in ("device", "value", "status", "alert")
                    }
                    for device in reading["devices"]
                    if isinstance(device, dict)
                ]
            sensors.append(item)
        self._peer_telemetry = {"sensors": sensors}

    def record_peer_loaded_models(self, models: object) -> None:
        """Store already-sanitized loaded-model entries received from a peer."""
        if not isinstance(models, list):
            self._peer_loaded_models = []
            return
        sanitized: list[dict] = []
        for item in models:
            if not isinstance(item, dict):
                continue
            model_id = str(item.get("id") or item.get("model_id") or "").strip()
            if not model_id:
                continue
            entry = {
                "id": model_id,
                "provider": str(item.get("provider") or item.get("provider_id") or "").strip(),
                "resources": {
                    str(metric): int(value)
                    for metric, value in (item.get("resources") or {}).items()
                    if isinstance(value, (int, float))
                },
                "persistent": bool(item.get("persistent")),
                "state": str(item.get("state") or "loaded"),
            }
            if item.get("context_tokens") is not None:
                entry["context_tokens"] = item.get("context_tokens")
            sanitized.append(entry)
        self._peer_loaded_models = sanitized

    def _observed_available_after_reservations(self, metric: str) -> float | None:
        """Return observed capacity less reservations created after that observation."""
        state = self._availability_state
        if state.get("source") not in {"command", "peer"} or state.get("status") != "ok":
            return None
        available = state.get("available") or {}
        if metric not in available:
            return None
        reserved_after_observation = sum(
            int(usage.get(metric, 0))
            for consumer_id, usage in self.consumers.items()
            if self._consumer_availability_generations.get(consumer_id, 0) >= self._availability_generation
        )
        return float(available[metric]) - reserved_after_observation

    @staticmethod
    def _soft_entry_active(entry: dict, now: float) -> bool:
        """Return whether one soft-consumer record still occupies memory."""
        if entry.get("persistent"):
            return True
        expires_at = entry.get("expires_at")
        if expires_at is not None:
            return now < float(expires_at)
        return now - float(entry.get("released_at") or 0) < float(entry.get("alive_time") or 0)

    def _compute_soft_used(self) -> dict[str, int]:
        """Sum resources held by active soft consumers.

        Persistent llama.cpp base reservations count even when the resource
        declares no alive_time or keep_alive window.
        """
        now = time.time()
        total: dict[str, int] = {}
        for entry in self._soft_used:
            if entry.get("persistent") or self._soft_entry_active(entry, now):
                for k, v in entry["resources"].items():
                    total[k] = total.get(k, 0) + v
        return total

    def _matching_soft_consumer(
        self,
        model_id: str,
        required: dict[str, int] | None = None,
        provider_id: str | None = None,
    ) -> dict | None:
        """Return active soft consumer for the same model when it satisfies required usage."""
        mid = str(model_id or "").strip()
        if not mid:
            return None

        req = required or {}
        pid = str(provider_id or "").strip()
        for entry in self.get_active_soft_consumers():
            if str(entry.get("model_id") or "").strip() != mid:
                continue
            if pid and str(entry.get("provider_id") or "").strip() != pid:
                continue
            resources = entry.get("resources") or {}
            if any(int(resources.get(key, 0)) < int(amount) for key, amount in req.items() if int(amount) > 0):
                continue
            return entry
        return None

    def is_available(self, required: dict[str, int] | None = None) -> bool:
        """Return True if requested amounts fit (accounting for alive-time soft usage)."""
        if not self.use:
            return False
        req = required or {}
        for key, amount in req.items():
            need = int(amount)
            if need <= 0:
                continue
            observed = self._observed_available_after_reservations(key)
            if observed is not None:
                if need > observed:
                    return False
                continue
            if self.has_command_availability() or self._availability_state.get("source") == "peer":
                return False
            soft = self._compute_soft_used()
            limit = int(self.limits.get(key, 0))
            used = int(self.used.get(key, 0))
            soft_amount = int(soft.get(key, 0))
            if used + soft_amount + need > limit:
                return False
        return True

    def is_available_for_reuse(
        self,
        required: dict[str, int] | None = None,
        model_id: str = "",
        provider_id: str | None = None,
    ) -> bool:
        """Return True when the same warm model can be reused without unloading it."""
        if not self.use:
            return False
        req = required or {}
        match = self._matching_soft_consumer(model_id, req, provider_id)
        if match is None:
            return False

        availability_source = self._availability_state.get("source")
        if availability_source == "peer":
            return self._availability_state.get("status") == "ok"
        if availability_source == "command" and self._availability_state.get("status") == "ok":
            return True

        soft = self._compute_soft_used()
        matched_resources = match.get("resources") or {}
        for key, amount in req.items():
            need = int(amount)
            if need <= 0:
                continue
            limit = int(self.limits.get(key, 0))
            used = int(self.used.get(key, 0))
            soft_amount = int(soft.get(key, 0)) - int(matched_resources.get(key, 0))
            if used + max(0, soft_amount) + need > limit:
                return False
        return True

    def is_available_after_unload(self, required: dict[str, int] | None = None) -> bool:
        """Return True if amounts fit assuming all soft consumers are force-unloaded."""
        if not self.use:
            return False
        req = required or {}
        measured = self.has_command_availability() or self._availability_state.get("source") in {
            "command",
            "peer",
        }
        if measured:
            if self._availability_state.get("status") != "ok":
                return False
            soft = self._compute_soft_used()
            for key, amount in req.items():
                need = int(amount)
                if need <= 0:
                    continue
                observed = self._observed_available_after_reservations(key)
                if observed is None:
                    available = self._availability_state.get("available") or {}
                    if key not in available:
                        return False
                    observed = float(available[key])
                if need > observed + int(soft.get(key, 0)):
                    return False
            return True
        for key, amount in req.items():
            need = int(amount)
            if need <= 0:
                continue
            limit = int(self.limits.get(key, 0))
            used = int(self.used.get(key, 0))
            if used + need > limit:
                return False
        return True

    def get_active_soft_consumers(self) -> list[dict]:
        """Return soft consumers still within their retention window.

        Persistent consumers (a managed llama.cpp base reservation) stay active
        even on a resource that declares no alive_time or keep_alive window.
        """
        persistent = [entry for entry in self._soft_used if entry.get("persistent")]
        if not self.alive_time and not self.keep_alive:
            return persistent
        now = time.time()
        return [
            entry for entry in self._soft_used
            if entry.get("persistent") or self._soft_entry_active(entry, now)
        ]

    def has_reusable_soft_consumer(
        self,
        model_id: str,
        required: dict[str, int] | None = None,
        provider_id: str | None = None,
    ) -> bool:
        """Return True when the same model is still present as a compatible soft consumer."""
        return self._matching_soft_consumer(model_id, required, provider_id) is not None

    def clear_soft_consumer(self, model_id: str, provider_id: str | None = None) -> None:
        """Remove soft consumer entry for a model (after force-unload)."""
        pid = str(provider_id or "").strip()
        self._soft_used = [
            entry for entry in self._soft_used
            if entry.get("model_id") != model_id
            or (pid and str(entry.get("provider_id") or "").strip() != pid)
        ]

    def add_soft_consumer(
        self,
        resources: dict[str, int],
        model_id: str,
        provider_id: str,
        *,
        persistent: bool = False,
        released_at: float | None = None,
        expires_at: float | None = None,
    ) -> None:
        """Record a model that occupies resources outside an active task reservation."""
        self.clear_soft_consumer(model_id, provider_id)
        now = time.time()
        released = now if released_at is None else float(released_at)
        if not persistent and expires_at is None:
            expires_at = released + max(self.alive_time, self.keep_alive)
        self._soft_used.append({
            "consumer_id": f"{provider_id}:{model_id}",
            "resources": {key: int(value) for key, value in resources.items() if int(value) > 0},
            "released_at": released,
            "expires_at": expires_at,
            "model_id": model_id,
            "provider_id": provider_id,
            "persistent": persistent,
        })

    def sensor_configurations(self) -> list[dict]:
        """Return configured sensor definitions for this resource."""
        sensors = self.monitoring.get("sensors")
        return [dict(sensor) for sensor in sensors if isinstance(sensor, dict)] if isinstance(sensors, list) else []

    def set_sensor_state(self, sensor_id: str, state: dict) -> None:
        """Store the latest serializable runtime state for one monitored sensor."""
        self._sensor_states[sensor_id] = dict(state)

    def sensor_snapshot(self) -> dict:
        """Return public monitoring settings and latest state without executable commands."""
        sensors: list[dict] = []
        for config in self.sensor_configurations():
            sensor_id = str(config.get("id") or "").strip()
            if not sensor_id:
                continue
            threshold = config.get("threshold")
            state = self._sensor_states.get(sensor_id, {})
            item = {
                "id": sensor_id,
                "label": str(config.get("label") or sensor_id),
                "unit": str(config.get("unit") or ""),
                "status": str(state.get("status") or "pending"),
                "value": state.get("value"),
                "updated_at": state.get("updated_at"),
                "error": state.get("error"),
                "alert": bool(state.get("alert")),
            }
            if state.get("devices"):
                item["devices"] = [
                    dict(device)
                    for device in state["devices"]
                    if isinstance(device, dict)
                ]
            if isinstance(threshold, dict):
                item["threshold"] = {
                    "operator": str(threshold.get("operator") or "above"),
                    "value": threshold.get("value"),
                }
            sensors.append(item)
        return {
            "poll_interval": self.monitoring.get("poll_interval"),
            "sensors": sensors,
        }


    async def reserve_blind(
        self,
        required: dict[str, int] | None = None,
        consumer_id: str = "",
        model_id: str | None = None,
        provider_id: str | None = None,
    ) -> None:
        """Blindly reserve amounts without availability checks."""
        req = required or {}
        cid = consumer_id.strip()
        mid = str(model_id or "").strip()
        async with self._lock:
            if mid and self._matching_soft_consumer(mid, req, provider_id) is not None:
                self.clear_soft_consumer(mid, provider_id)
            for key, amount in req.items():
                inc = int(amount)
                if inc <= 0:
                    continue
                self.used[key] = int(self.used.get(key, 0)) + inc
                if cid:
                    by_consumer = self.consumers.setdefault(cid, {})
                    by_consumer[key] = int(by_consumer.get(key, 0)) + inc
                    self._consumer_availability_generations[cid] = self._availability_generation

    def available_after_unloading_others(
        self,
        required: dict[str, int] | None = None,
        model_id: str = "",
        provider_id: str | None = None,
    ) -> bool:
        """Return True if the requirement fits after evicting idle models except this one."""
        if not self.use:
            return False
        req = required or {}
        if self.has_command_availability() or self._availability_state.get("source") == "peer":
            return self.is_available(req)
        soft = self._compute_soft_used()
        own = self._matching_soft_consumer(model_id, None, provider_id)
        own_resources = (own or {}).get("resources") or {}
        for key, amount in req.items():
            need = int(amount)
            if need <= 0:
                continue
            limit = int(self.limits.get(key, 0))
            used = int(self.used.get(key, 0))
            other_soft = int(soft.get(key, 0)) - int(own_resources.get(key, 0))
            if used + max(0, other_soft) + need > limit:
                return False
        return True

    async def reserve_active(
        self,
        required: dict[str, int] | None = None,
        consumer_id: str = "",
    ) -> None:
        """Reserve amounts for an active request without clearing a warm soft consumer."""
        req = required or {}
        cid = consumer_id.strip()
        async with self._lock:
            for key, amount in req.items():
                inc = int(amount)
                if inc <= 0:
                    continue
                self.used[key] = int(self.used.get(key, 0)) + inc
                if cid:
                    by_consumer = self.consumers.setdefault(cid, {})
                    by_consumer[key] = int(by_consumer.get(key, 0)) + inc
                    self._consumer_availability_generations[cid] = self._availability_generation

    async def release(
        self,
        reserved: dict[str, int] | None = None,
        consumer_id: str = "",
        model_id: str | None = None,
        provider_id: str | None = None,
        persistent: bool = False,
    ) -> None:
        """Release previously reserved amounts. Adds to soft-used tracking if alive_time > 0."""
        req = reserved or {}
        cid = consumer_id.strip()
        async with self._lock:
            for key, amount in req.items():
                dec = int(amount)
                if dec <= 0:
                    continue
                self.used[key] = max(0, int(self.used.get(key, 0)) - dec)
                if cid and cid in self.consumers:
                    by_consumer = self.consumers[cid]
                    by_consumer[key] = max(0, int(by_consumer.get(key, 0)) - dec)
                    if by_consumer[key] == 0:
                        by_consumer.pop(key, None)
            if cid and cid in self.consumers and not self.consumers[cid]:
                self.consumers.pop(cid, None)
                self._consumer_availability_generations.pop(cid, None)
            # Track soft consumer - Ollama keeps the model for keep_alive, otherwise alive_time.
            mid = (model_id or "").strip()
            pid = str(provider_id or "").strip()
            if (persistent or self.alive_time > 0 or self.keep_alive > 0) and req and mid:
                now = time.time()
                retention = max(self.alive_time, self.keep_alive)
                # Refresh existing entry so timestamps reflect the latest release
                self._soft_used = [
                    entry for entry in self._soft_used
                    if entry.get("model_id") != mid
                    or (pid and str(entry.get("provider_id") or "").strip() != pid)
                ]
                self._soft_used.append({
                    "consumer_id": cid,
                    "resources": {k: int(v) for k, v in req.items() if int(v) > 0},
                    "released_at": now,
                    "expires_at": None if persistent else now + retention,
                    "model_id": mid,
                    "provider_id": pid,
                    "persistent": persistent,
                })

    def snapshot(self) -> dict:
        """Return serializable runtime state for UI/API."""
        consumers = [
            {"id": cid, "usage": dict(usage)}
            for cid, usage in sorted(self.consumers.items())
        ]
        soft = self._compute_soft_used()
        total_used = {
            metric: int(self.used.get(metric, 0)) + int(soft.get(metric, 0))
            for metric in set(self.used) | set(soft)
        }
        now = time.time()
        soft_consumers = []
        for entry in self.get_active_soft_consumers():
            if entry.get("persistent"):
                expires_in = None
            elif entry.get("expires_at") is not None:
                expires_in = max(0, round(float(entry["expires_at"]) - now))
            else:
                expires_in = max(0, round(self.alive_time - (now - entry["released_at"])))
            soft_consumers.append({
                "model_id": entry["model_id"],
                "provider_id": entry.get("provider_id", ""),
                "resources": entry["resources"],
                "expires_in": expires_in,
                "persistent": bool(entry.get("persistent")),
            })
        return {
            "id": self.id,
            "type": self.type,
            "devices": list(self.devices),
            "use": self.use,
            "limits": dict(self.limits),
            "units": dict(self.units),
            "used": dict(self.used),
            "total_used": total_used,
            "soft_used": soft,
            "consumers": consumers,
            "soft_consumers": soft_consumers,
            "monitoring": self.sensor_snapshot(),
            "availability": self.availability_snapshot(),
            "telemetry": self.telemetry_snapshot(),
            "peer_loaded_models": [dict(item) for item in self._peer_loaded_models],
        }
