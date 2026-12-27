"""Account operations available to coordinator-owned helpers."""

from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from pyezvizapi.client import EzvizClient
    from pyezvizapi.devices.snapshot import DeviceSnapshot, DeviceState

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


class AccountRuntime(Protocol):
    """The part of the runtime that is available to account operations."""

    @property
    def coordinator(self) -> AccountCoordinator:
        """Return the account managing device and credential operations."""


# Accept the caller's exact runtime type, even during setup before it is attached.
type AccountEntry[RuntimeT: AccountRuntime] = ConfigEntry[RuntimeT]


class AccountCoordinator(Protocol):
    """Expose the live account without importing its concrete coordinator."""

    @property
    def hass(self) -> HomeAssistant:
        """Return the Home Assistant instance."""

    @property
    def config_entry(self) -> AccountEntry[AccountRuntime] | None:
        """Return the account entry, if configured."""

    @property
    def ezviz_client(self) -> EzvizClient:
        """Return the current SDK client."""

    @property
    def inventory_snapshot(self) -> DeviceSnapshot | None:
        """Return the latest inventory snapshot."""

    @property
    def shutting_down(self) -> bool:
        """Return whether the account is closing."""

    def device_data(self, serial: str) -> dict[str, Any]:
        """Return the device's current data."""

    def device_state(self, serial: str) -> DeviceState | None:
        """Return the device's inventory state, if present."""

    async def async_execute(self, func: Callable, *args: Any) -> Any:
        """Run a blocking SDK call under account ownership."""

    async def async_execute_owned(
        self, operation: Callable[[], Coroutine[Any, Any, Any]]
    ) -> Any:
        """Own an operation through its final commit."""

    def async_update_listeners(self) -> None:
        """Notify coordinator listeners."""

    async def async_request_refresh(self) -> None:
        """Request an account refresh."""
