"""Standalone compound HomeKit accessory backed by existing HA bed entities."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from pyhap.accessory_driver import AccessoryDriver

from .accessory import ACTIONS, AXES, BedAccessory

DOMAIN = "bed_homekit"
_LOGGER = logging.getLogger(__name__)


def ipv4(value: Any) -> str:
    """Use an explicit reachable host address; never accidentally advertise loopback."""
    try:
        address = ipaddress.IPv4Address(value)
    except (ValueError, TypeError) as err:
        raise vol.Invalid("Use the Home Assistant host's IPv4 address") from err
    if address.is_unspecified or address.is_loopback or address.is_multicast:
        raise vol.Invalid("Use a reachable unicast IPv4 address")
    return str(address)


def source_entity(domain: str):
    def validate(value: Any) -> str:
        entity_id = cv.entity_id(value)
        if not entity_id.startswith(domain + "."):
            raise vol.Invalid(f"Expected a {domain} entity")
        return entity_id

    return validate


BED_SCHEMA = vol.Schema(
    {
        vol.Optional("name", default="Кровать"): cv.string,
        vol.Required("address"): ipv4,
        vol.Optional("port", default=21066): vol.All(
            vol.Coerce(int), vol.Range(min=1024, max=65535)
        ),
        **{vol.Required(f"{axis}_entity_id"): source_entity("cover") for axis in AXES},
        **{vol.Required(f"{action}_entity_id"): source_entity("button") for action in ACTIONS},
    }
)
CONFIG_SCHEMA = vol.Schema({DOMAIN: BED_SCHEMA}, extra=vol.ALLOW_EXTRA)


class BedDriver(AccessoryDriver):
    """Own transport/pairing storage; shutdown must not close shared HA resources."""

    def __init__(self, hass: HomeAssistant, **kwargs: Any) -> None:
        self.hass = hass
        self._persist_lock = threading.Lock()
        self._persist_tasks: set[asyncio.Task] = set()
        super().__init__(loop=hass.loop, **kwargs)

    def persist(self) -> None:
        with self._persist_lock:
            super().persist()

    @callback
    def async_persist(self) -> None:
        async def write_state() -> None:
            await self.hass.async_add_executor_job(self.persist)

        task = self.hass.async_create_task(write_state(), "bed_homekit pairing store")
        self._persist_tasks.add(task)
        task.add_done_callback(self._persist_tasks.discard)

    async def async_stop(self) -> None:
        """Handle even a partially failed start and close only our own advertiser."""
        self.stop_event.set()
        if self.aio_stop_event is not None:
            self.aio_stop_event.set()
        try:
            advertiser = cast(Any, self.advertiser)
            if advertiser is not None:
                try:
                    if self.mdns_service_info is not None:
                        await advertiser.async_unregister_service(self.mdns_service_info)
                finally:
                    await advertiser.async_close()
                    self.advertiser = None
        finally:
            if self.http_server.server is not None:
                self.http_server.async_stop()
                await self.http_server.server.wait_closed()
            if self.accessory is not None:
                await self.accessory.stop()
            if self._persist_tasks:
                await asyncio.gather(*list(self._persist_tasks), return_exceptions=True)


def build_driver(
    hass: HomeAssistant,
    config: dict[str, Any],
    saved_names: dict[str, str] | None = None,
    save_names: Callable[[dict[str, str]], None] | None = None,
) -> BedDriver:
    """File access and HAP loader work run in the HA executor."""
    storage = Path(hass.config.path(".storage", DOMAIN))
    storage.mkdir(mode=0o700, parents=True, exist_ok=True)
    driver = BedDriver(
        hass,
        address=config["address"],
        listen_address="0.0.0.0",
        port=config["port"],
        persist_file=str(storage / "accessory.state"),
    )
    accessory = BedAccessory(driver, hass, config, saved_names, save_names)
    driver.add_accessory(accessory)
    return driver


class Runtime:
    def __init__(self, hass: HomeAssistant, config: dict[str, Any]) -> None:
        self.hass = hass
        self.config = config
        self.driver: BedDriver | None = None
        self._stopped = False
        self._lock = asyncio.Lock()
        self._name_store: Store[dict[str, str]] = Store(hass, 1, "bed_homekit.service_names")
        self._names: dict[str, str] = {}
        self._names_dirty = False

    @callback
    def save_names(self, names: dict[str, str]) -> None:
        self._names = dict(names)
        self._names_dirty = True
        self._name_store.async_delay_save(lambda: dict(self._names), 0)

    async def start(self, hass: HomeAssistant) -> None:
        async with self._lock:
            if self._stopped:
                return
            try:
                saved = await self._name_store.async_load()
                self._names = saved if isinstance(saved, dict) else {}
                driver: BedDriver = await hass.async_add_executor_job(
                    build_driver, hass, self.config, self._names, self.save_names
                )
                self.driver = driver
                cast(BedAccessory, driver.accessory).attach()
                await driver.async_start()
            except Exception:
                _LOGGER.exception(
                    "Cannot start Bed HomeKit; verify the address and unused TCP port"
                )
                if self.driver is not None:
                    await self.driver.async_stop()
                    self.driver = None
                persistent_notification.async_create(
                    hass,
                    "Не удалось запустить аксессуар кровати. Проверьте адрес, свободный TCP-порт и журнал bed_homekit.",
                    title="Bed HomeKit",
                    notification_id=DOMAIN,
                )
                return
            if not driver.state.paired:
                pin = driver.state.pincode.decode("ascii")
                persistent_notification.async_create(
                    hass,
                    f"В приложении «Дом»: «Добавить аксессуар» → «Другие варианты» → «{self.config['name']}». "
                    f"Введите код **{pin}**. Это отдельный аксессуар кровати, существующие мосты сохраняются.",
                    title="Подключение кровати к HomeKit",
                    notification_id=DOMAIN,
                )
            else:
                persistent_notification.async_dismiss(hass, DOMAIN)

    async def stop(self, event: Any = None) -> None:
        async with self._lock:
            self._stopped = True
            if self._names_dirty:
                await self._name_store.async_save(dict(self._names))
            if self.driver is not None:
                await self.driver.async_stop()
                self.driver = None


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    if DOMAIN not in config:
        return True
    runtime = Runtime(hass, config[DOMAIN])
    hass.data[DOMAIN] = runtime
    async_at_started(hass, runtime.start)
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, runtime.stop)
    return True
