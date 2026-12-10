"""Foreign device registration: settings, monitoring and the bacpypes3
behaviour it relies on."""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest
from bacpypes3.ipv4.bvll import Result
from bacpypes3.ipv4.service import BIPForeign
from bacpypes3.pdu import IPv4Address

from custom_components.bacnet_hub.helpers.bacnet import (
    foreign_device_settings,
    normalize_bbmd_address,
)
import custom_components.bacnet_hub.server as server_module
from custom_components.bacnet_hub.server import BacnetHubServer
from custom_components.bacnet_hub.protocol.foreign import (
    IN_PROCESS,
    REGISTERED,
    UNREGISTERED,
    ForeignRegistration,
    RegistrationState,
)

BBMD = "192.0.2.1"
NAK = 0x0030


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("192.0.2.1", "192.0.2.1"),
        (" 192.0.2.1:47809 ", "192.0.2.1:47809"),
        ("192.0.2.1:65535", "192.0.2.1:65535"),
        ("192.0.2.1:0", None),
        ("192.0.2.1:65536", None),
        ("192.0.2.1:", None),
        ("192.0.2.1:+5", None),
        ("192.0.2.1:047809", None),
        ("192.0.2.1:\u00b2", None),
        ("192.0.2.1:" + "9" * 5000, None),
        # bacpypes3's HostNPort accepted a prefix and ignored it.
        ("192.0.2.1/24", "192.0.2.1"),
        ("192.0.2.1/24:47809", "192.0.2.1:47809"),
        ("192.0.2.1/33", None),
        ("192.0.2.1/", None),
        ("bbmd.example", None),
        ("2001:db8::1", None),
        ("", None),
        (None, None),
    ],
)
def test_normalize_bbmd_address(value, expected) -> None:
    assert normalize_bbmd_address(value) == expected


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, (None, 900)),
        # Hand-set keys of older versions; without "ttl" the default is
        # 900 s now instead of 30 s.
        ({"foreign": BBMD}, (BBMD, 900)),
        ({"foreign": BBMD, "ttl": 60}, (BBMD, 60)),
        ({"foreign": "bbmd.example", "ttl": 60}, (None, 60)),
        ({"foreign": BBMD, "ttl": 0}, (BBMD, 900)),
        ({"foreign": BBMD, "ttl": 70000}, (BBMD, 65535)),
        # A hand-set BBMD mode took precedence before.
        ({"foreign": BBMD, "bbmd": "192.0.2.5"}, (None, 900)),
        ({"network_mode": "foreign", "bbmd_address": BBMD, "bbmd": "192.0.2.5"}, (BBMD, 900)),
        # Once saved, the network mode decides and the old keys are ignored.
        ({"network_mode": "local", "foreign": BBMD, "ttl": 60}, (None, 900)),
        (
            {
                "network_mode": "foreign",
                "bbmd_address": "192.0.2.2:47809",
                "foreign_ttl": 120,
                "foreign": BBMD,
                "ttl": 60,
            },
            ("192.0.2.2:47809", 120),
        ),
        ({"network_mode": "foreign", "bbmd_address": "", "foreign_ttl": 120}, (None, 120)),
        ({"network_mode": "local", "bbmd_address": BBMD, "foreign_ttl": 120}, (None, 120)),
    ],
)
def test_foreign_device_settings(config, expected) -> None:
    assert foreign_device_settings(config) == expected


@pytest.mark.parametrize(
    ("config", "mode", "foreign", "bbmd"),
    [
        ({}, "local", None, None),
        ({"foreign": BBMD}, "foreign", BBMD, None),
        ({"bbmd": "192.0.2.5"}, "bbmd", None, "192.0.2.5"),
        # Both hand-set: BBMD mode won before and still does ...
        ({"foreign": BBMD, "bbmd": "192.0.2.5"}, "bbmd", None, "192.0.2.5"),
        ({"network_mode": "local", "foreign": BBMD, "bbmd": "192.0.2.5"}, "bbmd", None, "192.0.2.5"),
        # ... unless the foreign device mode is chosen in the options.
        (
            {"network_mode": "foreign", "bbmd_address": BBMD, "bbmd": "192.0.2.5"},
            "foreign",
            BBMD,
            None,
        ),
    ],
)
def test_server_network_mode(config, mode, foreign, bbmd) -> None:
    server = BacnetHubServer(
        SimpleNamespace(), {"address": "127.0.0.1/32:47808", **config}, entry_id="entry"
    )

    assert (server.foreign, server.bbmd) == (foreign, bbmd)
    snapshot = server.network_snapshot()
    assert snapshot["mode"] == mode
    if mode == "foreign":
        assert snapshot["registration"] is None  # not started


