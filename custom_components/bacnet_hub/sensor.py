from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List

from bacpypes3.apdu import ErrorRejectAbortNack
from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .const import (
    CONF_ADDRESS,
    CONF_INSTANCE,
    DOMAIN,
    POINT_MISSING_KEY,
    client_iam_signal,
    hub_display_name,
    published_observer_is_config,
    published_observer_platform,
)
from .alarms import KEY_ALARM_MONITOR, AlarmMonitor, BacnetDeviceActiveAlarms
from .client_point_entities import BacnetClientPointSensor
from .client_updates import entry_client_updates
from .device_health import (
    BacnetDevicePointCount,
    async_clear_device_health,
    async_update_device_health,
    setup_device_entities,
)
from .helpers.tasks import create_logged_task
from .metadata import KEY_METADATA_SYNC, MetadataSync
from .point_overrides import apply_overrides, entry_overrides
from .protocol.reads import device_reader
from .protocol.throttle import PeerSilentError
from .sensor_entities import (
    BacnetClientDetailSensor,
    BacnetHubDetailSensor,
    BacnetPublishedSensor,
)
from .client_runtime import (
    CLIENT_DIAGNOSTIC_FIELDS,
    CLIENT_REDISCOVERY_INTERVAL,
    HUB_DIAGNOSTIC_FIELDS,
    HUB_DIAGNOSTIC_SCAN_INTERVAL,
    NETWORK_DIAGNOSTIC_KEYS,
    _client_cache_get,
    _client_cache_set,
    _client_cov_signal,
    _client_cov_unsupported,
    _client_id,
    _client_points_get,
    _client_points_set,
    _client_points_signal,
    _client_rescan_signal,
    _entry_points_signal,
    _hub_diag_signal,
    _point_platform,
    _safe_text,
    _supported_point_type,
    _to_int,
)
from .client_runtime import (
    PartialPointRead,
    _discover_remote_clients,
    _read_client_object_list,
    _read_client_point_payloads,
    _refresh_client_cache,
)

_LOGGER = logging.getLogger(__name__)

# Device data that changes with a firmware update.
_FIRMWARE_KEYS = ("firmware_revision", "application_software_version")
CLIENT_IAM_CACHE_KEY = "client_iam_cache"
CLIENT_SCAN_MAX_PARALLEL = 4
# A point import that failed transiently is retried for that device after
# this delay, doubled per further failure up to the maximum; a successful
# import resets it.
CLIENT_IMPORT_RETRY_MIN_SECONDS = 10.0
CLIENT_IMPORT_RETRY_MAX_SECONDS = 900.0


