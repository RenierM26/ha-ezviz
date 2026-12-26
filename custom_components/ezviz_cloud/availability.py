"""Shared HA availability from accepted SDK state and coordinator health."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .coordinator import EzvizDataUpdateCoordinator


def device_observation_current(
    coordinator: EzvizDataUpdateCoordinator, serial: str
) -> bool:
    """Check account and device freshness independently of online status."""
    return (
        not coordinator.shutting_down
        and coordinator.last_update_success
        and coordinator.device_is_current(serial)
    )


def device_available(coordinator: EzvizDataUpdateCoordinator, serial: str) -> bool:
    """Never promote stale, unknown, failed-poll or closing state to available."""
    if not device_observation_current(coordinator, serial):
        return False
    state = coordinator.device_state(serial)
    return state is not None and state.online is True
