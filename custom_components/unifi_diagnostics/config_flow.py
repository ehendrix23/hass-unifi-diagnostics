"""Select an existing UniFi entry; never request credentials."""

import probatio

from homeassistant import config_entries
from homeassistant.helpers import selector

from .const import CONF_SOURCE_ENTRY, DOMAIN


class UniFiDiagnosticsConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        entries = {
            entry.entry_id: entry
            for entry in self.hass.config_entries.async_entries(
                "unifi", include_ignore=False, include_disabled=False
            )
            if entry.state is config_entries.ConfigEntryState.LOADED
        }
        if not entries:
            return self.async_abort(reason="no_unifi")
        errors = {}
        if user_input is not None:
            source = entries.get(user_input.get(CONF_SOURCE_ENTRY))
            if source is not None:
                await self.async_set_unique_id(source.entry_id)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"UniFi Diagnostics ({source.title})",
                    data={CONF_SOURCE_ENTRY: source.entry_id},
                )
            errors["base"] = "source_unavailable"
        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema({
                probatio.Required(CONF_SOURCE_ENTRY): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=[
                        {"value": entry.entry_id, "label": entry.title}
                        for entry in entries.values()
                    ], mode=selector.SelectSelectorMode.DROPDOWN)
                ),
            }),
            errors=errors,
        )
