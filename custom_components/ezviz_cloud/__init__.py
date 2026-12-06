"""EZVIZ integration init."""

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from pyezvizapi.client import EzvizClient
from pyezvizapi.exceptions import (
    EzvizAuthTokenExpired,
    EzvizAuthVerificationCode,
    HTTPError,
    InvalidURL,
    PyEzvizError,
)

from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntryState
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_TIMEOUT,
    CONF_TYPE,
    CONF_USERNAME,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .const import (
    ATTR_TYPE_CAMERA,
    ATTR_TYPE_CLOUD,
    CONF_ENC_KEY,
    CONF_RTSP_STREAM_PATH,
    CONF_RTSP_USES_VERIFICATION_CODE,
    CONFIG_ENTRY_MINOR_VERSION,
    DEFAULT_CAMERA_USERNAME,
    DEFAULT_FETCH_MY_KEY,
    DEFAULT_RTSP_STREAM_PATH,
    DEFAULT_TIMEOUT,
    DOMAIN,
    OPTIONS_KEY_CAMERAS,
)
from .coordinator import EzvizDataUpdateCoordinator
from .local import (
    alarm_destination,
    replace_alarm_destination,
    supports_guarded_alarm_destination,
)
from .local_motion import (
    CONF_LOCAL_MOTION,
    LocalMotion,
    LocalMotionConfig,
    MotionReceiver,
    async_discover_motion,
    inventory_host,
    motion_selections,
    previous_destination,
)
from .mqtt import EzvizMqttHandler
from .repairs import clear_migration_issue, create_migration_issue
from .runtime import EzvizConfigEntry, RuntimeCleanup
from .services import async_setup_services
from .tokens import TokenPersistence
from .views import ImageProxyView
from .workers import create_critical_task

if TYPE_CHECKING:
    from homeassistant.helpers.device_registry import AnyDeviceEntry

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.ALARM_CONTROL_PANEL,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.EVENT,
    Platform.IMAGE,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SIREN,
    Platform.SWITCH,
    Platform.TEXT,
    Platform.UPDATE,
]

TARGET_VERSION = 5
REMOVE_RETRY_SECONDS = 30


async def _async_validate_login(
    hass: HomeAssistant,
    entry: EzvizConfigEntry,
    client: EzvizClient,
    persistence: TokenPersistence,
    runtime: RuntimeCleanup,
) -> None:
    """Validate session and persist rotation before platforms or push start."""
    try:
        await runtime.async_run(client.login)
        await runtime.async_run(persistence.save_from_worker, client.export_token())
    except (EzvizAuthTokenExpired, EzvizAuthVerificationCode) as err:
        await runtime.async_stop()
        raise ConfigEntryAuthFailed from err
    except (InvalidURL, HTTPError, PyEzvizError) as err:
        await runtime.async_stop()
        raise ConfigEntryNotReady(
            f"Unable to connect to Ezviz service ({type(err).__name__})"
        ) from err
    except Exception as err:
        await runtime.async_stop()
        raise ConfigEntryNotReady(f"EZVIZ login failed ({type(err).__name__})") from err

    except BaseException:
        await runtime.async_stop()
        raise


