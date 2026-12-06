"""Options UI for live account settings and per-camera credentials."""

import logging
from typing import TYPE_CHECKING, Any, override

import probatio
from pyezvizapi.exceptions import (
    AuthTestResultFailed,
    DeviceException,
    EzvizAuthVerificationCode,
    HTTPError,
    InvalidURL,
    PyEzvizError,
)

from homeassistant.config_entries import ConfigFlowResult, OptionsFlowWithReload
from homeassistant.const import (
    CONF_IP_ADDRESS,
    CONF_PASSWORD,
    CONF_TIMEOUT,
    CONF_USERNAME,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector

from .camera_flow import (
    CameraCredentialFetchError,
    LocalControlValidationError,
    async_resolve_camera_credentials,
    async_validate_local_controls,
)
from .channel_flow import async_edit_stream, async_select_stream
from .const import (
    ATTR_SERIAL,
    CLOUD_STREAM_INDEXES,
    CONF_CAM_ENC_2FA_CODE,
    CONF_CAM_VERIFICATION_2FA_CODE,
    CONF_ENC_KEY,
    CONF_RTSP_USES_VERIFICATION_CODE,
    CONF_STREAM_SOURCE,
    DEFAULT_CAMERA_USERNAME,
    DEFAULT_FETCH_MY_KEY,
    DEFAULT_TIMEOUT,
    OPTIONS_KEY_CAMERAS,
    STREAM_SOURCE_RTSP,
)
from .credentials import CameraOptionsConflict, build_camera_options, camera_options
from .flow_validation import validate_timeout
from .local import (
    CONF_LOCAL_CONTROL_AUTH,
    LocalControlAuth,
    alarm_destination,
    local_controls_eligible,
    replace_alarm_destination,
    supports_guarded_alarm_destination,
)
from .local_motion import (
    CONF_LOCAL_MOTION,
    LocalMotionConfig,
    async_discover_motion,
    motion_selections,
    previous_destination,
    supports_local_motion,
)

if TYPE_CHECKING:
    from .coordinator import EzvizDataUpdateCoordinator
    from .runtime import EzvizConfigEntry, RuntimeCleanup

_LOGGER = logging.getLogger(__name__)


class _PlaybackCredentialSelector(selector.SelectSelector):
    """Render a native dropdown while retaining the existing boolean storage/API."""

    @override
    def __call__(self, data: Any) -> bool:
        """Accept old boolean submissions and normalize native dropdown values."""
        if type(data) is bool:
            return data
        return super().__call__(data) == "verification_code"


class EzvizOptionsFlowHandler(OptionsFlowWithReload):
    """Options flow to edit cloud and per-camera settings."""

    def __init__(self, config_entry: EzvizConfigEntry) -> None:
        """Initialize options flow."""
        self._motion_pending: tuple[RuntimeCleanup, dict[str, Any]] | None = None
        self._cam_serial: str
        self._camera_baseline: dict[str, Any] = {}
        self.lens_baseline: dict[str, Any] = {}
        self.lens_modes: dict[str, str] = {}
        self._rtsp_pending: tuple[RuntimeCleanup, dict[str, Any]] | None = None
        self._pending: dict | None = None  # hold values between edit -> 2FA
        self._prefill: dict | None = (
            None  # one-shot defaults when returning from 2FA fallback
        )

    async def async_step_init(self, user_input: Any | None = None) -> ConfigFlowResult:
        """Entry menu (bootstrap coordinator)."""
        menu = ["cloud", "camera_select"]
        if (
            self.config_entry.options.get(CONF_LOCAL_MOTION)
            or self._local_motion_cameras()
        ):
            menu.append(CONF_LOCAL_MOTION)
        return self.async_show_menu(step_id="init", menu_options=menu)

    @callback
    def _local_motion_cameras(self) -> dict[str, str]:
        """List eligible camera candidates from the current entry only."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is None or runtime.coordinator.shutting_down:
            return {}
        return {
            serial: data.get("name") or serial
            for serial, data in runtime.coordinator.data.items()
            if supports_local_motion(data)
        }

    async def async_step_local_motion(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enable or disable motion independently for a selected camera."""
        saved = motion_selections(self.config_entry.options.get(CONF_LOCAL_MOTION))
        cameras = {serial: serial for serial in saved} | self._local_motion_cameras()
        errors: dict[str, str] = {}
        if user_input is not None:
            serial, enable = user_input["serial"], user_input["enable"]
            runtime: RuntimeCleanup | None = getattr(
                self.config_entry, "runtime_data", None
            )
            if runtime is None or runtime.coordinator.shutting_down:
                return self.async_abort(reason="integration_unavailable")
            if serial not in cameras:
                errors["serial"] = "local_motion_camera_unavailable"
            elif enable and serial in saved:
                return self.async_abort(reason="local_motion_already_enabled")
            elif not enable and serial not in saved:
                return self.async_abort(reason="local_motion_not_enabled")
            else:
                if (
                    result := await self._async_change_motion(runtime, serial, enable)
                ) is not None:
                    return result
                errors["base"] = "local_motion_setup_failed"

        return self.async_show_form(
            step_id=CONF_LOCAL_MOTION,
            data_schema=probatio.Schema(
                {
                    probatio.Required("serial"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(value=serial, label=name)
                                for serial, name in cameras.items()
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    probatio.Required("enable", default=True): bool,
                }
            ),
            errors=errors,
        )

    async def _async_change_motion(
        self, runtime: RuntimeCleanup, serial: str, enable: bool
    ) -> ConfigFlowResult | None:
        """Serialize destination ownership changes for this loaded entry."""
        async with runtime.motion_lock:
            if (
                getattr(self.config_entry, "runtime_data", None) is not runtime
                or runtime.coordinator.shutting_down
            ):
                return self.async_abort(reason="integration_unavailable")
            saved = motion_selections(self.config_entry.options.get(CONF_LOCAL_MOTION))
            if runtime.motion_journal_failed or enable == (serial in saved):
                return self.async_abort(reason="integration_unavailable")
            options = None
            needs_confirmation = False
            error = None
            try:
                if enable:
                    config = await async_discover_motion(
                        self.hass, serial, self.coordinator.data[serial].get("local_ip")
                    )
                    prior = await self.coordinator.local_device(serial).async_execute(
                        alarm_destination
                    )
                    target = (config.bind_host, config.port)
                    options = config.as_options() | {
                        "previous_host": prior[0],
                        "previous_port": prior[1],
                        "write_tracking": True,
                    }
                    previous_destination(options)
                    if prior != target and not supports_guarded_alarm_destination():
                        error = "local_motion_sdk_upgrade"
                    needs_confirmation = prior not in ((None, None), target)
                elif serial in runtime.motion_writes or not saved[serial].get(
                    "write_tracking"
                ):
                    config = LocalMotionConfig.from_options(saved[serial])
                    prior = previous_destination(saved[serial])
                    target = (config.bind_host, config.port)
                    if prior != target:
                        await self.coordinator.local_device(serial).async_execute(
                            replace_alarm_destination, target, prior
                        )
                    await runtime.async_record_motion_write(serial, needed=False)
            except (
                KeyError,
                TypeError,
                ValueError,
                OSError,
                PyEzvizError,
                HomeAssistantError,
            ):
                return None

            if (
                getattr(self.config_entry, "runtime_data", None) is not runtime
                or runtime.coordinator.shutting_down
            ):
                return self.async_abort(reason="integration_unavailable")
            if enable and serial in motion_selections(
                self.config_entry.options.get(CONF_LOCAL_MOTION)
            ):
                return self.async_abort(reason="integration_unavailable")
            if error:
                return self.async_abort(reason=error)
            if needs_confirmation and options is not None:
                self._motion_pending = runtime, options
                return await self.async_step_local_motion_confirm()
            return self._save_motion(serial, options)

    async def async_step_local_motion_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Require explicit confirmation before replacing another destination."""
        if self._motion_pending is None:
            return self.async_abort(reason="integration_unavailable")
        runtime, options = self._motion_pending
        serial = options["serial"]
        if (
            getattr(self.config_entry, "runtime_data", None) is not runtime
            or runtime.coordinator.shutting_down
            or serial not in self._local_motion_cameras()
            or serial
            in motion_selections(self.config_entry.options.get(CONF_LOCAL_MOTION))
            or camera_options(self.config_entry, serial).get(CONF_LOCAL_CONTROL_AUTH)
            == LocalControlAuth.DISABLED
        ):
            return self.async_abort(reason="integration_unavailable")
        if user_input is not None:
            self._motion_pending = None
            if user_input.get("replace_destination") is True:
                return self._save_motion(serial, options)
            return await self.async_step_local_motion()
        return self.async_show_form(
            step_id="local_motion_confirm",
            description_placeholders={
                "previous": f"{options['previous_host']}:{options['previous_port']}",
                "destination": f"{options['bind_host']}:{options['port']}",
            },
            data_schema=probatio.Schema(
                {probatio.Required("replace_destination", default=False): bool}
            ),
        )

    @callback
    def _save_motion(
        self, serial: str, motion: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """Save this camera only, preserving the latest unrelated options."""
        options = dict(self.config_entry.options)
        selections = motion_selections(options.pop(CONF_LOCAL_MOTION, None))
        if motion is None:
            selections.pop(serial, None)
        else:
            selections[serial] = motion
        if selections:
            options[CONF_LOCAL_MOTION] = selections
        return self.async_create_entry(title="", data=options)

    async def async_step_camera_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Separate shared settings from lens quality without repeating camera selection."""
        return self.async_show_menu(
            step_id="camera_menu",
            menu_options=["camera_edit", "lens_streams", "playback_source"],
        )

    async def async_step_playback_source(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select live playback independently of saved RTSP paths and credentials."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is None or runtime.coordinator.shutting_down:
            return self.async_abort(reason="integration_unavailable")
        if self._cam_serial not in self.coordinator.data:
            return self.async_abort(reason="no_cameras")

        sources = (STREAM_SOURCE_RTSP, *CLOUD_STREAM_INDEXES)
        errors = {}
        if user_input is not None:
            try:
                options = build_camera_options(
                    self.config_entry,
                    self._cam_serial,
                    {CONF_STREAM_SOURCE: user_input[CONF_STREAM_SOURCE]},
                    expected=self._camera_baseline,
                )
            except CameraOptionsConflict:
                self._camera_baseline = camera_options(
                    self.config_entry, self._cam_serial
                )
                errors["base"] = "options_changed"
            else:
                return self.async_create_entry(title="", data=options)

        current = self._camera_baseline.get(CONF_STREAM_SOURCE, STREAM_SOURCE_RTSP)
        return self.async_show_form(
            step_id="playback_source",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_STREAM_SOURCE,
                        default=current if current in sources else STREAM_SOURCE_RTSP,
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(sources),
                            mode=selector.SelectSelectorMode.DROPDOWN,
                            translation_key=CONF_STREAM_SOURCE,
                        )
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_lens_streams(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure independent streams only for reported camera lenses."""
        return await async_select_stream(self, self._cam_serial, user_input)

    async def async_step_lens_stream_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Save stream choices without changing shared credentials."""
        return await async_edit_stream(self, self._cam_serial, user_input)

    @property
    def coordinator(self) -> EzvizDataUpdateCoordinator:
        """Resolve the live owner for each step, not a stale captured coordinator."""
        return self.config_entry.runtime_data.coordinator

    # ----- Cloud-level options -----

    async def async_step_cloud(self, user_input: Any | None = None) -> ConfigFlowResult:
        """Edit cloud account options (timeout only)."""
        opts = dict(self.config_entry.options)
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                opts[CONF_TIMEOUT] = validate_timeout(user_input[CONF_TIMEOUT])
            except probatio.Invalid:
                errors[CONF_TIMEOUT] = "invalid_timeout"
            else:
                return self.async_create_entry(title="", data=opts)

        schema = probatio.Schema(
            {
                probatio.Required(
                    CONF_TIMEOUT, default=opts.get(CONF_TIMEOUT, DEFAULT_TIMEOUT)
                ): probatio.All(int, probatio.Range(min=1, max=300)),
            }
        )
        return self.async_show_form(step_id="cloud", data_schema=schema, errors=errors)

    # ----- Camera selection -----

    async def async_step_camera_select(
        self, user_input: Any | None = None
    ) -> ConfigFlowResult:
        """Choose which camera to configure.

        coordinator.data is a mapping: serial -> { name, ip, device_category, ... }
        """
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is None or runtime.coordinator.shutting_down:
            return self.async_abort(reason="integration_unavailable")
        cameras = self.coordinator.data
        if not cameras:
            return self.async_abort(reason="no_cameras")

        choices = {
            serial: f"{info.get('name', 'Camera')} ({serial})"
            for serial, info in cameras.items()
        }

        if user_input is not None:
            self._rtsp_pending = None
            self._cam_serial = user_input["serial"]
            self._camera_baseline = camera_options(self.config_entry, self._cam_serial)
            return await self.async_step_camera_menu()

        return self.async_show_form(
            step_id="camera_select",
            data_schema=probatio.Schema(
                {probatio.Required("serial"): probatio.In(choices)}
            ),
        )

    # ----- Camera edit (may require 2FA) -----

    async def async_step_camera_edit(
        self,
        user_input: dict[str, Any] | None = None,
        *,
        errors: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Edit per-camera credentials; branch to 2FA if EZVIZ requires it."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is None or runtime.coordinator.shutting_down:
            return self.async_abort(reason="integration_unavailable")
        if self._cam_serial not in (self.coordinator.data or {}):
            return self.async_abort(reason="no_cameras")

        base_opts = dict(self.config_entry.options or {})
        per_cam = (base_opts.get(OPTIONS_KEY_CAMERAS, {}) or {}).get(
            self._cam_serial, {}
        )

        cam_info = self.coordinator.data[self._cam_serial]
        inferred_ip = cam_info["local_ip"]
        test_rtsp_default = False

        errors = errors or {}

        def _make_prefill(
            src: dict[str, Any] | None, ui: dict[str, Any] | None
        ) -> dict[str, Any]:
            src = src or {}
            ui = ui or {}
            return {
                CONF_USERNAME: src.get(
                    CONF_USERNAME,
                    ui.get(
                        CONF_USERNAME,
                        per_cam.get(CONF_USERNAME, DEFAULT_CAMERA_USERNAME),
                    ),
                ),
                CONF_PASSWORD: src.get(
                    CONF_PASSWORD, ui.get(CONF_PASSWORD, DEFAULT_FETCH_MY_KEY)
                ),
                CONF_ENC_KEY: src.get(
                    CONF_ENC_KEY,
                    ui.get(
                        CONF_ENC_KEY, per_cam.get(CONF_ENC_KEY, DEFAULT_FETCH_MY_KEY)
                    ),
                ),
                CONF_RTSP_USES_VERIFICATION_CODE: src.get(
                    CONF_RTSP_USES_VERIFICATION_CODE,
                    ui.get(
                        CONF_RTSP_USES_VERIFICATION_CODE,
                        per_cam.get(CONF_RTSP_USES_VERIFICATION_CODE, False),
                    ),
                ),
                "ephemeral_test_rtsp": ui.get("ephemeral_test_rtsp", test_rtsp_default),
                CONF_LOCAL_CONTROL_AUTH: src.get(
                    CONF_LOCAL_CONTROL_AUTH,
                    ui.get(
                        CONF_LOCAL_CONTROL_AUTH,
                        per_cam.get(CONF_LOCAL_CONTROL_AUTH, LocalControlAuth.DISABLED),
                    ),
                )
                if local_controls_eligible(cam_info)
                else LocalControlAuth.DISABLED,
            }

        if user_input is not None:
            self._rtsp_pending = None
            payload = {
                **user_input,
                CONF_IP_ADDRESS: inferred_ip,
                "cloud_account_username": self.config_entry.unique_id,
                ATTR_SERIAL: self._cam_serial,
            }

            try:
                resolved = await self._test_rtsp_credentials(payload)

                return self._camera_options_result(resolved)

            except LocalControlValidationError as err:
                errors[CONF_LOCAL_CONTROL_AUTH] = err.error_key
                self._prefill = _make_prefill(err.data, user_input)

            except CameraCredentialFetchError as err:
                errors[err.field] = err.error_key
                self._prefill = _make_prefill(err.data, user_input)

            except CameraOptionsConflict:
                self._camera_baseline = camera_options(
                    self.config_entry, self._cam_serial
                )
                self._pending = None
                self._prefill = None
                return await self.async_step_camera_edit(
                    errors={"base": "options_changed"}
                )

            except EzvizAuthVerificationCode:
                self._pending = {
                    **payload,
                    "ephemeral_test_rtsp": user_input.get("ephemeral_test_rtsp", False),
                    "cloud_account_username": self.config_entry.unique_id,
                    ATTR_SERIAL: self._cam_serial,
                }
                self._prefill = _make_prefill(payload, user_input)
                return await self.async_step_camera_edit_2fa()

            except AuthTestResultFailed as err:
                errors["base"] = "rtsp_auth_failed"
                self._prefill = _make_prefill(getattr(err, "data", None), user_input)

            except DeviceException as err:
                errors["base"] = "device_exception"
                self._prefill = _make_prefill(getattr(err, "data", None), user_input)

            except (InvalidURL, HTTPError, PyEzvizError) as err:
                errors["base"] = "cannot_connect"
                self._prefill = _make_prefill(getattr(err, "data", None), user_input)

            except Exception:
                _LOGGER.exception("Unexpected error in camera_edit")
                return self.async_abort(reason="unknown")

        pf = self._prefill or _make_prefill(per_cam, None)
        schema = probatio.Schema(
            {
                probatio.Required(CONF_USERNAME, default=pf[CONF_USERNAME]): str,
                probatio.Required(CONF_PASSWORD, default=pf[CONF_PASSWORD]): str,
                probatio.Required(CONF_ENC_KEY, default=pf[CONF_ENC_KEY]): str,
                probatio.Required(
                    CONF_RTSP_USES_VERIFICATION_CODE,
                    default="verification_code"
                    if pf[CONF_RTSP_USES_VERIFICATION_CODE]
                    else "encryption_key",
                ): _PlaybackCredentialSelector(
                    selector.SelectSelectorConfig(
                        options=["encryption_key", "verification_code"],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                        translation_key="rtsp_playback_auth",
                    )
                ),
                probatio.Optional(
                    CONF_LOCAL_CONTROL_AUTH, default=pf[CONF_LOCAL_CONTROL_AUTH]
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(LocalControlAuth)
                        if local_controls_eligible(cam_info)
                        else [LocalControlAuth.DISABLED],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                        translation_key=CONF_LOCAL_CONTROL_AUTH,
                    )
                ),
                probatio.Required(
                    "ephemeral_test_rtsp", default=pf["ephemeral_test_rtsp"]
                ): bool,
            }
        )
        return self.async_show_form(
            step_id="camera_edit",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "serial": self._cam_serial,
                "ip_address": inferred_ip,
            },
        )

    async def async_step_camera_edit_2fa(
        self, user_input: Any | None = None
    ) -> ConfigFlowResult:
        """Collect one-time 2FA codes; if VC fails but ENC works, return to camera_edit prefilled."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is None or runtime.coordinator.shutting_down:
            return self.async_abort(reason="integration_unavailable")
        if self._cam_serial not in (self.coordinator.data or {}):
            return self.async_abort(reason="no_cameras")

        if not self._pending:
            return await self.async_step_camera_edit()

        cam_info = (self.coordinator.data or {}).get(self._cam_serial, {}) or {}
        inferred_ip = cam_info.get("local_ip") or ""

        errors: dict[str, str] = {}
        if user_input is not None:
            data = {
                **self._pending,
                CONF_CAM_VERIFICATION_2FA_CODE: user_input.get(
                    CONF_CAM_VERIFICATION_2FA_CODE
                )
                or None,
                CONF_CAM_ENC_2FA_CODE: user_input.get(CONF_CAM_ENC_2FA_CODE) or None,
                CONF_IP_ADDRESS: inferred_ip,
            }
            try:
                resolved = await self._test_rtsp_credentials(data)

                return self._camera_options_result(resolved)

            except LocalControlValidationError as err:
                self._pending = None
                self._prefill = err.data
                return await self.async_step_camera_edit(
                    errors={CONF_LOCAL_CONTROL_AUTH: err.error_key}
                )

            except CameraCredentialFetchError as err:
                self._pending = None
                self._prefill = err.data
                return await self.async_step_camera_edit(
                    errors={err.field: err.error_key}
                )

            except CameraOptionsConflict:
                self._camera_baseline = camera_options(
                    self.config_entry, self._cam_serial
                )
                self._pending = None
                self._prefill = None
                return await self.async_step_camera_edit(
                    errors={"base": "options_changed"}
                )

            except EzvizAuthVerificationCode:
                # Still needs a code
                errors["base"] = "verification_required"

            except AuthTestResultFailed as err:
                errors["base"] = "rtsp_auth_failed"
                self._prefill = getattr(err, "data", None)
                return await self.async_step_camera_edit(errors=errors)

            except DeviceException as err:
                # If VC path failed but ENC exists, bounce back to edit with ENC preselected
                errors["base"] = "device_exception"
                self._prefill = getattr(err, "data", None)
                return await self.async_step_camera_edit(errors=errors)

            except (InvalidURL, HTTPError, PyEzvizError) as err:
                errors["base"] = "cannot_connect"
                self._prefill = getattr(err, "data", None)
                return await self.async_step_camera_edit(errors=errors)

            except Exception:
                _LOGGER.exception("Unexpected error in camera_edit_2fa")
                return self.async_abort(reason="unknown")

        schema = probatio.Schema(
            {
                probatio.Optional(CONF_CAM_VERIFICATION_2FA_CODE, default=""): str,
                probatio.Optional(CONF_CAM_ENC_2FA_CODE, default=""): str,
            }
        )
        return self.async_show_form(
            step_id="camera_edit_2fa",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "serial": self._cam_serial,
                "ip_address": inferred_ip or "",
            },
        )

    @callback
    def _validated_camera_options(self, resolved: dict[str, Any]) -> dict[str, Any]:
        """Compare the proposed patch against the current entry without saving."""
        patch = {
            CONF_USERNAME: resolved[CONF_USERNAME],
            CONF_PASSWORD: resolved[CONF_PASSWORD],
            CONF_ENC_KEY: resolved[CONF_ENC_KEY],
            CONF_RTSP_USES_VERIFICATION_CODE: resolved[
                CONF_RTSP_USES_VERIFICATION_CODE
            ],
        }
        auth = resolved.get(
            CONF_LOCAL_CONTROL_AUTH,
            self._camera_baseline.get(
                CONF_LOCAL_CONTROL_AUTH, LocalControlAuth.DISABLED
            ),
        )
        if auth == LocalControlAuth.DISABLED and self._cam_serial in motion_selections(
            self.config_entry.options.get(CONF_LOCAL_MOTION)
        ):
            raise AbortFlow("disable_local_motion_before_lan_control")
        if (
            auth != LocalControlAuth.DISABLED
            or CONF_LOCAL_CONTROL_AUTH in self._camera_baseline
        ):
            patch[CONF_LOCAL_CONTROL_AUTH] = auth
        if "local_rtsp" in camera_options(self.config_entry, self._cam_serial):
            patch[
                "local_rtsp"
            ] = {}  # Clear credentials from the superseded, unpublished form.
        return build_camera_options(
            self.config_entry, self._cam_serial, patch, expected=self._camera_baseline
        )

    @callback
    def _camera_options_result(
        self, resolved: dict[str, Any], *, description: str | None = None
    ) -> ConfigFlowResult:
        """Offer an explicit action or save only after the requested checks pass."""
        if resolved.pop("ephemeral_enable_rtsp", False):
            self._pending = None
            self._rtsp_pending = (self.config_entry.runtime_data, resolved)
            return self._rtsp_enable_form()
        options = self._validated_camera_options(resolved)
        self._pending = self._prefill = self._rtsp_pending = None
        return self.async_create_entry(title="", data=options, description=description)

    @callback
    def _rtsp_enable_form(self) -> ConfigFlowResult:
        """No writes or option commits occur while presenting the offer."""
        return self.async_show_form(
            step_id="rtsp_enable",
            data_schema=probatio.Schema(
                {probatio.Required("enable_rtsp", default=False): bool}
            ),
            description_placeholders={"serial": self._cam_serial},
        )

    @callback
    def _validate_rtsp_offer(self, runtime: RuntimeCleanup) -> None:
        """Do not migrate consent to a reloaded owner or a removed camera."""
        reason = None
        if (
            getattr(self.config_entry, "runtime_data", None) is not runtime
            or runtime.coordinator.config_entry is not self.config_entry
            or runtime.coordinator.shutting_down
        ):
            reason = "integration_unavailable"
        else:
            snapshot = runtime.coordinator.inventory_snapshot
            health = snapshot.health.get(self._cam_serial) if snapshot else None
            if self._cam_serial not in (runtime.coordinator.data or {}) or (
                health is not None and health.present is False
            ):
                reason = "no_cameras"
        if reason:
            self._rtsp_pending = self._pending = self._prefill = None
            raise AbortFlow(reason)

    async def async_step_rtsp_enable(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """A consumed affirmative submission permits one owned enable attempt."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is None or runtime.coordinator.shutting_down:
            self._rtsp_pending = self._pending = self._prefill = None
            return self.async_abort(reason="integration_unavailable")
        if self._cam_serial not in (self.coordinator.data or {}):
            self._rtsp_pending = self._pending = self._prefill = None
            return self.async_abort(reason="no_cameras")
        if self._rtsp_pending is None:
            return await self.async_step_camera_edit()
        owner, resolved = self._rtsp_pending
        self._validate_rtsp_offer(owner)
        if user_input is None:
            return self._rtsp_enable_form()
        self._rtsp_pending = None
        self._prefill = {**resolved, "ephemeral_test_rtsp": True}
        enable = user_input["enable_rtsp"] is True

        @callback
        def validate_options() -> None:
            self._validate_rtsp_offer(owner)
            self._validated_camera_options(resolved)

        try:
            # Check again inside the shared lock, not before potentially queued IO.
            if enable:
                await owner.coordinator.local_rtsp_coordinator(
                    self._cam_serial
                ).async_set_enabled(
                    True, options=resolved, precondition=validate_options
                )
        except CameraOptionsConflict:
            self._camera_baseline = camera_options(self.config_entry, self._cam_serial)
            self._prefill = None
            return await self.async_step_camera_edit(errors={"base": "options_changed"})
        except AbortFlow:
            raise
        except (
            HomeAssistantError,
            PyEzvizError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
        ):
            return await self.async_step_camera_edit(
                errors={"base": "rtsp_enable_unverified"}
            )
        try:
            self._validate_rtsp_offer(owner)
            await self._probe_rtsp(resolved)
            self._validate_rtsp_offer(owner)
            return self._camera_options_result(
                resolved,
                description="rtsp_enabled_and_tested"
                if enable
                else "rtsp_tested_without_enable",
            )
        except CameraOptionsConflict:
            self._camera_baseline = camera_options(self.config_entry, self._cam_serial)
            self._prefill = None
            return await self.async_step_camera_edit(
                errors={
                    "base": "rtsp_enabled_options_changed"
                    if enable
                    else "options_changed"
                }
            )
        except AuthTestResultFailed:
            return await self.async_step_camera_edit(
                errors={
                    "base": "rtsp_enabled_test_failed" if enable else "rtsp_auth_failed"
                }
            )
        except PyEzvizError, OSError, ValueError:
            return await self.async_step_camera_edit(
                errors={
                    "base": "rtsp_enabled_test_failed" if enable else "cannot_connect"
                }
            )

    async def _probe_rtsp(self, resolved: dict[str, Any]) -> None:
        """Run the existing explicit SDK wake/DESCRIBE probe, not a media test."""
        data = {
            **resolved,
            CONF_IP_ADDRESS: self.coordinator.data[self._cam_serial]["local_ip"],
            "cloud_account_username": self.config_entry.unique_id,
            ATTR_SERIAL: self._cam_serial,
            "ephemeral_test_rtsp": True,
        }
        await async_resolve_camera_credentials(
            self.coordinator, data, self._camera_baseline, self._cam_serial
        )

    async def _test_rtsp_credentials(self, data: dict) -> dict:
        """Resolve keys, always validate enabled LAN control, then optionally test RTSP."""
        requested = bool(data.get("ephemeral_test_rtsp"))
        resolved = await async_resolve_camera_credentials(
            self.coordinator,
            data,
            self._camera_baseline,
            self._cam_serial,
            test_rtsp=False,
        )
        try:
            rtsp_state = await async_validate_local_controls(
                self.coordinator, self._cam_serial, resolved
            )
        except LocalControlValidationError as err:
            err.data = {**err.data, "ephemeral_test_rtsp": requested}
            raise
        if requested:
            if rtsp_state is False:
                resolved["ephemeral_enable_rtsp"] = True
            else:
                await self._probe_rtsp(resolved)
        return resolved