async def test_watch_survives_a_failing_check(monkeypatch) -> None:
    monkeypatch.setattr(server_module, "FOREIGN_CHECK_SECONDS", 0)
    server = BacnetHubServer(SimpleNamespace(), {"address": "127.0.0.1/32:47808"}, entry_id="e")
    calls = []

    def _check() -> None:
        calls.append(None)
        if len(calls) == 1:
            raise RuntimeError("first check")

    task = asyncio.ensure_future(
        server._watch_foreign_registration(SimpleNamespace(check=_check))
    )
    async with asyncio.timeout(1):
        while len(calls) < 3:
            await asyncio.sleep(0)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


class FakeLink:
    """The part of bacpypes3's BIPForeign that ForeignRegistration uses."""

    def __init__(self) -> None:
        self.bbmdRegistrationStatus = UNREGISTERED
        self.registers: list[tuple[object, int]] = []
        self.unregisters = 0

    def register(self, addr, ttl) -> None:
        self.registers.append((addr, ttl))

    def unregister(self) -> None:
        if self.bbmdRegistrationStatus == UNREGISTERED:
            return  # as in bacpypes3
        self.unregisters += 1
        self.bbmdRegistrationStatus = UNREGISTERED


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def setup():
    link = FakeLink()
    clock = Clock()
    changes: list[RegistrationState] = []
    registration = ForeignRegistration(link, BBMD, 900, on_change=changes.append, clock=clock)
    return link, clock, changes, registration


def test_registration_is_reported_once(setup) -> None:
    link, _clock, changes, registration = setup
    link.bbmdRegistrationStatus = IN_PROCESS
    registration.check()
    assert changes == [] and registration.state is RegistrationState.PENDING

    link.bbmdRegistrationStatus = REGISTERED
    registration.check()
    registration.check()

    assert changes == [RegistrationState.REGISTERED]
    assert registration.registrations == 1
    assert link.registers == [] and link.unregisters == 0


def test_refusal_unregisters_and_retries_with_growing_pauses(setup) -> None:
    link, clock, changes, registration = setup
    delays = []
    for _ in range(6):
        link.bbmdRegistrationStatus = NAK
        registration.check()
        assert link.bbmdRegistrationStatus == UNREGISTERED
        retry_in = registration.snapshot()["retry_in_seconds"]
        delays.append(retry_in)
        registers = len(link.registers)
        clock.now += retry_in - 1
        registration.check()
        assert len(link.registers) == registers
        clock.now += 1
        registration.check()
        assert link.registers[-1] == (BBMD, 900)
        assert len(link.registers) == registers + 1
        link.bbmdRegistrationStatus = IN_PROCESS
        registration.check()

    assert delays == [60, 120, 240, 480, 900, 900]
    assert link.unregisters == 6
    assert registration.refusals == 6 and registration.result_code == NAK
    # Repeated refusals are one state change.
    assert changes == [RegistrationState.REFUSED]


def test_success_after_refusal_resets_the_pause(setup) -> None:
    link, clock, changes, registration = setup
    for _ in range(3):
        link.bbmdRegistrationStatus = NAK
        registration.check()
        clock.now += 1000
        registration.check()

    link.bbmdRegistrationStatus = REGISTERED
    registration.check()
    assert registration.state is RegistrationState.REGISTERED
    assert registration.result_code is None
    assert registration.snapshot()["retry_in_seconds"] is None

    link.bbmdRegistrationStatus = NAK
    registration.check()
    assert registration.snapshot()["retry_in_seconds"] == 60
    assert changes == [
        RegistrationState.REFUSED,
        RegistrationState.REGISTERED,
        RegistrationState.REFUSED,
    ]