def _create_token_client(
    token: dict[str, Any],
    timeout: int,
    persistence: TokenPersistence,
    feature_code: str,
) -> EzvizClient:
    """Classify SDK construction failures before a runtime/session owner exists."""
    try:
        return EzvizClient(
            token=token,
            timeout=timeout,
            feature_code=feature_code,
            on_token_updated=persistence.save_from_worker,
        )
    except (EzvizAuthTokenExpired, EzvizAuthVerificationCode) as err:
        # The SDK validates identity-bound tokens before allocating its HTTP session.
        # This boundary must request reauth too, not escape as an unexpected setup
        # error. Never rewrite a feature code or discard saved push state to bypass it.
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="saved_login_invalid"
        ) from err
    except (InvalidURL, HTTPError, PyEzvizError, OSError, TimeoutError) as err:
        raise ConfigEntryNotReady(
            f"Unable to initialize the EZVIZ client ({type(err).__name__})"
        ) from err


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register actions independently of account setup or availability."""
    async_setup_services(hass)
    return True


# HA 2026.10.4 requires boolean entry hooks.
# pylint: disable-next=home-assistant-return-type
async def async_setup_entry(hass: HomeAssistant, entry: EzvizConfigEntry) -> bool:
    """Set up EZVIZ Cloud from a config entry."""
    hass.data.setdefault(DOMAIN, {})  # pylint: disable=home-assistant-use-runtime-data

    # Only handle cloud entries here
    if entry.data.get(CONF_TYPE) != ATTR_TYPE_CLOUD:
        return True

    # Cleanup ownership must outlive HA clearing runtime_data after unload/failure.
    # Platforms and request handlers use entry.runtime_data, never this registry.
    runtimes = hass.data[DOMAIN].setdefault("_runtimes", {})  # pylint: disable=home-assistant-use-runtime-data
    previous = runtimes.get(entry.entry_id)
    if previous is not None and not previous.cleanup_complete:
        # A done task may have failed before releasing its resources. Retry the
        # same owner; never replace it with a new client while cleanup is uncertain.
        if previous.task is not None and previous.task.done():
            try:
                await previous.async_stop()
            except Exception as err:
                raise ConfigEntryNotReady(
                    f"Previous EZVIZ cleanup failed ({type(err).__name__})"
                ) from err
        if not previous.cleanup_complete:
            raise ConfigEntryNotReady("Previous EZVIZ workers are still shutting down")
    timeout = entry.options.get(CONF_TIMEOUT, DEFAULT_TIMEOUT)

    persistence = TokenPersistence(hass, entry)
    try:
        token_input = await persistence.async_load()
    except OSError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="credential_storage_failed"
        ) from err
    if not token_input or not all(
        token_input.get(key)
        for key in ("session_id", "rf_session_id", "api_url", "username")
    ):
        raise ConfigEntryAuthFailed(
            "Missing EZVIZ token fields; reauthenticate required"
        )
    try:
        feature_code = await persistence.async_identity(token_input)
    except OSError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="credential_storage_failed"
        ) from err
    client = _create_token_client(token_input, timeout, persistence, feature_code)

    coordinator = EzvizDataUpdateCoordinator(
        hass, config_entry=entry, api=client, api_timeout=timeout
    )
    runtime = RuntimeCleanup(hass, coordinator, persistence=persistence)
    runtimes[entry.entry_id] = runtime
    entry.runtime_data = runtime

    # Clean shutdown on HA stop (stop MQTT first)
    async def _shutdown(_event: Any) -> None:
        await runtime.async_wait_stopped()

    remove_shutdown = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _shutdown)
    entry.async_on_unload(remove_shutdown)

    await _async_validate_login(hass, entry, client, persistence, runtime)

    try:
        await coordinator.async_config_entry_first_refresh()

        saved_motion = motion_selections(entry.options.get(CONF_LOCAL_MOTION))
        if saved_motion:
            await _async_prepare_motion(hass, entry, runtime, saved_motion)

        mqtt_handler = EzvizMqttHandler(hass, client, entry.entry_id)
        runtime.push = mqtt_handler

        # View registration and push startup share the same owner as polling and
        # platform setup. Any late setup failure must release that owner too.
        domain_data = hass.data.setdefault(DOMAIN, {})  # pylint: disable=home-assistant-use-runtime-data
        if not domain_data.get("_http_view_registered"):
            hass.http.register_view(ImageProxyView(hass))
            domain_data["_http_view_registered"] = True

        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        _ensure_setup_running(coordinator)
        if saved_motion:
            await _async_start_motion(hass, runtime, saved_motion)
            _ensure_setup_running(coordinator)
        mqtt_handler.async_start()
    except BaseException:
        await runtime.async_stop()
        raise

    return True


async def _async_prepare_motion(
    hass: HomeAssistant,
    entry: EzvizConfigEntry,
    runtime: RuntimeCleanup,
    selections: dict[str, dict[str, Any]],
) -> None:
    """Prepare per-camera entities and watch inventory even when setup is inactive."""
    runtime.motion_store = Store[list[str]](
        hass,
        1,
        f"{DOMAIN}.motion_writes.{entry.entry_id}",
        private=True,
        atomic_writes=True,
    )
    try:
        runtime.motion_writes = set(await runtime.motion_store.async_load() or [])
    except (OSError, HomeAssistantError) as err:
        runtime.motion_journal_failed = True
        _LOGGER.warning(
            "Cannot read EZVIZ local motion ownership (%s)", type(err).__name__
        )
        return
    data = runtime.coordinator.data
    hosts = {serial: inventory_host(data.get(serial, {})) for serial in selections}
    _watch_motion_addresses(hass, entry, runtime, hosts)
    for serial, saved in selections.items():
        try:
            config = LocalMotionConfig.from_options(saved)
            previous_destination(saved)
            route = await async_discover_motion(hass, serial, hosts[serial])
        except (KeyError, TypeError, ValueError, OSError, HomeAssistantError) as err:
            _LOGGER.debug(
                "EZVIZ local motion setup unavailable (%s)", type(err).__name__
            )
        else:
            if (route.bind_host, route.port) == (config.bind_host, config.port):
                runtime.local_motion[serial] = LocalMotion(entry.entry_id, route)
            else:
                _LOGGER.warning(
                    "EZVIZ local motion route no longer matches approved receiver"
                )


async def _async_start_motion(
    hass: HomeAssistant, runtime: RuntimeCleanup, selections: dict[str, dict[str, Any]]
) -> None:
    """Bind once per route, then apply each camera's independently approved change."""
    groups: dict[tuple[str, int], list[LocalMotion]] = {}
    for motion in runtime.local_motion.values():
        endpoint = (motion.config.bind_host, motion.config.port)
        groups.setdefault(endpoint, []).append(motion)

    @callback
    def notify(motion: LocalMotion, received: bool) -> None:
        async_dispatcher_send(hass, motion.signal, received)

    async with runtime.motion_lock:
        for endpoint, motions in groups.items():
            try:
                receiver = MotionReceiver(endpoint, motions, notify)
                runtime.motion_receivers.append(receiver)
                await receiver.listener.start()
            except (OSError, ValueError) as err:
                _LOGGER.warning(
                    "Cannot start EZVIZ local motion receiver (%s)", type(err).__name__
                )
                continue
            for motion in motions:
                serial = motion.config.serial
                prior = previous_destination(selections[serial])
                _ensure_setup_running(runtime.coordinator)
                try:
                    await _async_apply_motion_destination(
                        runtime, serial, prior, endpoint
                    )
                except (
                    TypeError,
                    ValueError,
                    OSError,
                    PyEzvizError,
                    HomeAssistantError,
                ) as err:
                    _LOGGER.warning(
                        "Cannot configure EZVIZ local motion (%s)", type(err).__name__
                    )
                else:
                    motion.available = True
                    notify(motion, False)


