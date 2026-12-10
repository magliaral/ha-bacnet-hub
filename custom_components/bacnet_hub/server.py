from __future__ import annotations

import asyncio
import errno
import logging
import re
import socket
import time
from typing import Any, Dict, Iterable, Optional

from bacpypes3.app import Application
from bacpypes3.errors import ExecutionError
from bacpypes3.pdu import Address, IPv4Address
from bacpypes3.vendor import get_vendor_info
from bacpypes3.object import ObjectType, PropertyIdentifier
from bacpypes3.basetypes import IPMode, HostNPort, BDTEntry
from bacpypes3.apdu import (
    AbortPDU,
    ConfirmedCOVNotificationRequest,
    ConfirmedRequestPDU,
    IAmRequest,
    SimpleAckPDU,
    UnconfirmedCOVNotificationRequest,
    WritePropertyRequest,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .client_runtime import _client_rescan_signal
from .helpers.tasks import cancel_tasks, create_logged_task
from .helpers.versions import get_integration_version, get_bacpypes3_version
from .helpers.bacnet import (
    configured_bbmd_address,
    device_instance_from_identifier as _device_instance_from_identifier,
    foreign_device_settings,
    prefix_to_netmask as _prefix_to_netmask,
)
from .publisher import BacnetPublisher
from .protocol.foreign import ForeignRegistration, RegistrationState
from .protocol.reads import DeviceReader
from .protocol.throttle import PeerThrottle
from .protocol.values import parse_device_status
from .const import (
    CONF_DEVICE_DESCRIPTION,
    CONF_DEVICE_NAME,
    CONF_NETWORK_MODE,
    DEFAULT_BACNET_DEVICE_DESCRIPTION,
    DEFAULT_BACNET_OBJECT_NAME,
    DOMAIN,
    NETWORK_MODE_FOREIGN,
    client_iam_signal,
)

_LOGGER = logging.getLogger(__name__)

# bacpypes3 modules whose debug output is useful for protocol diagnostics:
# application-level request/indication/response/confirmation, the COV
# client/server handlers, Who-Is/I-Am processing, and the read/write property
# services, which name the property and array index of every client read
# (bacpypes3.app only names the request type).
BACPYPES_DEBUG_MODULES: tuple[str, ...] = (
    "bacpypes3.app",
    "bacpypes3.service.cov",
    "bacpypes3.service.device",
    "bacpypes3.service.object",
)


def set_bacpypes_debug(enabled: bool, modules: Iterable[str] = BACPYPES_DEBUG_MODULES) -> list[str]:
    """Switch bacpypes3's module debug output on or off.

    bacpypes3 guards every debug statement with a module-global ``_debug``
    flag that only its own argparse helper sets; raising the logger level
    alone produces no output. The flag lives in ``bacpypes3.debugging
    .module_loggers`` keyed by the module's logger. Records propagate to
    Home Assistant's handlers, so no stream handler is added. Returns the
    module names that were switched.
    """
    try:
        from bacpypes3.debugging import module_loggers
    except Exception:  # pragma: no cover - bacpypes3 without the helper
        return []
    switched: list[str] = []
    for name in modules:
        logger = logging.getLogger(name)
        globs = module_loggers.get(logger)
        if globs is None:
            continue
        globs["_debug"] = 1 if enabled else 0
        logger.setLevel(logging.DEBUG if enabled else logging.NOTSET)
        switched.append(name)
    return switched

_DEFAULT_PREFIX = 24
_DEFAULT_PORT = 47808

_BIND_RETRIES = 10
_BIND_INITIAL_DELAY = 0.2
_BIND_BACKOFF = 1.5
# bind() errors of a port another socket holds (Linux/macOS, Windows)
PORT_IN_USE_ERRNOS = frozenset({errno.EADDRINUSE, 10048})

# How often the foreign device registration status is checked; reading it
# costs nothing, and a refusal stops the link layer's 5 s resending.
FOREIGN_CHECK_SECONDS = 5.0


def foreign_issue_id(entry_id: str) -> str:
    return f"foreign_registration_refused_{entry_id}"

_ADDR_RE = re.compile(
    r"^\s*(?P<ip>(\d{1,3}\.){3}\d{1,3})"
    r"(?:/(?P<prefix>\d{1,2}))?"
    r"(?::(?P<port>\d{1,5}))?\s*$"
)

CLIENT_IAM_CACHE_KEY = "client_iam_cache"

# ---------------------- Network/Address Helpers -----------------------------

def _detect_local_ip() -> Optional[str]:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return None


def _normalize_address(addr: Optional[str]) -> str:
    if addr:
        m = _ADDR_RE.match(addr)
        if m:
            ip = m.group("ip")
            prefix = m.group("prefix")
            port = m.group("port")
            try:
                parts = [int(x) for x in ip.split(".")]
                if any(p < 0 or p > 255 for p in parts):
                    raise ValueError
            except Exception:
                _LOGGER.warning("Address is not valid IPv4 (%s). Using fallback.", addr)
            else:
                pfx = int(prefix) if prefix is not None else _DEFAULT_PREFIX
                prt = int(port) if port is not None else _DEFAULT_PORT
                norm = f"{ip}/{pfx}:{prt}"
                if norm != addr:
                    _LOGGER.debug("Address normalized: '%s' -> '%s'", addr, norm)
                return norm

    ip = _detect_local_ip() or "192.168.0.2"
    norm = f"{ip}/{_DEFAULT_PREFIX}:{_DEFAULT_PORT}"
    _LOGGER.debug("Using fallback address: %s", norm)
    return norm


def _split_ip_port(address_str: str) -> tuple[str, int]:
    m = _ADDR_RE.match(address_str)
    if not m:
        raise ValueError(f"Invalid address: {address_str!r}")
    ip = m.group("ip")
    port = int(m.group("port") or _DEFAULT_PORT)
    return ip, port


def _split_ip_prefix_port(address_str: str) -> tuple[str, int, int]:
    m = _ADDR_RE.match(address_str)
    if not m:
        raise ValueError(f"Invalid address: {address_str!r}")
    ip = m.group("ip")
    prefix = int(m.group("prefix") or _DEFAULT_PREFIX)
    if prefix < 0 or prefix > 32:
        prefix = _DEFAULT_PREFIX
    port = int(m.group("port") or _DEFAULT_PORT)
    return ip, prefix, port


def _preflight_bind(address_str: str) -> None:
    ip, port = _split_ip_port(address_str)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind((ip, port))
    finally:
        s.close()


async def _wait_port_free(address_str: str) -> None:
    delay = _BIND_INITIAL_DELAY
    last_err = None
    for attempt in range(1, _BIND_RETRIES + 1):
        try:
            _preflight_bind(address_str)
            _LOGGER.debug("Preflight bind OK (attempt %d): %s", attempt, address_str)
            return
        except OSError as e:
            last_err = e
            if e.errno not in PORT_IN_USE_ERRNOS:
                _LOGGER.error("Preflight bind error: %s", e, exc_info=True)
                raise
            _LOGGER.debug("Port busy (attempt %d/%d): %s – waiting %.2fs", attempt, _BIND_RETRIES, address_str, delay)
            await asyncio.sleep(delay)
            delay *= _BIND_BACKOFF
    raise last_err or OSError("Preflight bind failed")

# ----------------------------- HubApp ---------------------------------------

class HubApp(Application):
    """
    bacpypes3 Application (which includes the standard services: Who-Is/I-Am,
    Read/WriteProperty(Multiple), COV).
    Mirrors WriteProperty(presentValue) from BACnet to HA when mapping exists.
    """
    def __init__(self, *args, publisher: Optional[BacnetPublisher] = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.publisher: Optional[BacnetPublisher] = publisher
        self.on_i_am: Any = None
        self.local_device_instance: int | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        # COV subscriptions the hub holds on remote devices, keyed by
        # (address, subscriber process id, monitored object). See
        # client_runtime.CovObjectSubscription.
        self._hub_cov_contexts: dict[tuple[Any, int, Any], Any] = {}
        self.throttle = PeerThrottle(lambda apdu: Application.request(self, apdu))
        # What ReadPropertyMultiple learned per device (see protocol.reads).
        self.device_readers: dict[Address, DeviceReader] = {}

    def close(self) -> None:
        self.throttle.close()
        cancel_tasks(self._bg_tasks)
        super().close()

    def request(self, apdu):
        """Confirmed requests pass the per-device throttle; it hands them to
        bacpypes3 once admitted."""
        if isinstance(apdu, ConfirmedRequestPDU):
            return self.throttle.request(apdu)
        return super().request(apdu)

    async def confirmation(self, apdu) -> None:
        # Answers of the device, not the local abort bacpypes3 builds when it
        # gives up on a transaction (sent as client, apduSrv false).
        if not (isinstance(apdu, AbortPDU) and not apdu.apduSrv):
            self.throttle.heard_from(apdu.pduSource)
        await super().confirmation(apdu)

    async def indication(self, apdu) -> None:
        self.throttle.heard_from(apdu.pduSource)
        await super().indication(apdu)

    def cov_confirmation(self, cov, future) -> None:
        """Outcome of a confirmed COV notification to a subscriber.

        bacpypes3 calls ``future.result()`` here, so a subscriber that
        rejects or misses a notification would surface as an exception in a
        callback. Nothing is retried: the next change notifies again.
        """
        if future.cancelled():
            return
        err = future.exception()
        if err is not None:
            _LOGGER.debug(
                "COV notification for %s to %s not confirmed: %r",
                getattr(cov, "obj_id", None),
                getattr(cov, "client_addr", None),
                err,
            )

    async def do_IAmRequest(self, apdu: IAmRequest):
        parent_handler = getattr(super(), "do_IAmRequest", None)
        if callable(parent_handler):
            try:
                await parent_handler(apdu)
            except Exception:
                _LOGGER.debug("Parent I-Am handler failed", exc_info=True)

        try:
            dev_ident = getattr(apdu, "iAmDeviceIdentifier", None)
            instance = _device_instance_from_identifier(dev_ident)
            if instance is None:
                return
            source = str(
                getattr(apdu, "pduSource", None)
                or getattr(apdu, "source", None)
                or ""
            ).strip()
            if not source:
                return
            if self.local_device_instance is not None and instance == int(self.local_device_instance):
                return
            _LOGGER.debug("Incoming I-Am from %s (instance=%s)", source, instance)
            callback = self.on_i_am
            if callback is None:
                return
            result = callback(instance, source)
            if asyncio.iscoroutine(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.debug("I-Am hook failed", exc_info=True)

    def _hub_cov_context(self, apdu: Any) -> Any | None:
        key = (
            apdu.pduSource,
            apdu.subscriberProcessIdentifier,
            apdu.monitoredObjectIdentifier,
        )
        return self._hub_cov_contexts.get(key)

    async def do_ConfirmedCOVNotificationRequest(
        self, apdu: ConfirmedCOVNotificationRequest
    ) -> None:
        # The hub shares one subscriber process id across all of its
        # subscriptions, so notifications are matched on the monitored object
        # as well; bacpypes3's own lookup only knows (address, process id).
        context = self._hub_cov_context(apdu)
        if context is None:
            await super().do_ConfirmedCOVNotificationRequest(apdu)
            return
        for property_value in apdu.listOfValues or ():
            await context.put(property_value)
        await self.response(SimpleAckPDU(context=apdu))

    async def do_UnconfirmedCOVNotificationRequest(
        self, apdu: UnconfirmedCOVNotificationRequest
    ) -> None:
        context = self._hub_cov_context(apdu)
        if context is None:
            await super().do_UnconfirmedCOVNotificationRequest(apdu)
            return
        for property_value in apdu.listOfValues or ():
            await context.put(property_value)

    async def do_WritePropertyRequest(self, apdu: WritePropertyRequest):
        """
        1) Deny presentValue writes to read-only mappings before the object changes
        2) Standard handling via superclass: writes the local object; bacpypes3
           passes the change to its COV detection, which notifies subscribers
        3) If presentValue was affected: forward to Publisher (BACnet -> HA)
        """
        obj = None
        mapping = None
        oid = None
        is_present_value = apdu.propertyIdentifier in (
            "presentValue",
            PropertyIdentifier.presentValue,
        )
        try:
            if is_present_value and self.publisher:
                oid = apdu.objectIdentifier
                obj = self.publisher.by_oid.get(oid)
                mapping = self.publisher.map_by_oid.get(oid)
        except Exception:
            pass  # Continue even if the mapping lookup fails

        # Enforce read-only mappings before local PV mutation/COV.
        if is_present_value and self.publisher and mapping:
            if not self.publisher.is_mapping_writable(mapping):
                _LOGGER.debug(
                    "WriteProperty denied (read-only mapping): %r -> %s",
                    oid,
                    mapping.get("entity_id"),
                )
                raise ExecutionError("property", "writeAccessDenied")

        # Call superclass to perform the actual write
        await super().do_WritePropertyRequest(apdu)

        try:
            if not is_present_value:
                return

            if not self.publisher:
                return

            oid = apdu.objectIdentifier

            # Get object (might have already been retrieved above)
            if obj is None:
                obj = self.publisher.by_oid.get(oid)
            if not obj:
                _LOGGER.debug("WriteProperty: Object not found in publisher: %r", oid)
                return

            new_value = getattr(obj, "presentValue", None)
            _LOGGER.debug("WriteProperty AFTER super(): %r new=%r", oid, new_value)

            mapping = self.publisher.map_by_oid.get(oid)
            if not mapping:
                _LOGGER.debug("WriteProperty: No mapping found for %r, skipping HA forwarding", oid)
                return

            # Don't block: HA service call as task
            create_logged_task(
                self.publisher.hass,
                self.publisher.forward_to_ha_from_bacnet(mapping, new_value),
                logger=_LOGGER,
                message=f"BACnet->HA forward for {oid}",
                task_set=self._bg_tasks,
            )
        except Exception as e:
            _LOGGER.error("Hook do_WritePropertyRequest failed for %r: %s",
                         getattr(apdu, 'objectIdentifier', 'unknown'), e, exc_info=True)

# -------------------------- Server (HA Wrapper) -----------------------------

class BacnetHubServer:
    """Starts HubApp + Publisher. Uses standard services (incl. COV)."""

    def __init__(self, hass, merged_config: Dict[str, Any], *, entry_id: str) -> None:
        self.hass = hass
        self.cfg = merged_config or {}
        self.entry_id = str(entry_id)

        self.address_str: str = _normalize_address(str(self.cfg.get("address") or ""))
        self.network_number: Optional[int] = int(self.cfg.get("network_number", 1))
        self.name: str = str(
            self.cfg.get(CONF_DEVICE_NAME)
            or self.cfg.get("name")
            or DEFAULT_BACNET_OBJECT_NAME
        )
        self.instance: int = int(self.cfg.get("instance", 8123))
        # Foreign device registration from the device settings; hand-set
        # keys of older versions apply until those are saved. BBMD mode is
        # only reachable through a hand-set "bbmd" key.
        self.foreign, self.ttl = foreign_device_settings(self.cfg)
        self.bbmd = self.cfg.get("bbmd") if self.foreign is None else None

        # Device metadata
        self.vendor_identifier: int = 999
        self.vendor_name: str = "magliaral"
        self.model_name: str = "BACnet Hub"
        self.description: str = str(
            self.cfg.get(CONF_DEVICE_DESCRIPTION) or DEFAULT_BACNET_DEVICE_DESCRIPTION
        )
        self.application_software_version: Optional[str] = None
        self.firmware_revision: Optional[str] = None
        self.network_port_instance: int = 1
        self.hardware_revision: str = "1.0.2"
        self.system_status: str = "operational"
        self.system_status_code: int | None = 0
        self.device_object_identifier: str = f"OBJECT_DEVICE:{self.instance}"
        self.network_port_object_identifier: str = f"OBJECT_NETWORK_PORT:{self.network_port_instance}"
        try:
            ip_addr, prefix, udp_port = _split_ip_prefix_port(self.address_str)
        except Exception:
            ip_addr, prefix, udp_port = "0.0.0.0", _DEFAULT_PREFIX, _DEFAULT_PORT
        self.ip_address: str = ip_addr
        self.network_prefix: int = prefix
        self.subnet_mask: str = _prefix_to_netmask(prefix)
        self.udp_port: int = udp_port
        self.mac_address: Optional[str] = None
        self.network_interface: Optional[str] = None

        # Debug
        self.debug_bacpypes: bool = bool(self.cfg.get("debug_bacpypes", False))
        self.kick_iam: bool = bool(self.cfg.get("kick_iam", True))
        self.iam_event_min_seconds: float = float(self.cfg.get("iam_event_min_seconds", 10.0))

        # Mapping list
        self.published = list(self.cfg.get("published") or [])

        # Runtime
        self.publisher: Optional[BacnetPublisher] = None
        self.app: Optional[HubApp] = None
        self.device_object: Any | None = None
        self.network_port_object: Any | None = None
        self._kick_iam_task: asyncio.Task | None = None
        self._iam_last_seen: dict[tuple[int, str], float] = {}
        self.foreign_registration: ForeignRegistration | None = None
        self._foreign_watch_task: asyncio.Task | None = None

    async def start(self) -> None:
        switched = set_bacpypes_debug(self.debug_bacpypes)
        if self.debug_bacpypes:
            _LOGGER.info("bacpypes3 debug output enabled for %s", ", ".join(switched))

        # Version info from manifest/installation
        try:
            v = await get_integration_version(self.hass, DOMAIN)
            if v:
                self.application_software_version = f"{v}"
        except Exception:
            _LOGGER.debug("Could not read application_software_version from manifest.", exc_info=True)

        try:
            bpv = await get_bacpypes3_version(self.hass)
            if bpv:
                self.firmware_revision = f"bacpypes3 v{bpv}"
        except Exception:
            _LOGGER.debug("Could not determine bacpypes3 version.", exc_info=True)

        # Check UDP port availability upfront (avoids race with HA/addon restarts)
        await _wait_port_free(self.address_str)

        # Vendor info & object classes
        vendor_info = get_vendor_info(self.vendor_identifier)
        device_object_class = vendor_info.get_object_class(ObjectType.device)
        if not device_object_class:
            raise RuntimeError(f"vendor identifier {self.vendor_identifier} missing device object class")
        network_port_object_class = vendor_info.get_object_class(ObjectType.networkPort)
        if not network_port_object_class:
            raise RuntimeError(f"vendor identifier {self.vendor_identifier} missing network port object class")

        # Address for NetworkPort (always set: _normalize_address falls back
        # to the detected local address)
        address = self.address_str

        # Device object
        device_object = device_object_class(
            objectIdentifier=("device", int(self.instance)),
            objectName=str(self.name),
            vendorName=str(self.vendor_name),
            vendorIdentifier=int(self.vendor_identifier),
            modelName=str(self.model_name),
            description=str(self.description),
            firmwareRevision=str(self.firmware_revision) if self.firmware_revision else None,
            applicationSoftwareVersion=str(self.application_software_version) if self.application_software_version else None,
            # Answers to the hub's reads (object lists, ReadPropertyMultiple)
            # may fill a whole BACnet/IP frame and up to 64 segments; the
            # bacpypes3 defaults are 1024 bytes and 16 segments.
            maxApduLengthAccepted=1476,
            maxSegmentsAccepted=64,
        )
        self.device_object = device_object
        self.device_object_identifier = f"OBJECT_DEVICE:{self.instance}"
        status_value = getattr(device_object, "systemStatus", self.system_status)
        self.system_status_code, label = parse_device_status(status_value)
        self.system_status = label or "unknown"

        # Network port object
        network_port_object = network_port_object_class(
            address,
            objectIdentifier=("network-port", int(self.network_port_instance)),
            objectName=f"NetworkPort-{self.network_port_instance}",
            networkNumber=int(self.network_number),
            networkNumberQuality="configured" if self.network_number else "unknown",
        )
        self.network_port_object = network_port_object
        self.network_port_object_identifier = (
            f"OBJECT_NETWORK_PORT:{self.network_port_instance}"
        )

        if self.foreign is None and (
            str(configured_bbmd_address(self.cfg) or "").strip()
            or self.cfg.get(CONF_NETWORK_MODE) == NETWORK_MODE_FOREIGN
        ):
            _LOGGER.warning(
                "The configured BBMD address is no IPv4 address with optional port; "
                "the hub runs without foreign device registration"
            )

        # Foreign device: bacpypes3 registers with the BBMD when the
        # application is created.
        if self.foreign is not None:
            network_port_object.bacnetIPMode = IPMode.foreign
            network_port_object.fdBBMDAddress = HostNPort(self.foreign)
            network_port_object.fdSubscriptionLifetime = int(self.ttl)

        # BBMD?
        elif self.bbmd is not None:
            network_port_object.bacnetIPMode = IPMode.bbmd
            network_port_object.bbmdAcceptFDRegistrations = True
            network_port_object.bbmdForeignDeviceTable = []
            bbmd_list: Iterable[str] = self.bbmd if isinstance(self.bbmd, (list, tuple)) else [self.bbmd]
            network_port_object.bbmdBroadcastDistributionTable = [BDTEntry(addr) for addr in bbmd_list]

        # --- Create application (with services incl. COV) ---
        self.app = HubApp.from_object_list([device_object, network_port_object])
        self.app.local_device_instance = int(self.instance)
        self.app.on_i_am = self._on_remote_i_am

        if self.foreign is not None:
            self.foreign_registration = ForeignRegistration(
                self.app.link_layers[network_port_object.objectIdentifier],
                IPv4Address(self.foreign),
                self.ttl,
                on_change=self._on_foreign_registration,
            )
            self._foreign_watch_task = create_logged_task(
                self.hass,
                self._watch_foreign_registration(self.foreign_registration),
                logger=_LOGGER,
                message="Foreign device registration watch",
            )

        _LOGGER.info("BACnet Hub started on %s", self.address_str)

        # Start publisher (reads/writes exclusively via services)
        if self.published:
            self.publisher = BacnetPublisher(self.hass, self.app, self.published)
            # Give the app the publisher (for BACnet→HA)
            self.app.publisher = self.publisher
            await self.publisher.start()

        # Optional: I-Am on startup (broadcast)
        if self.kick_iam and self.app:
            if self._kick_iam_task and not self._kick_iam_task.done():
                self._kick_iam_task.cancel()
            self._kick_iam_task = asyncio.create_task(self._kick_iam(self.app))

    async def _kick_iam(self, app: Application) -> None:
        try:
            await asyncio.sleep(1.0)
            if self.app is not app:
                return
            # global broadcast
            app.i_am()
            _LOGGER.debug("I-Am sent")
        except asyncio.CancelledError:
            return
        except Exception as e:
            _LOGGER.debug("I-Am failed: %s", e, exc_info=True)

    async def _watch_foreign_registration(self, registration: ForeignRegistration) -> None:
        while True:
            await asyncio.sleep(FOREIGN_CHECK_SECONDS)
            try:
                registration.check()
            except Exception as err:
                # Keep watching: a later check may succeed.
                _LOGGER.warning(
                    "Checking the foreign device registration failed (%s)", type(err).__name__
                )
                _LOGGER.debug("Foreign device registration check failed", exc_info=True)

    def _on_foreign_registration(self, state: RegistrationState) -> None:
        registration = self.foreign_registration
        issue_id = foreign_issue_id(self.entry_id)
        if state is RegistrationState.REGISTERED:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            _LOGGER.info("Registered as foreign device with the BBMD (TTL %d s)", self.ttl)
            # Broadcasts reach the remote networks only from now on: announce
            # the hub and look for devices again.
            if self.app is not None and self.kick_iam:
                self.app.i_am()
            async_dispatcher_send(self.hass, _client_rescan_signal(self.entry_id), {})
        elif state is RegistrationState.REFUSED and registration is not None:
            code = f"0x{registration.result_code or 0:04X}"
            _LOGGER.warning(
                "The BBMD refused the foreign device registration (result code %s); "
                "retrying with growing pauses",
                code,
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="foreign_registration_refused",
                translation_placeholders={"code": code},
            )
        elif state is RegistrationState.EXPIRED:
            _LOGGER.warning(
                "The foreign device registration with the BBMD expired; registering again"
            )

    def network_snapshot(self) -> dict[str, Any]:
        """Network mode for the diagnostics, without addresses."""
        if self.foreign is not None:
            registration = self.foreign_registration
            return {
                "mode": "foreign",
                "registration": None if registration is None else registration.snapshot(),
            }
        return {"mode": "bbmd" if self.bbmd is not None else "local"}

    async def _on_remote_i_am(self, instance: int, source: str) -> None:
        remote_instance = int(instance)
        address = str(source or "").strip()
        if not address or remote_instance == int(self.instance):
            return

        now = time.monotonic()
        key = (remote_instance, address)
        last_seen = float(self._iam_last_seen.get(key) or 0.0)
        if (now - last_seen) < self.iam_event_min_seconds:
            return
        self._iam_last_seen[key] = now

        domain_data = self.hass.data.setdefault(DOMAIN, {})
        iam_cache = domain_data.setdefault(CLIENT_IAM_CACHE_KEY, {})
        entry_cache = iam_cache.setdefault(self.entry_id, {})
        entry_cache[str(remote_instance)] = address

        async_dispatcher_send(
            self.hass,
            client_iam_signal(self.entry_id),
            {"instance": remote_instance, "address": address},
        )

    async def stop(self) -> None:
        if self._kick_iam_task and not self._kick_iam_task.done():
            self._kick_iam_task.cancel()
            try:
                await self._kick_iam_task
            except asyncio.CancelledError:
                pass
            except Exception:
                _LOGGER.debug("Kick I-Am task stop failed", exc_info=True)
        self._kick_iam_task = None
        self._iam_last_seen.clear()

        if self.publisher:
            try:
                await self.publisher.stop()
            except Exception:
                _LOGGER.debug("Publisher stop failed", exc_info=True)
            self.publisher = None

        if self._foreign_watch_task is not None:
            self._foreign_watch_task.cancel()
            self._foreign_watch_task = None
        if self.foreign_registration is not None:
            try:
                await self.foreign_registration.stop()
            except Exception:
                _LOGGER.debug("Foreign device deregistration failed", exc_info=True)
            self.foreign_registration = None
            ir.async_delete_issue(self.hass, DOMAIN, foreign_issue_id(self.entry_id))

        if self.app:
            try:
                self.app.close()
            except Exception:
                pass
            self.app = None
        self.device_object = None
        self.network_port_object = None

        _LOGGER.info("BACnet Hub stopped")
        try:
            await asyncio.sleep(0.1)
        except Exception:
            pass
