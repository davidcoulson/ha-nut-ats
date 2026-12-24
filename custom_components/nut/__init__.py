"""The nut component."""

import contextlib
import hashlib
from dataclasses import dataclass
import importlib
import importlib.util
import json
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aionut import AIONUTClient, NUTError

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    CONF_ALIAS,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_RESOURCES,
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, format_mac
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.loader import (
    BASE_PRELOAD_PLATFORMS,
    DATA_CUSTOM_COMPONENTS,
    DATA_INTEGRATIONS,
    async_get_custom_components,
)

try:
    from homeassistant.helpers.translation import async_invalidate_translations
except ImportError:  # Home Assistant before 2026.11
    from homeassistant.helpers.translation import _async_get_translations_cache

    def async_invalidate_translations(
        hass: HomeAssistant, integrations: set[str]
    ) -> None:
        """Forget the names read from translations, so the next use reads the files again."""
        data = _async_get_translations_cache(hass).cache_data
        for loaded in data.loaded.values():
            loaded.difference_update(integrations)
        for categories in data.cache.values():
            for components in categories.values():
                for domain in integrations:
                    components.pop(domain, None)


from .const import DOMAIN, PLATFORMS
from .coordinator import NutConfigEntry, NutCoordinator, NutRuntimeData

# Bound device-provided counts before creating per-outlet entities (large PDUs included).
MAX_OUTLETS = 1024

NUT_FAKE_SERIAL = ["unknown", "blank"]

_LOGGER = logging.getLogger(__name__)


def outlet_numbers_from_status(status: dict[str, str]) -> set[int]:
    """Return the outlet numbers reported by the device.

    Use ``outlet.count`` when the device reports it. Otherwise fall back to
    discovering outlets from ``outlet.<n>.*`` status keys, so devices that
    expose switchable outlets without reporting a count are still detected.
    Limit discovery to 1024 outlets (including large PDUs) to bound allocations
    from device-provided values. Invalid counts fail setup or the current poll.
    """
    if (num_outlets := status.get("outlet.count")) is not None:
        if (
            not num_outlets.isascii()
            or not num_outlets.isdecimal()
            or len(num_outlets) > 4
            or (count := int(num_outlets)) > MAX_OUTLETS
        ):
            raise NUTError(f"Invalid outlet.count value: {num_outlets}")
        return set(range(1, count + 1))

    outlet_numbers: set[int] = set()
    prefix = "outlet."
    for key in status:
        rest = key.removeprefix(prefix)
        if rest == key:
            continue
        number = rest.split(".", 1)[0]
        if (
            number.isascii()
            and number.isdecimal()
            and len(number) <= 4
            and 0 < int(number) <= MAX_OUTLETS
        ):
            outlet_numbers.add(int(number))

    return outlet_numbers


