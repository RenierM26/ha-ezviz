"""EZVIZ MQTT Handler."""

import asyncio
from collections import OrderedDict
import contextlib
from copy import deepcopy
from datetime import datetime
import logging
from time import monotonic
from typing import Any

from pyezvizapi.client import EzvizClient
from pyezvizapi.exceptions import (
    EzvizAuthTokenExpired,
    EzvizAuthVerificationCode,
    EzvizPushFatalError,
    EzvizTokenPersistenceError,
)
from pyezvizapi.mqtt import MQTTClient
from pyezvizapi.push.longlink.codec import AuthenticationRejected
from pyezvizapi.push.notifications import (
    normalize_device_status_event,
    summarize_notification,
)

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import EzvizDataUpdateCoordinator
from .device_status import SettingReport, setting_report, unmapped_v4_bucket
from .push_discovery import Observation, PushDiscovery
from .workers import create_critical_task, create_executor_task

_LOGGER = logging.getLogger(__name__)

PUSH_RETRY_SECONDS = 300
PUSH_STOP_TIMEOUT_SECONDS = 5
PUSH_HEALTH_SECONDS = 5
PUSH_COUNTERS = ("received", "decoded", "decode_errors", "callback_errors")
# Listener totals, not capture-window counts. Some of these stages never
# deliver a decoded callback, so discovery cannot report their raw messages.
_TRANSPORT_COUNTERS = (
    "inactive",
    "oversized",
    "invalid_envelope",
    "control",
    "direct",
    "binary",
    "unhandled",
    "invalid_control",
    "invalid_binary",
    "invalid_body",
    "no_callback",
)
# SDK 2.0.0 has no typed auth-fatal subtype and sometimes omits a cause.
# Match only its two explicit auth markers, never arbitrary fatal error text.
_AUTH_FATAL_MESSAGES = {
    "Channel-99 session expired; reauthentication required",
    "Channel-99 refresh rejected; reauthentication required",
}

_STATUS_WINDOW = 1.0
_STATUS_CACHE_LIMIT = 256