async def _async_apply_motion_destination(
    runtime: RuntimeCleanup,
    serial: str,
    prior: tuple[str | None, int | None],
    endpoint: tuple[str, int],
) -> None:
    device = runtime.coordinator.local_device(serial)
    observed = await device.async_execute(alarm_destination)
    if observed == endpoint:
        return  # Preserve an already matching manually configured destination.
    if observed != prior:
        raise PyEzvizError("Camera alarm destination changed")
    if not supports_guarded_alarm_destination():
        raise PyEzvizError("Guarded alarm destination writes require a newer SDK")
    await runtime.async_record_motion_write(serial, needed=True)
    await device.async_execute(
        replace_alarm_destination,
        prior,
        endpoint,
        precondition=lambda: _ensure_setup_running(runtime.coordinator),
    )


@callback
def _watch_motion_addresses(
    hass: HomeAssistant,
    entry: EzvizConfigEntry,
    runtime: RuntimeCleanup,
    hosts: dict[str, str | None],
) -> None:
    """Reload when inventory first learns or changes a configured camera address."""
    reload_scheduled = False

    @callback
    def check_address() -> None:
        nonlocal reload_scheduled
        coordinator = runtime.coordinator
        if reload_scheduled or coordinator.shutting_down:
            return
        if any(
            (observed := inventory_host(coordinator.data.get(serial, {}))) is not None
            and observed != host
            for serial, host in hosts.items()
        ):
            reload_scheduled = True
            hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(runtime.coordinator.async_add_listener(check_address))


def _ensure_setup_running(coordinator: EzvizDataUpdateCoordinator) -> None:
    """Reject a setup that raced integration shutdown."""
    if coordinator.shutting_down:
        raise ConfigEntryNotReady("EZVIZ setup stopped during shutdown")


