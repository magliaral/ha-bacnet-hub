"""Foreign device registration with a BBMD (ASHRAE 135 Annex J.5.2).

bacpypes3 0.1.1 registers and renews the registration itself
(``BIPForeign.register``), with two gaps this module closes:

- A BBMD that refuses the registration (BVLC result NAK) leaves the link
  layer resending it every 5 s while it ignores every later answer, so the
  status stays at the NAK code for good.
- A registration whose renewal stays unanswered expires after TTL + 30 s;
  bacpypes3 then drops it (status -2) and does not register again.

``ForeignRegistration.check()`` reads the link layer's
``bbmdRegistrationStatus``. After a NAK it unregisters at once, which ends
the resending, and registers again after a pause growing from
``RETRY_MIN_SECONDS`` to ``RETRY_MAX_SECONDS``; after an expiry it registers
again right away. While a registration is in process bacpypes3 resends it
every 5 s on its own. No Home Assistant imports.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from enum import StrEnum
from typing import Any

_LOGGER = logging.getLogger(__name__)

# BIPForeign.bbmdRegistrationStatus: -2 unregistered, -1 in process,
# 0 registered, > 0 the BVLC result code of a NAK.
UNREGISTERED = -2
IN_PROCESS = -1
REGISTERED = 0

RETRY_MIN_SECONDS = 60.0
RETRY_MAX_SECONDS = 900.0


class RegistrationState(StrEnum):
    PENDING = "pending"
    REGISTERED = "registered"
    REFUSED = "refused"
    EXPIRED = "expired"


class ForeignRegistration:
    """Keeps a foreign device registered with its BBMD."""

    def __init__(
        self,
        link_layer: Any,
        bbmd_address: Any,
        ttl: int,
        *,
        on_change: Callable[[RegistrationState], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._link = link_layer
        self._bbmd_address = bbmd_address
        self._ttl = int(ttl)
        self._on_change = on_change
        self._clock = clock
        self._retry_at: float | None = None
        self._retry_delay = RETRY_MIN_SECONDS
        self._stopped = False
        self.state = RegistrationState.PENDING
        self.result_code: int | None = None
        self.registrations = 0
        self.refusals = 0
        self.expirations = 0

    def check(self) -> None:
        """Act on the link layer's registration status; called periodically."""
        if self._stopped:
            return
        status = int(self._link.bbmdRegistrationStatus)
        if status == REGISTERED:
            if self.state is not RegistrationState.REGISTERED:
                self.registrations += 1
                self.result_code = None
                self._retry_at = None
                self._retry_delay = RETRY_MIN_SECONDS
                self._set_state(RegistrationState.REGISTERED)
        elif status > 0:
            self.refusals += 1
            self.result_code = status
            self._link.unregister()
            _LOGGER.debug(
                "BBMD refused the registration (result code 0x%04X), next attempt in %d s",
                status,
                self._retry_delay,
            )
            self._retry_at = self._clock() + self._retry_delay
            self._retry_delay = min(self._retry_delay * 2, RETRY_MAX_SECONDS)
            self._set_state(RegistrationState.REFUSED)
        elif status == UNREGISTERED:
            if self._retry_at is None:
                # Not unregistered by a refusal: the registration expired (or
                # its first attempt has not started yet).
                if self.state is RegistrationState.REGISTERED:
                    self.expirations += 1
                    self._set_state(RegistrationState.EXPIRED)
                self._register()
            elif self._clock() >= self._retry_at:
                self._retry_at = None
                self._register()

    async def stop(self) -> None:
        """Unregister from the BBMD and stop acting on the status."""
        self._stopped = True
        # register() starts a registration only on the next loop iteration;
        # until then the status is still unregistered and unregister() would
        # have nothing to stop. Let such a registration start first, and let
        # the deregistration go out before the caller closes the socket.
        await asyncio.sleep(0)
        self._link.unregister()
        await asyncio.sleep(0)

    def snapshot(self) -> dict[str, Any]:
        retry_in = None
        if self._retry_at is not None:
            retry_in = max(0, round(self._retry_at - self._clock()))
        return {
            "state": str(self.state),
            "result_code": self.result_code,
            "ttl_seconds": self._ttl,
            "registrations": self.registrations,
            "refusals": self.refusals,
            "expirations": self.expirations,
            "retry_in_seconds": retry_in,
        }

    def _register(self) -> None:
        # A no-op while bacpypes3 still has a registration scheduled.
        self._link.register(self._bbmd_address, self._ttl)

    def _set_state(self, state: RegistrationState) -> None:
        if state is self.state:
            return
        self.state = state
        if self._on_change is not None:
            self._on_change(state)
