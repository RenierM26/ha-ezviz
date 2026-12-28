"""Register camera actions independently of account setup."""

import probatio

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_CONFIG_ENTRY_ID, Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import (
    async_register_admin_service,
    async_register_platform_entity_service,
)

from .const import (
    DOMAIN,
    SERVICE_CAPTURE_PICTURE,
    SERVICE_PTZ_CONTROL_COORDINATES,
    SERVICE_WAKE_DEVICE,
)
from .ptz import coordinate
from .push_discovery import PushDiscovery
from .runtime import EzvizConfigEntry


def _discovery(call: ServiceCall) -> PushDiscovery:
    """Limit discovery to an explicit admin user and a running cloud entry."""
    # HA's admin wrapper allows system calls without an authenticated user.
    if not call.context.user_id:
        raise Unauthorized(context=call.context)
    entry: EzvizConfigEntry | None = call.hass.config_entries.async_get_entry(
        call.data[ATTR_CONFIG_ENTRY_ID]
    )
    if (
        entry is None
        or entry.domain != DOMAIN
        or entry.state is not ConfigEntryState.LOADED
        or entry.runtime_data.coordinator.shutting_down
        or (push := entry.runtime_data.push) is None
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="push_unavailable"
        )
    return push.discovery


@callback
def _control_discovery(call: ServiceCall) -> None:
    """Start a time-limited window or stop/erase an existing one."""
    discovery = _discovery(call)
    operation = call.data["operation"]
    if operation == "clear":
        discovery.clear()
    elif operation == "stop":
        discovery.stop()
    elif not discovery.start(
        call.data["duration_minutes"], private=operation == "start_with_samples"
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="push_discovery_running"
        )


async def _get_unknown_pushes(call: ServiceCall) -> ServiceResponse:
    """Only return unredacted samples as an explicit, private response."""
    return _discovery(call).private_samples()


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register camera actions independently of account setup/availability."""
    async_register_admin_service(
        hass,
        DOMAIN,
        "push_discovery",
        _control_discovery,
        schema=probatio.Schema(
            {
                probatio.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
                probatio.Required("operation"): probatio.In(
                    ("start", "start_with_samples", "stop", "clear")
                ),
                probatio.Optional("duration_minutes", default=60): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=1, max=10080)
                ),
            }
        ),
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "get_unknown_pushes",
        _get_unknown_pushes,
        schema=probatio.Schema({probatio.Required(ATTR_CONFIG_ENTRY_ID): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )
    async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_WAKE_DEVICE,
        entity_domain=Platform.CAMERA,
        schema=None,
        func="async_perform_wake_device",
    )
    async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_CAPTURE_PICTURE,
        entity_domain=Platform.CAMERA,
        schema=None,
        func="async_capture_picture",
        supports_response=SupportsResponse.OPTIONAL,
    )

    async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_PTZ_CONTROL_COORDINATES,
        entity_domain=Platform.CAMERA,
        schema={
            probatio.Required("x_axis"): coordinate,
            probatio.Required("y_axis"): coordinate,
            probatio.Optional("lens", default="auto"): probatio.In(("auto", "1", "2")),
        },
        func="async_ptz_control_coordinates",
    )