# HA 2026.10.4 requires boolean entry hooks.
# pylint: disable-next=home-assistant-return-type
async def async_unload_entry(hass: HomeAssistant, entry: EzvizConfigEntry) -> bool:
    """Unload platforms; on success stop owned workers before closing HTTP."""

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        runtime = getattr(entry, "runtime_data", None)
        if runtime is not None:
            await runtime.async_stop()

    return unload_ok


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: EzvizConfigEntry, device_entry: AnyDeviceEntry
) -> bool:
    """Let Home Assistant delete a device no longer on this EZVIZ account."""
    if (
        entry.state is not ConfigEntryState.LOADED
        or entry.data.get(CONF_TYPE) != ATTR_TYPE_CLOUD
    ):
        return False

    serials = {
        serial for domain, serial in device_entry.identifiers if domain == DOMAIN
    }
    # The alarm panel represents the account itself, not a serial in the device list.
    if not serials or serials.intersection((entry.unique_id, entry.entry_id)):
        return False

    return await entry.runtime_data.coordinator.async_devices_are_absent(serials)


async def async_remove_entry(hass: HomeAssistant, entry: EzvizConfigEntry) -> None:
    """Remove private credentials after any late token-producing worker exits."""
    owners = hass.data.get(DOMAIN, {}).get("_runtimes", {})
    runtime = owners.get(entry.entry_id)
    runtime = getattr(entry, "runtime_data", runtime)

    async def remove() -> None:
        persistence = runtime.persistence if runtime is not None else None
        persistence = persistence or TokenPersistence(hass, entry)
        failed = False
        while True:
            try:
                if runtime is not None:
                    await runtime.async_wait_stopped()
                await persistence.async_remove()
                await Store[list[str]](
                    hass,
                    1,
                    f"{DOMAIN}.motion_writes.{entry.entry_id}",
                    private=True,
                    atomic_writes=True,
                ).async_remove()
            except Exception as err:  # noqa: BLE001 - Retain removed-entry cleanup ownership for retry.
                if not failed:
                    _LOGGER.warning(
                        "EZVIZ credential removal incomplete (%s); retrying in %s seconds",
                        type(err).__name__,
                        REMOVE_RETRY_SECONDS,
                    )
                else:
                    _LOGGER.debug(
                        "EZVIZ credential removal retry failed (%s)", type(err).__name__
                    )
                failed = True
                await asyncio.sleep(REMOVE_RETRY_SECONDS)
            else:
                if owners.get(entry.entry_id) is runtime:
                    owners.pop(entry.entry_id, None)
                if failed:
                    _LOGGER.info("EZVIZ credential removal completed")
                return

    create_critical_task(hass, remove(), "EZVIZ credential removal")


_LEGACY_RTSP_PATH_KEY = "ffmpeg_arguments"


@callback
def _migrate_rtsp_stream_paths(hass: HomeAssistant, entry: EzvizConfigEntry) -> None:
    """Rename stored paths without changing values or other camera options."""
    if entry.minor_version >= CONFIG_ENTRY_MINOR_VERSION:
        return
    options = dict(entry.options)
    if OPTIONS_KEY_CAMERAS in options:
        cameras = {}
        for serial, saved in options[OPTIONS_KEY_CAMERAS].items():
            camera = dict(saved)
            if _LEGACY_RTSP_PATH_KEY in camera:
                legacy_path = camera.pop(_LEGACY_RTSP_PATH_KEY)
                camera.setdefault(CONF_RTSP_STREAM_PATH, legacy_path)
            cameras[serial] = camera
        options[OPTIONS_KEY_CAMERAS] = cameras
    hass.config_entries.async_update_entry(
        entry, options=options, minor_version=CONFIG_ENTRY_MINOR_VERSION
    )