async def async_setup_entry(hass: HomeAssistant, entry: NutConfigEntry) -> None:
    """Set up Network UPS Tools (NUT) from a config entry."""
    _register_reload_code(hass)

    # strip out the stale options CONF_RESOURCES,
    # maintain the entry in data in case of version rollback
    if CONF_RESOURCES in entry.options:
        new_data = {**entry.data, CONF_RESOURCES: entry.options[CONF_RESOURCES]}
        new_options = {k: v for k, v in entry.options.items() if k != CONF_RESOURCES}
        hass.config_entries.async_update_entry(
            entry, data=new_data, options=new_options
        )

    config = entry.data
    host = config[CONF_HOST]
    port = config[CONF_PORT]

    alias = config.get(CONF_ALIAS)
    username = config.get(CONF_USERNAME)
    password = config.get(CONF_PASSWORD)
    if CONF_SCAN_INTERVAL in entry.options:
        current_options = {**entry.options}
        current_options.pop(CONF_SCAN_INTERVAL)
        hass.config_entries.async_update_entry(entry, options=current_options)

    data = PyNUTData(host, port, alias, username, password)

    entry.async_on_unload(data.async_shutdown)

    coordinator = NutCoordinator(hass, data, entry)

    # Fetch initial data so we have data when entities subscribe
    await coordinator.async_config_entry_first_refresh()

    # Note that async_listen_once is not used here because the listener
    # could be removed after the event is fired.
    entry.async_on_unload(
        hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, data.async_shutdown)
    )
    status = coordinator.data

    _LOGGER.debug("NUT Sensors Available: %s", status or None)

    device_registry = dr.async_get(hass)
    if entry.unique_id is None and device_registry.async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    ):
        # Legacy entries may already own entities identified by their entry ID.
        unique_id = entry.entry_id
    else:
        unique_id = entry.unique_id or _unique_id_from_status(status) or entry.entry_id
    if entry.unique_id is None and unique_id != entry.entry_id:
        hass.config_entries.async_update_entry(entry, unique_id=unique_id)

    entry.runtime_data = NutRuntimeData(
        coordinator, data, unique_id, coordinator.user_available_commands
    )

    device_info = dr.DeviceInfo(
        identifiers={(DOMAIN, unique_id)},
        name=data.name.title(),
        manufacturer=data.device_info.manufacturer,
        model=data.device_info.model,
        model_id=data.device_info.model_id,
        sw_version=data.device_info.firmware,
        serial_number=data.device_info.serial,
        suggested_area=data.device_info.device_location,
    )
    if data.device_info.mac_address is not None:
        device_info.connections = {
            (CONNECTION_NETWORK_MAC, data.device_info.mac_address)
        }

    device_registry = dr.async_get(hass)
    device_registry.async_get_or_create_from_info(
        config_entry_id=entry.entry_id, device_info=device_info
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await _async_setup_entry_done(hass)


async def async_unload_entry(hass: HomeAssistant, entry: NutConfigEntry) -> None:
    """Unload a config entry."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    _unload_entry_done(hass, entry)


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: NutConfigEntry,
    device_entry: dr.AnyDeviceEntry,
) -> bool:
    """Remove NUT config entry from a device."""
    return not any(
        identifier
        for identifier in device_entry.identifiers
        if identifier[0] == DOMAIN
        and identifier[1] in config_entry.runtime_data.unique_id
    )


def _strip_optional(value: str | None) -> str | None:
    """Strip whitespace from an optional string value."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _manufacturer_from_status(status: dict[str, str]) -> str | None:
    """Find the best manufacturer value from the status."""
    return (
        status.get("device.mfr")
        or status.get("ups.mfr")
        or status.get("ups.vendorid")
        or status.get("driver.version.data")
    )


def _model_from_status(status: dict[str, str]) -> str | None:
    """Find the best model value from the status."""
    return (
        status.get("device.model")
        or status.get("ups.model")
        or status.get("ups.productid")
    )


def _firmware_from_status(status: dict[str, str]) -> str | None:
    """Find the best firmware value from the status."""
    return status.get("ups.firmware") or status.get("ups.firmware.aux")


def _serial_from_status(status: dict[str, str]) -> str | None:
    """Find the best serial value from the status."""
    serial = status.get("device.serial") or status.get("ups.serial")
    if serial and (
        serial.lower() in NUT_FAKE_SERIAL or serial.count("0") == len(serial.strip())
    ):
        return None
    return serial


def _unique_id_from_status(status: dict[str, str]) -> str | None:
    """Find the best unique id value from the status."""
    serial = _serial_from_status(status)
    # We must have a serial for this to be unique
    if not serial:
        return None

    manufacturer = _manufacturer_from_status(status)
    model = _model_from_status(status)

    unique_id_group = []
    if manufacturer:
        unique_id_group.append(manufacturer)
    if model:
        unique_id_group.append(model)
    if serial:
        unique_id_group.append(serial)
    return "_".join(unique_id_group)


@dataclass
class NUTDeviceInfo:
    """Device information for NUT."""

    manufacturer: str | None = None
    model: str | None = None
    model_id: str | None = None
    firmware: str | None = None
    serial: str | None = None
    mac_address: str | None = None
    device_location: str | None = None


class PyNUTData:
    """Stores the data retrieved from NUT.

    For each entity to use, acts as the single point responsible for fetching
    updates from the server.
    """

    def __init__(
        self,
        host: str,
        port: int,
        alias: str | None,
        username: str | None,
        password: str | None,
        persistent: bool = True,
    ) -> None:
        """Initialize the data object."""

        self._host = host
        self._alias = alias

        self._client = AIONUTClient(self._host, port, username, password, 5, persistent)
        self.ups_list: dict[str, str] | None = None
        self.device_name: str | None = None
        self._status: dict[str, str] | None = None
        self._device_info: NUTDeviceInfo | None = None

    @property
    def status(self) -> dict[str, str] | None:
        """Get latest update if throttle allows. Return status."""
        return self._status

    @property
    def name(self) -> str:
        """Return the name of the NUT device."""
        return self._alias or f"Nut-{self._host}"

    @property
    def device_info(self) -> NUTDeviceInfo:
        """Return the device info for the ups."""
        return self._device_info or NUTDeviceInfo()

    async def _async_get_alias(self) -> str | None:
        """Get the ups alias from NUT."""
        if not (ups_list := await self._client.list_ups()):
            _LOGGER.error("Empty list while getting NUT ups aliases")
            return None
        self.ups_list = ups_list
        return list(ups_list)[0]

    def _get_device_info(self) -> NUTDeviceInfo | None:
        """Get the ups device info from NUT."""
        if not self._status:
            return None

        manufacturer = _strip_optional(_manufacturer_from_status(self._status))
        model = _strip_optional(_model_from_status(self._status))
        model_id: str | None = _strip_optional(self._status.get("device.part"))
        firmware = _strip_optional(_firmware_from_status(self._status))
        serial = _strip_optional(_serial_from_status(self._status))
        mac_address = _strip_optional(self._status.get("device.macaddr"))
        if mac_address is not None:
            mac_address = format_mac(mac_address.replace(" ", ":"))
        device_location: str | None = _strip_optional(
            self._status.get("device.location")
        )
        return NUTDeviceInfo(
            manufacturer,
            model,
            model_id,
            firmware,
            serial,
            mac_address,
            device_location,
        )

    async def _async_get_status(self) -> dict[str, str]:
        """Get the ups status from NUT."""
        if self._alias is None:
            self._alias = await self._async_get_alias()
        if TYPE_CHECKING:
            assert self._alias is not None
        status = await self._client.list_vars(self._alias)
        if not status:
            return status
        # a driver formatting a missing C string reports the literal (null)
        return {key: value for key, value in status.items() if value != "(null)"}

    async def async_update(self) -> dict[str, str]:
        """Fetch the latest status from NUT."""
        self._status = await self._async_get_status()
        if self._device_info is None:
            self._device_info = self._get_device_info()
        if self.device_name is None:
            self.device_name = self.name.title()
        return self._status

    async def async_run_command(self, command_name: str) -> None:
        """Invoke instant command in UPS."""
        if TYPE_CHECKING:
            assert self._alias is not None

        try:
            await self._client.run_command(self._alias, command_name)
        except NUTError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="nut_command_error",
                translation_placeholders={
                    "command_name": command_name,
                    "err": str(err),
                },
            ) from err

    async def async_list_commands(self) -> set[str] | None:
        """Fetch the list of supported commands."""
        if TYPE_CHECKING:
            assert self._alias is not None

        try:
            return await self._client.list_commands(self._alias)
        except NUTError as err:
            _LOGGER.error("Error retrieving supported commands %s", err)
            return None

    @callback
    def async_shutdown(self, _: Event | None = None) -> None:
        """Shutdown the client connection."""
        self._client.shutdown()


