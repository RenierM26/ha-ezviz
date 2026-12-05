"""Test-only config entries with no Home Assistant plugin dependency."""

from homeassistant.config_entries import SOURCE_USER, ConfigEntry, ConfigEntryState


class AcceptanceEntry(ConfigEntry):
    """Register a real entry without starting an unmocked account setup."""

    def __init__(self, *, domain, data=None, options=None, unique_id=None):
        super().__init__(
            data=data or {},
            discovery_keys={},
            domain=domain,
            minor_version=1,
            options=options or {},
            source=SOURCE_USER,
            state=ConfigEntryState.NOT_LOADED,
            subentries_data=(),
            title="Synthetic",
            unique_id=unique_id,
            version=4,
        )

    def add_to_hass(self, hass):
        hass.config_entries._entries[self.entry_id] = self

    def mock_state(self, hass, state):
        self._async_set_state(hass, state, None)
