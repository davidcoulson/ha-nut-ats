"""The nut component."""

from dataclasses import dataclass
import importlib
import importlib.util
import json
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from aionut import AIONUTClient, NUTError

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
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.loader import BASE_PRELOAD_PLATFORMS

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

    _clear_marketplace_restart(hass)


async def async_unload_entry(hass: HomeAssistant, entry: NutConfigEntry) -> None:
    """Unload a config entry."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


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


def _forget_code(hass: HomeAssistant, package: str, domain: str) -> None:
    """Drop a package's modules so the next setup imports them from disk again.

    Home Assistant keeps its own copy of each imported integration module
    (hass.data["components"], keyed "<domain>" and "<domain>.<platform>") next
    to sys.modules; both have to go.
    """
    for cache, root in (
        (sys.modules, package),
        (hass.data.get("components", {}), domain),
        (hass.data.get("missing_platforms", {}), domain),
    ):
        for name in [n for n in cache if n == root or n.startswith(root + ".")]:
            del cache[name]
    importlib.invalidate_caches()  # a file added since the last import may not be found


def _register_reload_code(hass: HomeAssistant) -> None:
    """Dev: nut.reload_code loads the Python files from disk without a restart."""

    async def _reload_code(call: ServiceCall) -> None:
        # Disabled and ignored entries are never set up, so they are not ours to reload.
        entries = hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        )
        for entry in entries:
            if not await hass.config_entries.async_unload(entry.entry_id):
                raise HomeAssistantError(
                    f"{DOMAIN} did not unload; restart Home Assistant instead"
                )
        _forget_code(hass, __name__, DOMAIN)
        try:
            await hass.async_add_import_executor_job(_import_code, __name__)
        except Exception as err:
            # This handler stays registered, so the action works again once the code is fixed.
            raise HomeAssistantError(
                f"{DOMAIN} is unloaded: the new code did not load ({err}). "
                f"Fix it and call {DOMAIN}.reload_code again"
            ) from err
        failed = [
            e.title
            for e in entries
            if not await hass.config_entries.async_setup(e.entry_id)
        ]
        if failed:
            raise HomeAssistantError(
                f"{DOMAIN} did not set up again for {failed}; see the log"
            )

    async_register_admin_service(hass, DOMAIN, "reload_code", _reload_code)


_CODE_VERSION = json.loads((Path(__file__).parent / "manifest.json").read_text())["version"]


def _clear_marketplace_restart(hass: HomeAssistant) -> None:
    """Drop Marketplace's "restart to finish the update" repairs for NUT.

    Marketplace cannot see reload_code, so they would stay until a restart. Called from
    entry setup, so it uses the new code's version even when the old handler did the reload;
    a repair for any other version still waits.
    """
    for (domain, issue_id), issue in list(ir.async_get(hass).issues.items()):
        if (domain == "marketplace" and issue_id.startswith("restart_required_")
                and issue.issue_domain == DOMAIN
                and issue_id.rsplit("/", 1)[-1].removeprefix("v") == _CODE_VERSION):
            ir.async_delete_issue(hass, domain, issue_id)