def _import_code(package: str) -> None:
    """Import the new code in the import executor, not the event loop.

    After an unload HA still lists "<domain>.<platform>" as loaded, so it
    would import the new modules in the event loop (and warn about it);
    once they are in sys.modules its own import is a cache hit.
    """
    module = importlib.import_module(package)
    # The new module's list, plus what HA preloads with a package (diagnostics, ...).
    for name in (*module.PLATFORMS, *BASE_PRELOAD_PLATFORMS):
        if importlib.util.find_spec(f"{package}.{name}") is not None:
            importlib.import_module(f"{package}.{name}")


def _syntax_error() -> str | None:
    """Return the first .py file of the package that does not compile.

    Formatted "file line N: message".
    """
    root = Path(__file__).parent
    for path in sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts):
        try:
            compile(path.read_bytes(), str(path), "exec")
        except (SyntaxError, ValueError) as err:
            line = getattr(err, "lineno", None)
            return f"{path.relative_to(root)} line {line}: {getattr(err, 'msg', err)}"
    return None


def _forget_code(
    hass: HomeAssistant, package: str, domain: str
) -> list[tuple[dict[str, Any], str, object]]:
    """Drop a package's modules so the next setup imports them from disk again.

    Home Assistant keeps its own copy of each imported integration module
    (hass.data["components"], keyed "<domain>" and "<domain>.<platform>") next
    to sys.modules; both have to go. Returns what was dropped, for _restore_code.
    """
    dropped: list[tuple[dict[str, Any], str, object]] = []
    for cache, root in (
        (sys.modules, package),
        (hass.data.get("components", {}), domain),
        (hass.data.get("missing_platforms", {}), domain),
    ):
        names = [n for n in cache if n == root or n.startswith(root + ".")]
        dropped.extend((cache, name, cache.pop(name)) for name in names)
    importlib.invalidate_caches()  # a file added since the last import may not be found
    return dropped