# HA 2026.10.4 requires boolean entry hooks.
# pylint: disable-next=home-assistant-return-type
async def async_migrate_entry(hass: HomeAssistant, entry: EzvizConfigEntry) -> bool:
    """Consolidate historical camera settings, preserving retryability and identity."""
    if entry.version > TARGET_VERSION:
        create_migration_issue(hass, entry, "migration_future_version")
        raise ConfigEntryError(
            translation_domain=DOMAIN, translation_key="migration_future_version"
        )
    if entry.version == TARGET_VERSION:
        if entry.data.get(CONF_TYPE) == ATTR_TYPE_CLOUD:
            _migrate_rtsp_stream_paths(hass, entry)
        clear_migration_issue(hass, entry)
        return True

    # Old camera entries are placeholders; only their cloud account owns migration.
    if entry.data.get(CONF_TYPE) != ATTR_TYPE_CLOUD:
        return True
    if entry.version == 4:
        try:
            await TokenPersistence(hass, entry).async_promote(version=TARGET_VERSION)
        except OSError as err:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN, translation_key="credential_storage_failed"
            ) from err
        _migrate_rtsp_stream_paths(hass, entry)
        clear_migration_issue(hass, entry)
        return True

    entries = hass.config_entries.async_entries(DOMAIN)
    legacy_cams = [
        candidate
        for candidate in entries
        if candidate.entry_id != entry.entry_id
        and candidate.version < 4
        and candidate.source != SOURCE_IGNORE
        and candidate.data.get(CONF_TYPE) == ATTR_TYPE_CAMERA
    ]
    # Historical flows allowed only one cloud account. Never guess ownership if
    # manually restored entries violate that invariant.
    if (
        legacy_cams
        and sum(e.data.get(CONF_TYPE) == ATTR_TYPE_CLOUD for e in entries) != 1
    ):
        create_migration_issue(hass, entry, "migration_ambiguous_accounts")
        raise ConfigEntryError(
            translation_domain=DOMAIN, translation_key="migration_ambiguous_accounts"
        )
    if any(
        not isinstance(cam.unique_id, str) or not cam.unique_id for cam in legacy_cams
    ):
        create_migration_issue(hass, entry, "migration_missing_serial")
        raise ConfigEntryError(
            translation_domain=DOMAIN, translation_key="migration_missing_serial"
        )

    options = dict(entry.options)
    cameras_map = dict(options.get(OPTIONS_KEY_CAMERAS, {}))
    for cam in legacy_cams:
        serial = cam.unique_id
        if serial in cameras_map:
            # A previous partial pass or user choice must win over old credentials.
            continue
        password = cam.data.get(CONF_PASSWORD, DEFAULT_FETCH_MY_KEY)
        enc_key = cam.data.get(CONF_ENC_KEY, DEFAULT_FETCH_MY_KEY)
        if cam.version == 1:
            # v1 -> v2 (#153) copied the RTSP password into the encryption key.
            enc_key = password
        if cam.version <= 2:
            # v2 -> v3 (#180) retained verification-code RTSP authentication.
            enc_key = enc_key or password
        cameras_map[serial] = {
            CONF_USERNAME: cam.data.get(CONF_USERNAME, DEFAULT_CAMERA_USERNAME),
            CONF_PASSWORD: password,
            CONF_ENC_KEY: enc_key,
            CONF_RTSP_USES_VERIFICATION_CODE: (
                True
                if cam.version <= 2
                else cam.data.get(CONF_RTSP_USES_VERIFICATION_CODE, False)
            ),
            CONF_RTSP_STREAM_PATH: cam.options.get(
                _LEGACY_RTSP_PATH_KEY, DEFAULT_RTSP_STREAM_PATH
            ),
        }

    options.setdefault(CONF_TIMEOUT, DEFAULT_TIMEOUT)
    options[OPTIONS_KEY_CAMERAS] = cameras_map
    # Save transferred settings BEFORE removal. Keep the old version until every
    # removal completes, so interruptions are retried without losing credentials.
    hass.config_entries.async_update_entry(entry, options=options)
    victims = [
        candidate
        for candidate in entries
        if candidate.entry_id != entry.entry_id
        and candidate.version < 4
        and (candidate.source == SOURCE_IGNORE or candidate in legacy_cams)
    ]
    for victim in victims:
        try:
            await hass.config_entries.async_remove(victim.entry_id)
        except (OSError, TimeoutError) as err:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN, translation_key="migration_cleanup_failed"
            ) from err
        except Exception as err:
            create_migration_issue(hass, entry, "migration_cleanup_failed")
            raise ConfigEntryError(
                translation_domain=DOMAIN, translation_key="migration_cleanup_failed"
            ) from err
        if hass.config_entries.async_get_entry(victim.entry_id) is not None:
            create_migration_issue(hass, entry, "migration_cleanup_failed")
            raise ConfigEntryError(
                translation_domain=DOMAIN, translation_key="migration_cleanup_failed"
            )

    clear_migration_issue(hass, entry)
    try:
        await TokenPersistence(hass, entry).async_promote(version=TARGET_VERSION)
    except OSError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="credential_storage_failed"
        ) from err
    _migrate_rtsp_stream_paths(hass, entry)
    _LOGGER.info("Migrated EZVIZ cloud entry %s to v%d", entry.entry_id, TARGET_VERSION)
    return True