class _ClientPointImportTransientError(RuntimeError):
    """Point import temporarily unavailable (e.g. stale client endpoint).

    ``entities`` are the entities of points read before it stopped.
    """

    def __init__(self, message: str, entities: list[SensorEntity] | None = None) -> None:
        super().__init__(message)
        self.entities = entities or []


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities):
    data = hass.data[DOMAIN]
    published: List[Dict[str, Any]] = data.get("published", {}).get(entry.entry_id, []) or []
    merged = {**(entry.data or {}), **(entry.options or {})}
    hub_instance = merged.get(CONF_INSTANCE, 0)
    hub_address = merged.get(CONF_ADDRESS, "")
    hub_name = hub_display_name(hub_instance)

    hub_entities: List[SensorEntity] = []
    for key, label in HUB_DIAGNOSTIC_FIELDS:
        hub_entities.append(
            BacnetHubDetailSensor(
                hass=hass,
                entry_id=entry.entry_id,
                merged=merged,
                key=key,
                label=label,
            )
        )
    if hub_entities:
        async_add_entities(hub_entities)

    server = data.get("servers", {}).get(entry.entry_id)
    platform_server_ref = server
    bg_tasks: set[asyncio.Task] = set()
    known_client_instances: set[int] = set()
    client_targets: dict[str, tuple[int, str]] = {}
    client_network_port_hints: dict[str, int] = {}
    client_added_field_keys: dict[str, set[tuple[str, str]]] = {}
    client_added_point_keys: dict[str, set[str]] = {}
    rescan_not_before_ts: float = 0.0
    # Devices whose I-Am is being processed (single flight per device), and
    # the address of an I-Am that arrived meanwhile.
    client_iam_running: set[int] = set()
    client_iam_pending: dict[int, str] = {}
    import_retry_delay: dict[int, float] = {}
    import_retry_unsubs: dict[int, Any] = {}
    # databaseRevision of each device's last import that read every listed
    # point; an unchanged revision spares a rescan the object list.
    imported_database_revision: dict[int, int] = {}

    def _is_current_server_ref() -> bool:
        current = hass.data.get(DOMAIN, {}).get("servers", {}).get(entry.entry_id)
        return current is platform_server_ref

    def _start_bg_task(coro: Any) -> None:
        create_logged_task(
            hass,
            coro,
            logger=_LOGGER,
            message="Client discovery background task",
            task_set=bg_tasks,
            entry=entry,
        )

    @callback
    def _cancel_bg_tasks() -> None:
        for task in list(bg_tasks):
            if not task.done():
                task.cancel()
        bg_tasks.clear()

    entry.async_on_unload(_cancel_bg_tasks)

    @callback
    def _cancel_import_retries() -> None:
        for unsub in import_retry_unsubs.values():
            unsub()
        import_retry_unsubs.clear()

    entry.async_on_unload(_cancel_import_retries)

    metadata = MetadataSync(hass, entry.entry_id)
    data.setdefault(KEY_METADATA_SYNC, {})[entry.entry_id] = metadata
    entry.async_on_unload(metadata.stop)
    alarms = AlarmMonitor(hass, entry.entry_id)
    data.setdefault(KEY_ALARM_MONITOR, {})[entry.entry_id] = alarms
    entry.async_on_unload(alarms.stop)

    def _schedule_import_retry(instance: int, err: BaseException) -> None:
        """Retry a transiently failed point import with backoff per device."""
        if instance in import_retry_unsubs:
            return
        delay = import_retry_delay.get(instance, CLIENT_IMPORT_RETRY_MIN_SECONDS)
        cause = err.__cause__
        if isinstance(cause, PeerSilentError):
            # Not sent: the backoff stays; retry once the device may be asked.
            delay = max(delay, cause.retry_after)
        else:
            import_retry_delay[instance] = min(delay * 2, CLIENT_IMPORT_RETRY_MAX_SECONDS)

        @callback
        def _retry_due(_now: Any) -> None:
            import_retry_unsubs.pop(instance, None)
            if _is_current_server_ref():
                _start_bg_task(_scan_and_add_new_clients(instance))

        import_retry_unsubs[instance] = async_call_later(hass, delay, _retry_due)
        _LOGGER.debug(
            "Point import of client %s failed transiently; retrying in %.0f s", instance, delay
        )

    def _import_succeeded(instance: int) -> None:
        import_retry_delay.pop(instance, None)
        unsub = import_retry_unsubs.pop(instance, None)
        if unsub is not None:
            unsub()

    def _client_entities(
        client_instance: int,
        client_address: str,
        include_network: bool = False,
    ) -> list[SensorEntity]:
        client_id = _client_id(int(client_instance))
        prev_instance, prev_address = client_targets.get(
            client_id,
            (int(client_instance), str(client_address)),
        )
        merged_address = str(client_address or "").strip() or str(prev_address or "").strip()
        client_targets[client_id] = (int(prev_instance), merged_address)
        client_network_port_hints.setdefault(client_id, 1)
        added_keys = client_added_field_keys.setdefault(client_id, set())

        client_entities: list[SensorEntity] = []
        for key, label in CLIENT_DIAGNOSTIC_FIELDS:
            source = "network" if key in NETWORK_DIAGNOSTIC_KEYS else "device"
            if source == "network" and not include_network:
                continue
            field_key = (source, key)
            if field_key in added_keys:
                continue
            client_entities.append(
                BacnetClientDetailSensor(
                    hass=hass,
                    entry_id=entry.entry_id,
                    client_id=client_id,
                    client_instance=client_instance,
                    key=key,
                    label=label,
                    source=source,
                )
            )
            added_keys.add(field_key)
        return client_entities

    def _client_point_entities(
        client_instance: int,
        client_id: str,
        point_cache: dict[str, dict[str, Any]],
    ) -> list[SensorEntity]:
        added = client_added_point_keys.setdefault(client_id, set())
        entities_to_add: list[SensorEntity] = []
        for point_key in sorted(point_cache):
            if point_key in added:
                continue
            point_payload = dict(point_cache.get(point_key, {}) or {})
            if _point_platform(point_payload) != "sensor":
                continue
            entities_to_add.append(
                BacnetClientPointSensor(
                    hass=hass,
                    entry_id=entry.entry_id,
                    client_id=client_id,
                    client_instance=int(client_instance),
                    point_key=point_key,
                )
            )
            added.add(point_key)
        return entities_to_add

    async def _import_client_points(
        client_instance: int,
        client_address: str,
        only_new: bool = True,
    ) -> list[SensorEntity]:
        live_server = hass.data.get(DOMAIN, {}).get("servers", {}).get(entry.entry_id)
        app = getattr(live_server, "app", None) if live_server is not None else None
        if app is None:
            return []

        instance = int(client_instance)
        client_id = _client_id(instance)
        address = str(client_address or "").strip()
        if not address:
            _, fallback_address = client_targets.get(client_id, (instance, ""))
            address = str(fallback_address or "").strip()
        if not address:
            return []

        point_cache = _client_points_get(hass, entry.entry_id, client_id)
        existing_point_keys = set(point_cache.keys()) if only_new else set()
        database_revision = _to_int(
            _client_cache_get(hass, entry.entry_id, client_id).get("database_revision")
        )
        if (
            only_new
            and database_revision is not None
            and imported_database_revision.get(instance) == database_revision
        ):
            _LOGGER.debug("Object list of client %s unchanged; import skipped", instance)
            return _client_point_entities(instance, client_id, point_cache)

        try:
            read_list = await _read_client_object_list(app, address, instance)
        except (ErrorRejectAbortNack, Exception) as err:
            _LOGGER.debug(
                "Client object-list read failed for %s (%s)",
                instance,
                address,
                exc_info=True,
            )
            raise _ClientPointImportTransientError(
                f"object-list read failed for {instance} ({address})"
            ) from err
        object_list = read_list.points
        _client_cache_set(hass, entry.entry_id, client_id, {"object_list_size": read_list.size})
        # Objects isolated by failed batch reads get another chance now.
        device_reader(app, address).reset_quarantine()
        if read_list.network_port is not None:
            client_network_port_hints[client_id] = read_list.network_port
        if not object_list:
            _LOGGER.debug("No client object-list entries for %s (%s)", instance, address)
            if point_cache:
                raise _ClientPointImportTransientError(
                    f"object-list empty for {instance} ({address})"
                )
            return []

        payload: dict[str, dict[str, Any]] = {}
        stopped: PartialPointRead | None = None
        per_type_counts: dict[str, int] = {}
        read_candidates = 0
        reads_to_run: list[tuple[str, int]] = []
        listed_point_keys: set[str] = set()
        for object_type, object_instance in object_list:
            supported = _supported_point_type(object_type)
            if not supported:
                continue
            type_slug, canonical_type = supported
            point_key = f"{type_slug}_{int(object_instance)}"
            listed_point_keys.add(point_key)
            was_missing = bool((point_cache.get(point_key) or {}).get(POINT_MISSING_KEY))
            if only_new and point_key in existing_point_keys and not was_missing:
                continue
            read_candidates += 1
            reads_to_run.append((canonical_type, int(object_instance)))

        # Objects the device no longer lists: flag them so their entities stop
        # subscribing and bacnet_hub.remove_missing_points can drop them.
        missing_payload: dict[str, dict[str, Any]] = {}
        for point_key, raw_point in point_cache.items():
            if point_key in listed_point_keys or (raw_point or {}).get(POINT_MISSING_KEY):
                continue
            point = dict(raw_point or {})
            point[POINT_MISSING_KEY] = True
            point["_cov_unavailable"] = True
            point["_cov_unavailable_reason"] = "object_missing"
            missing_payload[str(point_key)] = point
        if missing_payload:
            _LOGGER.info(
                "Client %s no longer lists %d imported point(s)",
                instance,
                len(missing_payload),
            )
            _LOGGER.debug("Client %s no longer lists %s", instance, sorted(missing_payload))
            _client_points_set(hass, entry.entry_id, client_id, missing_payload)
            async_dispatcher_send(hass, _client_points_signal(entry.entry_id, client_id))

        if reads_to_run:
            try:
                payload = await _read_client_point_payloads(app, address, instance, reads_to_run)
            except PartialPointRead as err:
                # Keep what was read; the retry reads the rest.
                stopped = err
                payload = err.payloads
            except (ErrorRejectAbortNack, Exception) as err:
                _LOGGER.debug(
                    "Client point read failed for %s (%s)", instance, address, exc_info=True
                )
                raise _ClientPointImportTransientError(
                    f"point read failed for {instance} ({address})"
                ) from err
        for point in payload.values():
            type_slug = str(point.get("type_slug") or "").strip() or "unknown"
            per_type_counts[type_slug] = int(per_type_counts.get(type_slug, 0)) + 1

        if database_revision is not None and len(payload) == read_candidates:
            imported_database_revision[instance] = database_revision
        apply_overrides(payload, instance, entry_overrides(entry.options))

        if not payload:
            if stopped is not None:
                raise _ClientPointImportTransientError(
                    f"point read stopped for {instance}"
                ) from stopped
            if read_candidates > 0:
                _LOGGER.debug("Client point import yielded no payload for %s (%s)", instance, address)
            return []

        _LOGGER.debug(
            "Imported %d client points for %s (%s): %s",
            len(payload),
            instance,
            address,
            per_type_counts,
        )

        _client_points_set(hass, entry.entry_id, client_id, payload)
        metadata.device_imported(client_id)
        alarms.device_imported(client_id)
        async_dispatcher_send(hass, _client_points_signal(entry.entry_id, client_id))
        async_dispatcher_send(hass, _entry_points_signal(entry.entry_id), {"client_id": client_id})
        entities = _client_point_entities(
            instance, client_id, _client_points_get(hass, entry.entry_id, client_id)
        )
        if stopped is not None:
            raise _ClientPointImportTransientError(
                f"point read stopped for {instance}", entities
            ) from stopped
        return entities

    def _update_client_point_addresses(client_id: str, client_address: str) -> bool:
        address = str(client_address or "").strip()
        if not address:
            return False
        point_cache = _client_points_get(hass, entry.entry_id, client_id)
        if not point_cache:
            return False

        updated_payload: dict[str, dict[str, Any]] = {}
        for point_key, raw_point in point_cache.items():
            point = dict(raw_point or {})
            if str(point.get("client_address") or "").strip() == address:
                continue
            point["client_address"] = address
            updated_payload[str(point_key)] = point

        if not updated_payload:
            return False
        _client_points_set(hass, entry.entry_id, client_id, updated_payload)
        async_dispatcher_send(hass, _client_points_signal(entry.entry_id, client_id))
        async_dispatcher_send(hass, _entry_points_signal(entry.entry_id), {"client_id": client_id})
        return True

    async def _process_client_iam(client_instance: int, client_address: str) -> None:
        if not _is_current_server_ref():
            return
        instance = int(client_instance)
        address = str(client_address or "").strip()
        if not address:
            return
        # One run per device at a time: a rescan reaches a device both through
        # its I-Am and through the scan loop. An I-Am from another address
        # that arrives meanwhile is processed right after the running pass.
        if instance in client_iam_running:
            _LOGGER.debug("Client %s is already being processed; skipping", instance)
            client_iam_pending[instance] = address
            return
        client_iam_running.add(instance)
        try:
            while True:
                await _process_client_iam_once(instance, address)
                pending = client_iam_pending.pop(instance, None)
                if pending is None or pending == address:
                    break
                address = pending
        finally:
            client_iam_running.discard(instance)
            client_iam_pending.pop(instance, None)

    def _reset_client_capabilities(client_id: str, address: str) -> None:
        """A device back online or with new firmware may answer COV and
        ReadPropertyMultiple differently: forget what it answered before."""
        _LOGGER.debug("Forgetting the learned capabilities of %s", client_id)
        _client_cov_unsupported(hass, entry.entry_id, client_id).clear()
        live_server = hass.data.get(DOMAIN, {}).get("servers", {}).get(entry.entry_id)
        app = getattr(live_server, "app", None) if live_server is not None else None
        if app is not None:
            device_reader(app, address).reset()
        updates = entry_client_updates(hass, entry.entry_id).get(client_id)
        if updates is not None:
            updates.reset_cov()
        alarms.reset(client_id)

    async def _process_client_iam_once(instance: int, address: str) -> None:
        new_entities: list[SensorEntity] = []
        if instance not in known_client_instances:
            known_client_instances.add(instance)
            new_entities.extend(_client_entities(instance, address, include_network=False))
        else:
            _client_entities(instance, address, include_network=False)

        client_id = _client_id(instance)
        cache_before = _client_cache_get(hass, entry.entry_id, client_id)
        was_online = bool(cache_before.get("online", False))
        point_cache_before = _client_points_get(hass, entry.entry_id, client_id)
        had_existing_points = bool(point_cache_before)
        had_cov_unavailable_points = any(
            bool(dict(raw_point or {}).get("_cov_unavailable", False))
            for raw_point in point_cache_before.values()
        )
        firmware_before = tuple(cache_before.get(key) for key in _FIRMWARE_KEYS)
        await _refresh_client_cache(
            hass=hass,
            entry_id=entry.entry_id,
            client_id=client_id,
            client_instance=instance,
            client_address=address,
            network_port_hints=client_network_port_hints,
            client_targets=client_targets,
            force=True,
        )
        _, latest_address = client_targets.get(client_id, (instance, address))
        cache = _client_cache_get(hass, entry.entry_id, client_id)
        is_online = bool(cache.get("online", False))
        if had_existing_points and is_online and (
            not was_online or firmware_before != tuple(cache.get(key) for key in _FIRMWARE_KEYS)
        ):
            _reset_client_capabilities(client_id, latest_address)
        should_force_point_refresh = (
            (had_existing_points and not was_online and is_online)
            or had_cov_unavailable_points
        )
        if should_force_point_refresh:
            _LOGGER.debug(
                "Forcing full point refresh for %s (%s): was_online=%s is_online=%s cov_unavailable=%s",
                instance,
                latest_address,
                was_online,
                is_online,
                had_cov_unavailable_points,
            )
        network_port_before = client_network_port_hints.get(client_id)
        try:
            imported_point_entities = await _import_client_points(
                instance,
                latest_address,
                only_new=not should_force_point_refresh,
            )
            new_entities.extend(imported_point_entities)
            _import_succeeded(instance)
        except _ClientPointImportTransientError as err:
            new_entities.extend(err.entities)
            _schedule_import_retry(instance, err)
        except (ErrorRejectAbortNack, Exception):
            _LOGGER.debug(
                "Client point import failed for %s (%s)",
                instance,
                latest_address,
                exc_info=True,
            )
        if client_network_port_hints.get(client_id) != network_port_before:
            # The object list named the device's network-port object; read
            # its data now instead of at the next refresh.
            await _refresh_client_cache(
                hass=hass,
                entry_id=entry.entry_id,
                client_id=client_id,
                client_instance=instance,
                client_address=latest_address,
                network_port_hints=client_network_port_hints,
                client_targets=client_targets,
                force=True,
            )
            cache = _client_cache_get(hass, entry.entry_id, client_id)
        if bool(cache.get("has_network_object")):
            new_entities.extend(_client_entities(instance, latest_address, include_network=True))

        _update_client_point_addresses(client_id, latest_address)
        if new_entities:
            async_add_entities(new_entities)
        async_dispatcher_send(hass, _client_cov_signal(entry.entry_id, client_id))

    @callback
    def _on_client_iam(payload: dict[str, Any] | None = None) -> None:
        data = payload or {}
        instance = _to_int(data.get("instance"))
        address = _safe_text(data.get("address"))
        if instance is None or not address:
            return
        _LOGGER.debug("Received client I-Am signal: instance=%s address=%s", instance, address)
        _start_bg_task(_process_client_iam(int(instance), str(address)))

    unsub_iam = async_dispatcher_connect(hass, client_iam_signal(entry.entry_id), _on_client_iam)
    entry.async_on_unload(unsub_iam)

    cached_iam = dict(
        (
            hass.data.get(DOMAIN, {})
            .get(CLIENT_IAM_CACHE_KEY, {})
            .get(entry.entry_id, {})
        )
        or {}
    )
    if cached_iam:
        # In the background: importing many points must not hold up the
        # platform setup (and with it Home Assistant's start).
        _LOGGER.debug("Applying %d cached I-Am entries for %s", len(cached_iam), entry.entry_id)
        replay_slots = asyncio.Semaphore(CLIENT_SCAN_MAX_PARALLEL)

        async def _replay_cached_iam(instance: int, address: str) -> None:
            async with replay_slots:
                await _process_client_iam(instance, address)

        for instance_key, address_raw in sorted(cached_iam.items(), key=lambda item: str(item[0])):
            instance = _to_int(instance_key)
            address = _safe_text(address_raw)
            if instance is None or not address:
                continue
            _start_bg_task(_replay_cached_iam(int(instance), str(address)))

    @callback
    def _on_client_rescan(payload: dict[str, Any] | None = None) -> None:
        nonlocal rescan_not_before_ts
        if not _is_current_server_ref():
            return
        now = asyncio.get_running_loop().time()
        if now < rescan_not_before_ts:
            return
        rescan_not_before_ts = now + 10.0

        data = payload or {}
        target_instance = _to_int(data.get("instance"))
        _start_bg_task(_scan_and_add_new_clients(target_instance))

    unsub_rescan_signal = async_dispatcher_connect(
        hass,
        _client_rescan_signal(entry.entry_id),
        _on_client_rescan,
    )
    entry.async_on_unload(unsub_rescan_signal)

    discovered_clients = await _discover_remote_clients(server)

    discovered_by_instance: dict[int, str] = {}
    for client_instance, client_address in discovered_clients:
        discovered_by_instance[int(client_instance)] = str(client_address)
    _LOGGER.debug(
        "Initial client discovery found %d clients: %s",
        len(discovered_by_instance),
        sorted(discovered_by_instance.items()),
    )

    client_initial_entities: list[SensorEntity] = []
    for client_instance, client_address in discovered_by_instance.items():
        known_client_instances.add(int(client_instance))
        for client_entity in _client_entities(client_instance, client_address, include_network=False):
            client_initial_entities.append(client_entity)

    async def _scan_and_add_new_clients(target_instance: int | None = None) -> None:
        if not _is_current_server_ref():
            return
        live_server = hass.data.get(DOMAIN, {}).get("servers", {}).get(entry.entry_id)
        scan_clients = await _discover_remote_clients(live_server)

        discovered_map: dict[int, str] = {}
        for client_instance, client_address in scan_clients:
            discovered_map[int(client_instance)] = str(client_address)
        _LOGGER.debug(
            "Periodic client discovery found %d clients (target_instance=%s): %s",
            len(discovered_map),
            target_instance,
            sorted(discovered_map.items()),
        )

        sem = asyncio.Semaphore(CLIENT_SCAN_MAX_PARALLEL)

        async def _process_one(client_instance: int, client_address: str) -> None:
            async with sem:
                try:
                    await _process_client_iam(int(client_instance), str(client_address))
                except (ErrorRejectAbortNack, Exception):
                    _LOGGER.debug(
                        "Periodic client scan processing failed for %s (%s)",
                        client_instance,
                        client_address,
                        exc_info=True,
                    )

        coros = [
            _process_one(int(client_instance), str(client_address))
            for client_instance, client_address in discovered_map.items()
            if target_instance is None or int(client_instance) == int(target_instance)
        ]
        if coros:
            results = await asyncio.gather(*coros, return_exceptions=True)
            for result in results:
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, BaseException):
                    _LOGGER.debug("Periodic client scan task failed", exc_info=result)

    @callback
    def _schedule_rescan(_now) -> None:
        _start_bg_task(_scan_and_add_new_clients())

    if client_initial_entities:
        async_add_entities(client_initial_entities)

    published_entities: list[SensorEntity] = []
    for m in published:
        if published_observer_platform(dict(m or {})) != "sensor":
            continue
        ent_id = m.get("entity_id")
        if not ent_id:
            continue
        instance = int(m.get("instance", 0))
        source_attr = m.get("source_attr")
        read_attr = m.get("read_attr")
        units = m.get("units")
        friendly = m.get("friendly_name")
        name = f"(AV-{instance}) {friendly}"
        published_entities.append(
            BacnetPublishedSensor(
                hass=hass,
                entry_id=entry.entry_id,
                hub_instance=hub_instance,
                hub_address=hub_address,
                hub_name=hub_name,
                source_entity_id=ent_id,
                instance=instance,
                name=name,
                source_attr=source_attr,
                read_attr=read_attr,
                configured_unit=units,
                is_config=published_observer_is_config(dict(m or {})),
            )
        )
    if published_entities:
        async_add_entities(published_entities)

    setup_device_entities(
        hass,
        entry,
        async_add_entities,
        lambda client_id, client_instance: [
            *(
                BacnetDevicePointCount(hass, entry.entry_id, client_id, client_instance, key)
                for key in ("cov_subscriptions", "polled_points")
            ),
            BacnetDeviceActiveAlarms(hass, entry.entry_id, client_id, client_instance),
        ],
    )
    entry.async_on_unload(lambda: async_clear_device_health(hass, entry.entry_id))

    @callback
    def _schedule_hub_diag_refresh(_now) -> None:
        async_dispatcher_send(hass, _hub_diag_signal(entry.entry_id))
        async_update_device_health(hass, entry.entry_id)

    unsub_hub_diag = async_track_time_interval(
        hass,
        _schedule_hub_diag_refresh,
        HUB_DIAGNOSTIC_SCAN_INTERVAL,
    )
    entry.async_on_unload(unsub_hub_diag)
    async_dispatcher_send(hass, _hub_diag_signal(entry.entry_id))

    async def _initial_client_refresh() -> None:
        await asyncio.sleep(5)
        try:
            await _scan_and_add_new_clients()
        except (ErrorRejectAbortNack, Exception):
            _LOGGER.debug("Initial client refresh failed", exc_info=True)

    _start_bg_task(_initial_client_refresh())

    unsub_rescan = async_track_time_interval(hass, _schedule_rescan, CLIENT_REDISCOVERY_INTERVAL)
    entry.async_on_unload(unsub_rescan)