def _restore_code(
    hass: HomeAssistant,
    package: str,
    domain: str,
    dropped: list[tuple[dict[str, Any], str, object]],
) -> None:
    """Swap the new modules out and the ones _forget_code dropped back in."""
    _forget_code(hass, package, domain)
    for cache, name, module in dropped:
        cache[name] = module
    # The import set custom_components.<domain> to the new package; `from
    # custom_components import <domain>` reads that attribute, not sys.modules.
    parent, _, child = package.rpartition(".")
    setattr(sys.modules[parent], child, sys.modules[package])


_RELOADING = f"{DOMAIN}_hot_reload_running"
_BLOCKED = f"{DOMAIN}_hot_reload_blocked"  # a rollback left new code running: restart


def _register_reload_code(hass: HomeAssistant) -> None:
    """Dev: <domain>.reload_code loads the Python files from disk without a restart.

    A syntax error is found before anything is unloaded; an error while importing or
    setting up puts the previous code back (in memory only: a module imported lazily
    later loads the new file). The same code is in every integration with ha-hot-reload,
    which fires the same hot_reload event.
    """

    async def _async_setup_component() -> None:
        component = sys.modules[__name__]
        # Registers the integration's services again; False is how async_setup says it
        # failed.
        if (
            hasattr(component, "async_setup")
            and await component.async_setup(hass, {}) is False
        ):
            raise HomeAssistantError(f"{DOMAIN}'s async_setup returned False")

    async def _reload_code(call: ServiceCall) -> None:
        try:
            await _async_reload_once()
        except Exception as err:
            _fire(call, ok=False, error=str(err))
            raise
        _fire(call, ok=True)

    def _fire(call: ServiceCall, *, ok: bool, error: str | None = None) -> None:
        # This module as it is now: the new code after a reload, the old one after a
        # rollback.
        running = getattr(sys.modules.get(__name__), "_CODE_VERSION", _CODE_VERSION)
        # This handler's own module is the code that was running when the action was
        # called.
        data = {
            "domain": DOMAIN,
            "ok": ok,
            "version": running,
            "previous_version": _CODE_VERSION,
            "error": error,
        }
        hass.bus.async_fire("hot_reload", data, context=call.context)

    async def _async_reload_once() -> None:
        # A plain hass.data key, so it outlives the module swap: two overlapping reloads
        # would snapshot each other's half-imported code.
        if hass.data.get(_RELOADING):
            raise HomeAssistantError(f"{DOMAIN} is already reloading its code")
        if hass.data.get(_BLOCKED):
            raise HomeAssistantError(
                f"{DOMAIN}'s last rollback left the new code running; "
                "restart Home Assistant"
            )
        hass.data[_RELOADING] = True
        try:
            await _async_reload_code()
            # Only once every entry runs the new code, and with its handlers: a rollback
            # or a later entry's failure must leave the repair standing.
            new = sys.modules[__name__]
            new._clear_restart_repairs(hass)
            hass.data.setdefault(_DATA, {})["sweeping"] = True
            await new._async_clear_if_same_code(hass)
        finally:
            hass.data.pop(_RELOADING, None)
            hass.data.get(_DATA, {}).pop("sweeping", None)
        # A repair raised while reloading was left to this check, whatever runs now.
        if hass.data.get(_DATA, {}).pop("recheck", False):
            await sys.modules[__name__]._async_clear_if_same_code(hass)

    async def _async_reload_code() -> None:
        # Checked before anything is unloaded, so a typo costs nothing.
        if problem := await hass.async_add_executor_job(_syntax_error):
            raise HomeAssistantError(
                f"{DOMAIN} was not reloaded: {problem}. The running code is unchanged"
            )
        hass.data.pop(
            DATA_CUSTOM_COMPONENTS, None
        )  # so the next line scans the folder again
        integration = (await async_get_custom_components(hass)).get(DOMAIN)
        if integration is None:
            raise HomeAssistantError(
                f"{DOMAIN} was not reloaded: Home Assistant does not accept the files on "
                "disk; see the log. The running code is unchanged"
            )
        # Disabled and ignored entries are never set up, so they are not ours to reload.
        entries = hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        )
        unloaded: list[ConfigEntry[Any]] = []
        try:
            for entry in entries:
                # Kept from before the unload: a destroyed platform leaves Home
                # Assistant's list.
                platforms = [
                    p
                    for p in async_get_platforms(hass, DOMAIN)
                    if p.config_entry is entry
                ]
                if not await hass.config_entries.async_unload(entry.entry_id):
                    # Its platforms are torn down one by one and some may be gone
                    # already; only a restart makes that entry whole again.
                    raise HomeAssistantError(
                        f"{DOMAIN}: {entry.title} did not unload "
                        "and may be partly torn down"
                    )
                # Home Assistant swallows an entity's removal error and still reports
                # success.
                if any(p.entities for p in platforms):
                    hass.data[_BLOCKED] = (
                        True  # old entities live on: only a restart helps
                    )
                    raise HomeAssistantError(
                        f"{DOMAIN}: {entry.title} unloaded but left entities behind"
                    )
                unloaded.append(entry)
        except Exception as err:
            hass.data[_BLOCKED] = (
                True  # an entry may be partly torn down: only a restart helps
            )
            # The old code is still in place: bring back what this call already
            # unloaded.
            down = await _async_set_up(unloaded)
            note = f"; {down} did not set up again either" if down else ""
            raise HomeAssistantError(f"{err}{note}; restart Home Assistant") from err
        # In case async_unload_entry does not call _unload_entry_done.
        _stop_listening(hass)
        previous = _forget_code(hass, __name__, DOMAIN)
        # Home Assistant's record lists the files as they were at startup and caches entity
        # names: replaced in one step (others look it up meanwhile); a rollback restores it.
        records = hass.data[DATA_INTEGRATIONS]
        previous.append((records, DOMAIN, records[DOMAIN]))
        records[DOMAIN] = integration
        async_invalidate_translations(hass, {DOMAIN})
        # Importing config_flow registers the new flow class; a rollback puts this one
        # back.
        old_flow = config_entries.HANDLERS.get(DOMAIN)
        try:
            await hass.async_add_import_executor_job(_import_code, __name__)
            await _async_setup_component()
            for entry in entries:
                # Looked up again: the entry may have been removed or set up meanwhile.
                current = hass.config_entries.async_get_entry(entry.entry_id)
                if current is not None and current.state is ConfigEntryState.NOT_LOADED:
                    await hass.config_entries.async_setup(entry.entry_id)
        except Exception as err:
            await _async_roll_back(previous, old_flow)
            raise HomeAssistantError(
                f"{DOMAIN}'s new code did not load ({err}), so the previous code is "
                f"running again. Fix it and call {DOMAIN}.reload_code again"
            ) from err
        entries = [
            e for e in entries if hass.config_entries.async_get_entry(e.entry_id)
        ]  # not removed
        # A setup error is the new code's fault; a retry (the device is offline) is not.
        if broken := [
            e.title for e in entries if e.state is ConfigEntryState.SETUP_ERROR
        ]:
            await _async_roll_back(previous, old_flow)
            raise HomeAssistantError(
                f"{DOMAIN}'s new code did not set up {broken}, so the previous code "
                "is running again; see the log"
            )
        if waiting := [
            e.title for e in entries if e.state is not ConfigEntryState.LOADED
        ]:
            raise HomeAssistantError(
                f"{DOMAIN} is not set up yet for {waiting}; see the log"
            )

    async def _async_set_up(entries: list[ConfigEntry[Any]]) -> list[str]:
        """Set each entry up, whatever happens to the others.

        Returns the titles that are down. Retrying (the device is offline) finishes by
        itself, so it does not count as down.
        """
        ok = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY)
        down = []
        for entry in entries:
            with contextlib.suppress(Exception):  # the state below says what happened
                await hass.config_entries.async_setup(entry.entry_id)
            if entry.state not in ok:
                down.append(entry.title)
        return down

    async def _async_roll_back(
        previous: list[tuple[dict[str, Any], str, object]],
        old_flow: type[config_entries.ConfigFlow] | None,
    ) -> None:
        """Put the code that ran before back and set the entries up on it."""
        # Listed again: an entry removed meanwhile is gone, one added meanwhile runs the
        # new code.
        entries = hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        )
        # A retrying entry is cancelled and reset by its unload, so it needs setting up
        # again.
        running = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY)
        was_running = {e.entry_id for e in entries if e.state in running}
        unloaded: list[ConfigEntry[Any]] = []
        stuck: dict[str, str] = {}  # entry_id -> title: still running the new code
        cleanup_failed: set[str] = set()  # entry_ids whose platforms may outlive a swap
        for entry in entries:  # every entry, even after one that will not unload
            platforms = [
                p for p in async_get_platforms(hass, DOMAIN) if p.config_entry is entry
            ]
            if entry.state in (
                ConfigEntryState.SETUP_ERROR,
                ConfigEntryState.SETUP_RETRY,
            ):
                # Home Assistant never unloads a failed setup, but the new code may have
                # set some platforms up before it failed (a retry is reset the same
                # way): their entities would outlive the rollback.
                for platform in platforms:
                    try:
                        cleaned = await hass.config_entries.async_forward_entry_unload(
                            entry, platform.domain
                        )
                    except Exception:
                        cleaned = False
                    # Older Home Assistant reports a platform that never loaded (it
                    # still lists it) as a failed unload: that is a failure only when
                    # something of it lives on (entities, or a pending retry). Entities
                    # left after an apparent success count too: a removal error is
                    # swallowed.
                    live = platform.entities or getattr(
                        platform, "_async_cancel_retry_setup", None
                    )
                    if platform.entities or (not cleaned and live):
                        cleanup_failed.add(entry.entry_id)
            try:
                ok = await hass.config_entries.async_unload(entry.entry_id)
            except Exception:  # e.g. OperationNotAllowed for FAILED_UNLOAD
                ok = False
            if ok:
                unloaded.append(entry)
                # Home Assistant swallows an entity's removal error and still reports
                # success.
                if any(p.entities for p in platforms):
                    cleanup_failed.add(entry.entry_id)
            else:
                stuck[entry.entry_id] = entry.title
        for entry in entries:  # entities may outlive a swap
            if entry.entry_id in cleanup_failed:
                stuck[entry.entry_id] = entry.title
        if stuck:
            hass.data[_BLOCKED] = True  # a second call would swap modules under it
            # The new code is still partly running, so swapping modules under it is
            # unsafe. Keep it, and bring back the entries that had been running on it.
            down = await _async_set_up(
                [
                    e
                    for e in unloaded
                    if e.entry_id in was_running and e.entry_id not in stuck
                ]
            )
            note = f"; {down} did not set up again" if down else ""
            # The entry setups above ran the candidate's _register_reload_code: put a
            # guard in its place.
            async_register_admin_service(
                hass, DOMAIN, "reload_code", _refuse_after_stuck_rollback
            )
            raise HomeAssistantError(
                f"{DOMAIN}'s new code failed and {list(stuck.values())} did not "
                "unload, so the previous code was not put back and the new code is "
                f"still running{note}; restart Home Assistant"
            )
        _stop_listening(hass)  # the candidate's setups may have started their own
        _restore_code(hass, __name__, DOMAIN, previous)
        if old_flow is None:
            config_entries.HANDLERS.pop(DOMAIN, None)
        else:
            config_entries.HANDLERS[DOMAIN] = old_flow
        await _async_setup_component()
        # Retrying (the device is offline) finishes by itself; anything else needs a
        # restart.
        if failed := await _async_set_up(entries):
            raise HomeAssistantError(
                f"{DOMAIN}'s new code failed, and the previous code did not set up "
                f"{failed} again either; restart Home Assistant"
            )

    async def _refuse_after_stuck_rollback(call: ServiceCall) -> None:
        raise HomeAssistantError(
            f"{DOMAIN}'s last rollback left the new code running; "
            "restart Home Assistant"
        )

    async_register_admin_service(hass, DOMAIN, "reload_code", _reload_code)