def test_expired_registration_registers_again_at_once(setup) -> None:
    link, _clock, changes, registration = setup
    link.bbmdRegistrationStatus = REGISTERED
    registration.check()

    link.bbmdRegistrationStatus = UNREGISTERED
    registration.check()

    assert registration.state is RegistrationState.EXPIRED
    assert registration.expirations == 1
    assert link.registers == [(BBMD, 900)]
    assert link.unregisters == 0

    link.bbmdRegistrationStatus = REGISTERED
    registration.check()
    assert changes == [
        RegistrationState.REGISTERED,
        RegistrationState.EXPIRED,
        RegistrationState.REGISTERED,
    ]
    assert registration.registrations == 2


async def test_stop_unregisters_and_ends_monitoring(setup) -> None:
    link, _clock, changes, registration = setup
    link.bbmdRegistrationStatus = REGISTERED
    registration.check()

    await registration.stop()
    registration.check()

    assert link.unregisters == 1
    assert link.registers == []
    assert changes == [RegistrationState.REGISTERED]


def test_snapshot_has_no_address(setup) -> None:
    link, _clock, _changes, registration = setup
    link.bbmdRegistrationStatus = NAK
    registration.check()

    snapshot = registration.snapshot()

    assert snapshot == {
        "state": "refused",
        "result_code": NAK,
        "ttl_seconds": 900,
        "registrations": 0,
        "refusals": 1,
        "expirations": 0,
        "retry_in_seconds": 60,
    }
    assert BBMD not in str(snapshot)


# --- bacpypes3 0.1.1 behaviour the monitoring relies on -----------------------


@pytest.fixture
async def bip() -> tuple[BIPForeign, list]:
    link = BIPForeign()
    sent: list = []

    async def _request(pdu) -> None:
        sent.append(pdu)

    link.request = _request
    yield link, sent
    link.unregister()
    await asyncio.sleep(0)


def _result(code: int) -> Result:
    result = Result(code)
    result.pduSource = IPv4Address(BBMD)
    return result


async def _register(link: BIPForeign) -> None:
    link.register(IPv4Address(BBMD), 60)
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def test_contract_a_refusal_sticks_and_later_answers_are_ignored(bip) -> None:
    link, sent = bip
    await _register(link)
    assert link.bbmdRegistrationStatus == IN_PROCESS
    assert sent

    await link.confirmation(_result(NAK))
    assert link.bbmdRegistrationStatus == NAK
    # The resending goes on, and its answers no longer count.
    assert link._reregistration_timeout_handle is not None
    await link.confirmation(_result(0))
    assert link.bbmdRegistrationStatus == NAK


async def test_contract_unregister_ends_resending_and_allows_a_new_registration(bip) -> None:
    link, sent = bip
    await _register(link)
    await link.confirmation(_result(NAK))

    link.unregister()
    await asyncio.sleep(0)

    assert link.bbmdRegistrationStatus == UNREGISTERED
    assert link._reregistration_timeout_handle is None
    assert sent[-1].bvlciTimeToLive == 0

    await _register(link)
    assert link.bbmdRegistrationStatus == IN_PROCESS
    await link.confirmation(_result(0))
    assert link.bbmdRegistrationStatus == REGISTERED


async def test_contract_expiry_drops_the_registration_for_good(bip) -> None:
    link, _sent = bip
    await _register(link)
    await link.confirmation(_result(0))
    assert link.bbmdRegistrationStatus == REGISTERED

    # What bacpypes3 schedules TTL + 30 s after an unanswered renewal.
    link._registration_expired()

    assert link.bbmdRegistrationStatus == UNREGISTERED
    assert link._registration_handle is None
    assert link._reregistration_timeout_handle is None
    await _register(link)
    assert link.bbmdRegistrationStatus == IN_PROCESS


async def test_stop_right_after_register_leaves_nothing_running(bip) -> None:
    link, sent = bip
    registration = ForeignRegistration(link, IPv4Address(BBMD), 60)
    # register() only schedules the registration; the status is still -2.
    link.register(IPv4Address(BBMD), 60)
    assert link.bbmdRegistrationStatus == UNREGISTERED

    await registration.stop()

    assert link.bbmdRegistrationStatus == UNREGISTERED
    assert link._registration_handle is None
    assert link._reregistration_timeout_handle is None
    assert sent[-1].bvlciTimeToLive == 0


async def test_contract_register_while_scheduled_is_a_no_op(bip) -> None:
    link, sent = bip
    await _register(link)
    count = len(sent)

    link.register(IPv4Address(BBMD), 60)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert len(sent) == count