class EzvizMqttHandler:
    """Wrapper for MQTT client to forward Ezviz push events into HA."""

    _coordinator: EzvizDataUpdateCoordinator

    def __init__(self, hass: HomeAssistant, client: EzvizClient, entry_id: str) -> None:
        """Initialize EZVIZ MQTT handler."""
        self._entry = entry_id
        self._hass = hass
        self._client = client
        self._mqtt: MQTTClient | None = None
        self._task: asyncio.Task | None = None
        self._stop_task: asyncio.Task | None = None
        self._health_task: asyncio.Task | None = None
        self._worker_futures: set[asyncio.Future] = set()
        self.last_notification: datetime | None = None
        self._reauth_requested = False
        self._fatal_error_type: str | None = None
        self._fatal_failure_category: str | None = None
        self._stopping = asyncio.Event()
        self.discovery = PushDiscovery()
        self._unhandled_status_reports = 0
        self._unmapped_v4: dict[str, int] = {}
        self._recent_reports: OrderedDict[
            tuple[str, int, str], tuple[SettingReport, float]
        ] = OrderedDict()

    def async_start(self) -> None:
        """Start optional push in the background without delaying entity setup."""
        if self._task is not None or self._stopping.is_set():
            return
        entry = self._hass.config_entries.async_get_entry(self._entry)
        runtime = getattr(entry, "runtime_data", None)
        if runtime is None:
            return
        self._coordinator = runtime.coordinator
        self._task = self._hass.async_create_background_task(
            self._async_connect(), "EZVIZ push startup"
        )

    async def _async_connect(self) -> None:
        """Retry push startup independently of the polling coordinator."""
        failed = False
        while not self._stopping.is_set():
            try:
                await self._async_run_worker(self.start)
            except Exception as err:  # noqa: BLE001 - Preserve ownership after unknown SDK failures.
                if await self._async_handle_terminal_failure(err):
                    return
                if not failed:
                    _LOGGER.warning(
                        "EZVIZ push unavailable (%s); continuing with polling. "
                        "Retrying in %s seconds",
                        type(err).__name__,
                        PUSH_RETRY_SECONDS,
                    )
                else:
                    _LOGGER.debug("EZVIZ push retry failed (%s)", type(err).__name__)
                failed = True
                # Also release any partially connected Paho client before retrying.
                await self._async_run_worker(self.stop)
            else:
                if failed and not self._stopping.is_set():
                    _LOGGER.info("EZVIZ push connection restored")
                if not self._stopping.is_set():
                    self._health_task = self._hass.async_create_background_task(
                        self._async_watch_health(), "EZVIZ push health"
                    )
                return

            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), PUSH_RETRY_SECONDS)

    async def _async_watch_health(self) -> None:
        """A successful connect() is not proof its background worker stayed healthy."""
        while not self._stopping.is_set():
            try:
                await asyncio.wait_for(self._stopping.wait(), PUSH_HEALTH_SECONDS)
            except TimeoutError:
                pass
            else:
                return
            try:
                mqtt = self._mqtt
                if mqtt is None:
                    return
                await self._async_run_worker(mqtt.raise_if_failed)
            except Exception as err:  # noqa: BLE001 - Preserve ownership after unknown SDK failures.
                _LOGGER.warning(
                    "EZVIZ push worker failed (%s); polling remains active",
                    type(err).__name__,
                )
                if await self._async_handle_terminal_failure(err):
                    return
                if not self._stopping.is_set():
                    self._task = self._hass.async_create_background_task(
                        self._async_connect(), "EZVIZ push recovery"
                    )
                return

    async def _async_handle_terminal_failure(self, err: Exception) -> bool:
        """Do not reconnect a cached SDK worker retaining a fatal exception."""
        # Persistence failures are fatal too, but a login cannot fix failed writes.
        persistence_failed = isinstance(err, EzvizTokenPersistenceError)
        cause: BaseException | None = err
        seen: set[int] = set()
        auth_failed = (
            isinstance(err, EzvizPushFatalError) and str(err) in _AUTH_FATAL_MESSAGES
        )
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            persistence_failed |= isinstance(cause, EzvizTokenPersistenceError)
            auth_failed |= isinstance(
                cause,
                (
                    EzvizAuthTokenExpired,
                    EzvizAuthVerificationCode,
                    AuthenticationRejected,
                ),
            )
            cause = cause.__cause__
        auth_failed &= not persistence_failed
        if not isinstance(err, EzvizPushFatalError) and not auth_failed:
            return False
        self._fatal_error_type = type(err).__name__
        self._fatal_failure_category = (
            "authentication"
            if auth_failed
            else "storage"
            if persistence_failed
            else "other"
        )
        if auth_failed:
            if not self._reauth_requested:
                self._reauth_requested = True
                entry = self._hass.config_entries.async_get_entry(self._entry)
                if entry is not None:
                    entry.async_start_reauth(self._hass)
            recovery = "Reauthenticate the integration to restore push"
        elif persistence_failed:
            recovery = "Check Home Assistant storage permissions and free space, then reload the integration"
        else:
            recovery = "Inspect the SDK push failure, then reload the integration after correcting its cause"
        _LOGGER.error(
            "EZVIZ push stopped (%s); polling remains active. %s. Automatic push retries paused",
            self._fatal_error_type,
            recovery,
        )
        # A failed stop retains ownership for normal unload/shutdown cleanup.
        await self._async_run_worker(self.stop)
        return True

    async def async_stop(self) -> None:
        """Stop retries and bound the caller's wait for SDK cleanup."""
        self._stopping.set()
        self.discovery.clear()
        if self._stop_task is None:
            self._stop_task = create_critical_task(
                self._hass, self._async_finish_stop(), "EZVIZ push cleanup"
            )
        try:
            await asyncio.wait_for(
                asyncio.shield(self._stop_task), PUSH_STOP_TIMEOUT_SECONDS
            )
        except TimeoutError:
            _LOGGER.debug("EZVIZ push cleanup still pending; continuing shutdown")

    async def async_wait_stopped(self) -> None:
        """Resource owners can await full cleanup after the foreground timeout."""
        await self.async_stop()
        if self._stop_task is not None:
            await asyncio.shield(self._stop_task)

    async def _async_finish_stop(self) -> None:
        """Serialize cleanup after startup without blocking the unload caller."""
        monitors = tuple(
            task for task in (self._health_task, self._task) if task is not None
        )
        if monitors:
            await asyncio.gather(
                *(asyncio.shield(task) for task in monitors), return_exceptions=True
            )
        # HA may cancel the monitors first; their executor work still has owners.
        if self._worker_futures:
            await asyncio.gather(
                *(asyncio.shield(task) for task in tuple(self._worker_futures)),
                return_exceptions=True,
            )
        while not await self._async_run_worker(self.stop):
            await asyncio.sleep(PUSH_RETRY_SECONDS)

    async def _async_run_worker(self, func):
        future = create_executor_task(self._hass, func)
        self._worker_futures.add(future)
        future.add_done_callback(self._worker_done)
        return await asyncio.shield(future)

    def _worker_done(self, future):
        self._worker_futures.discard(future)
        if not future.cancelled():
            future.exception()

    def start(self) -> None:
        """Start MQTT listener (executor only)."""
        try:
            if self._mqtt is not None and not self.stop():
                raise RuntimeError(
                    "Previous EZVIZ push client cleanup is still pending"
                )
            self._mqtt = self._client.get_mqtt_client(
                on_message_callback=self._on_message
            )
            self._mqtt.connect()
            _LOGGER.debug("EZVIZ MQTT started")
        finally:
            # HA may cancel background tasks during shutdown, but cannot cancel
            # this worker. Clean up here too when a stalled SDK call returns.
            if self._stopping.is_set():
                self.stop()

    def stop(self) -> bool:
        """Best-effort cleanup; a push outage must not prevent entry unload."""
        mqtt = self._mqtt
        if mqtt is None:
            return True
        try:
            mqtt.stop()
        except Exception as err:  # noqa: BLE001 - Preserve ownership after unknown SDK failures.
            _LOGGER.debug("EZVIZ push cleanup failed (%s)", type(err).__name__)
            return False
        self._mqtt = None
        _LOGGER.debug("EZVIZ MQTT stopped")
        return True

    async def async_read_health(self) -> dict[str, Any]:
        """Own the SDK lock-taking read through cancellation and shutdown."""
        if self._stopping.is_set():
            return {}
        return await self._async_run_worker(self.get_diagnostics)

    def get_diagnostics(self) -> dict[str, Any]:
        """Read only reviewed worker fields and fixed, nonnegative counters."""
        mqtt = self._mqtt
        result: dict[str, Any] = {
            "reauth_requested": self._reauth_requested,
            "fatal_failure_category": self._fatal_failure_category,
        }
        if unhandled := self._unhandled_status_reports:
            result["unhandled_status_reports"] = unhandled
        if self._unmapped_v4:
            result["unmapped_v4"] = self._unmapped_v4.copy()
        if mqtt is None:
            result["state"] = "fatal" if self._fatal_error_type else "unavailable"
            result["fatal_error_type"] = self._fatal_error_type
            return result

        snapshot = mqtt.get_push_diagnostics(include_delivery=True)
        for key in (
            "state",
            "worker_alive",
            "retry_delay_seconds",
            "last_error_type",
            "fatal_error_type",
        ):
            if key in snapshot:
                result[key] = snapshot[key]
        for key in ("attempts", "transient_failures"):
            if type(value := snapshot.get(key)) is int and value >= 0:
                result[key] = value
        delivery = snapshot.get("delivery")
        if isinstance(delivery, dict):
            extra = _TRANSPORT_COUNTERS if self.discovery.has_report else ()
            result["delivery"] = {
                key: count
                for key in (*PUSH_COUNTERS, "callback_attempts", *extra)
                if type(count := delivery.get(key)) is int and count >= 0
            }
        return result

    def _record_discovery(
        self,
        observation: Observation,
        outcome: str,
        report: SettingReport | None = None,
    ) -> None:
        """Attribute only against this entry's inventory, on the HA loop."""
        serial = observation.serial
        self.discovery.record(
            observation,
            outcome,
            in_inventory=serial is not None
            and (
                serial in (self._coordinator.data or {})
                or serial in self._coordinator.inventory_data
            ),
            report=report,
        )

    def _handle_status(
        self,
        serial: str,
        report: SettingReport | None,
        received: float,
        bucket: str | None,
        observation: Observation | None = None,
    ) -> None:
        """Route a validated camera report on the HA loop, never as an alarm."""
        if self._stopping.is_set() or self._coordinator.shutting_down:
            return
        outcome = self._route_status(serial, report, received, bucket)
        if observation is not None:
            self._record_discovery(observation, outcome, report)

    def _route_status(
        self,
        serial: str,
        report: SettingReport | None,
        received: float,
        bucket: str | None,
    ) -> str:
        """Return the actual disposition without performing a second registry lookup."""
        if serial not in (self._coordinator.data or {}):
            return "not_camera"
        if report is None or not report.matches_camera(self._coordinator.data[serial]):
            self._unhandled_status_reports += 1
            if bucket is not None:
                self._unmapped_v4[bucket] = self._unmapped_v4.get(bucket, 0) + 1
            return "unmapped" if report is None else "scope_mismatch"

        # Preserve the shared readback even if the device is not registered
        # yet or the report duplicates a second representation of a setting.
        self._coordinator.settings.request_status_refresh()
        device = dr.async_get(self._hass).async_get_device_by_identifier(
            (DOMAIN, serial), self._entry
        )
        if device is None or device.disabled:
            return "unregistered" if device is None else "disabled"

        # H9c can send both switch_3 and IndicatorLightCfg for one change.
        # Use local arrival time, not the vendor clocks. Repeats must not
        # slide the window or hide an immediate reversal.
        key = (device.id, report.channel, report.setting)
        previous = self._recent_reports.get(key)
        if (
            previous is not None
            and previous[0] == report
            and 0 <= received - previous[1] < _STATUS_WINDOW
        ):
            return "duplicate"
        self._recent_reports[key] = report, received
        self._recent_reports.move_to_end(key)
        if len(self._recent_reports) > _STATUS_CACHE_LIMIT:
            self._recent_reports.popitem(last=False)
        field = "enabled" if isinstance(report.value, bool) else "value"
        payload = {
            "device_id": device.id,
            "channel": report.channel,
            "setting": report.setting,
            field: report.value,
        }
        if report.level is not None:
            payload["level"] = report.level
        self._hass.bus.async_fire("ezviz_device_status_event", payload)
        return "emitted"

    def _on_message(self, event: dict) -> None:
        """Handle incoming MQTT push message (called from MQTT thread)."""
        if self._stopping.is_set() or not isinstance(event, dict):
            return
        observation = self.discovery.observe(event)
        ext = event.get("ext")
        if not isinstance(ext, dict):
            if observation is not None:
                self._hass.loop.call_soon_threadsafe(
                    self._record_discovery, observation, "invalid"
                )
            return
        # The SDK still calls us on conflicting identities. Validate before
        # scheduling any camera work. Discovery never changes the routing decision.
        if ext.get("x-type") == "devStatus":
            # The SDK represents both absent and malformed versions as None.
            status = (
                normalize_device_status_event(event)
                if isinstance(ext.get("version", ""), str)
                else None
            )
            if status is not None:
                report = setting_report(status)
                self._hass.loop.call_soon_threadsafe(
                    self._handle_status,
                    status.serial,
                    report,
                    monotonic(),
                    unmapped_v4_bucket(status) if report is None else None,
                    observation,
                )
            elif observation is not None:
                self._hass.loop.call_soon_threadsafe(
                    self._record_discovery, observation, "invalid"
                )
            return
        serial = ext.get("device_serial")
        if (
            not isinstance(serial, str)
            or summarize_notification(event, target_serial=serial)["target"] != "match"
        ):
            if observation is not None:
                self._hass.loop.call_soon_threadsafe(
                    self._record_discovery, observation, "unattributed"
                )
            return
        event = deepcopy(event)

        def _handle() -> None:
            """Handle incoming MQTT push message."""
            if self._stopping.is_set():
                return
            ha_device_id = None

            # Access device registry
            device_registry = dr.async_get(self._hass)

            # Look up the device by identifiers (DOMAIN, serial)
            device = device_registry.async_get_device_by_identifier(
                (DOMAIN, serial), self._entry
            )
            if device:
                ha_device_id = device.id

            # Add device ID to event
            event["device_id"] = ha_device_id

            _LOGGER.debug(
                "MQTT push: serial=%s resolved device_id=%s",
                serial,
                ha_device_id,
            )

            # Merge event data into coordinator
            self._coordinator.merge_mqtt_update(serial, event)

            # Local delivery time, not the vendor timestamp or a status hint.
            self.last_notification = dt_util.utcnow()
            self._hass.bus.async_fire("ezviz_push_event", event)
            if observation is not None:
                self._record_discovery(observation, "forwarded")

        # Schedule on HA event loop
        self._hass.loop.call_soon_threadsafe(_handle)