_CODE_VERSION: str = json.loads((Path(__file__).parent / "manifest.json").read_text())[
    "version"
]
# Our own hass.data key, so the integration's stays untouched.
_DATA = f"{DOMAIN}_hot_reload"


def _requirements() -> list[Any] | None:
    """Return the manifest's requirements on disk; None when it cannot be read."""
    try:
        manifest = json.loads((Path(__file__).parent / "manifest.json").read_text())
        return list(manifest.get("requirements", []))
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def _code_signature() -> str | None:
    """Return the sha256 of the package's .py files and the manifest's requirements."""
    try:
        root = Path(__file__).parent
        digest = hashlib.sha256()
        for path in sorted(
            p for p in root.rglob("*.py") if "__pycache__" not in p.parts
        ):
            digest.update(str(path.relative_to(root)).encode())
            digest.update(path.read_bytes())
        manifest = json.loads((root / "manifest.json").read_text())
        # New requirements are installed only when an integration first loads.
        digest.update(json.dumps(manifest.get("requirements", [])).encode())
    except (OSError, ValueError, AttributeError):  # unreadable or malformed manifest
        return None
    return digest.hexdigest()


# The code this import is. Home Assistant imports integrations in an executor, so
# reading the files here does not block the event loop; reload_code imports a fresh
# copy, hashed again.
_RUNNING_CODE: str | None = _code_signature()
_REQUIREMENTS: list[Any] | None = _requirements()


def _clear_restart_repairs(
    hass: HomeAssistant,
    *,
    any_version: bool = False,
    among: set[tuple[str, str]] | None = None,
) -> None:
    """Drop Marketplace's "Restart required" repairs for this integration.

    Without ``any_version``, only the repair for the version that is running: a repair
    for an update downloaded after this code was imported still waits for a reload.
    With ``among``, only the repairs with those keys: the ones that existed when a
    check began.
    """
    # New requirements are installed only by a restart, so a repair for them stays.
    if hass.data.get(_DATA, {}).get("requirements") != _REQUIREMENTS:
        return
    for (domain, issue_id), issue in list(ir.async_get(hass).issues.items()):
        if (
            domain == "marketplace"
            and issue_id.startswith("restart_required_")
            and issue.issue_domain == DOMAIN
            and (among is None or (domain, issue_id) in among)
            and (
                any_version
                or issue_id.rsplit("/", 1)[-1].removeprefix("v") == _CODE_VERSION
            )
        ):
            ir.async_delete_issue(hass, domain, issue_id)


async def _async_clear_if_same_code(hass: HomeAssistant) -> None:
    """If the Python on disk is the code running, there is nothing to restart for."""
    reloaded = hass.data.get(_DATA, {}).get(
        "sweeping", False
    )  # reload_code's own check
    if hass.data.get(_RELOADING) and not reloaded:
        hass.data.setdefault(_DATA, {})["recheck"] = True  # checked once it is done
        return
    # A repair raised during the check is judged by its own check.
    seen = set(ir.async_get(hass).issues)

    def read() -> tuple[str | None, list[Any] | None]:
        return _code_signature(), _requirements()

    signature, requirements = await hass.async_add_executor_job(read)
    # A reload may have started meanwhile: it clears, or rolls back and keeps it.
    reloaded = hass.data.get(_DATA, {}).get("sweeping", False)
    if hass.data.get(_RELOADING) and not reloaded:
        hass.data.setdefault(_DATA, {})["recheck"] = True
        return
    # The requirements installed are the first ones this process saw, not the reloaded
    # code's.
    if (
        _RUNNING_CODE is None
        or signature != _RUNNING_CODE
        or requirements != hass.data.get(_DATA, {}).get("requirements")
    ):
        return
    _clear_restart_repairs(hass, any_version=True, among=seen)


async def _async_setup_entry_done(hass: HomeAssistant) -> None:
    """Clear Marketplace's restart repairs at the end of a successful entry setup."""
    data = hass.data.setdefault(_DATA, {})
    # Installed by this process: outlives a reload.
    data.setdefault("requirements", _REQUIREMENTS)
    if "unsub" not in data:  # one listener for the integration, however many entries

        async def _on_issue(event: Event[Any]) -> None:
            if (
                event.data.get("action") in ("create", "update")
                and event.data.get("domain") == "marketplace"
                and str(event.data.get("issue_id", "")).startswith("restart_required_")
            ):
                await _async_clear_if_same_code(hass)

        # Listen before the sweep below, so a repair raised in between is not missed.
        data["unsub"] = hass.bus.async_listen(
            ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, _on_issue
        )
    if not hass.data.get(_RELOADING):  # a reload clears after the last entry is up
        _clear_restart_repairs(hass)
    await _async_clear_if_same_code(hass)


def _unload_entry_done(hass: HomeAssistant, entry: ConfigEntry[Any]) -> None:
    """Call after a successful unload: the last entry stops the listener."""
    if not any(
        e is not entry and e.state is ConfigEntryState.LOADED
        for e in hass.config_entries.async_entries(DOMAIN)
    ):
        _stop_listening(hass)


def _stop_listening(hass: HomeAssistant) -> None:
    if unsub := hass.data.get(_DATA, {}).pop("unsub", None):
        unsub()
