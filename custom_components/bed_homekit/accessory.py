"""One HomeKit accessory with two independent covers and three action switches."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from copy import deepcopy
from functools import partial
from typing import Any, cast

from homeassistant.components.cover import CoverEntityFeature
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers.event import async_track_state_change_event
from pyhap.accessory import Accessory
from pyhap.const import CATEGORY_WINDOW_COVERING
from pyhap.util import callback as hap_callback

_LOGGER = logging.getLogger(__name__)
AXES = ("head", "legs")
ACTIONS = ("flat", "zero_gravity", "toggle_light")
INVALID_STATES = {"unknown", "unavailable"}


class BedAccessory(Accessory):
    """Use HA services only; all BLE serialization and safety remain in Adjustable Bed."""

    category = CATEGORY_WINDOW_COVERING

    def __init__(
        self,
        driver: Any,
        hass: HomeAssistant,
        config: dict[str, Any],
        saved_names: dict[str, str] | None = None,
        save_names: Callable[[dict[str, str]], None] | None = None,
    ) -> None:
        super().__init__(driver, config["name"], aid=1)
        self.hass = hass
        self.config = config
        self._unsub: Callable[[], None] | None = None
        self._closed = False
        self._tasks: set[asyncio.Task] = set()
        self._epochs: dict[str, int] = dict.fromkeys(AXES, 0)
        self.positions: dict[str, dict[str, Any]] = {}
        self.actions: dict[str, Any] = {}
        self._reset_handles: dict[str, asyncio.TimerHandle] = {}
        self._pending_targets: dict[str, float] = {}
        self._last_measured: dict[str, int] = {}
        self._position_faults: dict[str, str | None] = {}
        self._last_confirmed_requests: dict[str, str] = {}
        self.set_info_service(
            manufacturer="VladLikov",
            model="HA Adjustable Bed composite",
            serial_number="bed-homekit-1",
            firmware_revision="0.2.4",
        )
        names = {
            "head": "Спинка",
            "legs": "Ноги",
            "flat": "Горизонтально",
            "zero_gravity": "Невесомость",
            "toggle_light": "Переключить подсветку",
        }
        names.update(
            {
                key: value
                for key, value in (saved_names or {}).items()
                if key in names and isinstance(value, str) and value.strip()
            }
        )
        self.service_names = names
        self._save_names = save_names
        for axis in AXES:
            service = cast(Any, self.add_preload_service)(
                "WindowCovering",
                chars=["Name", "ConfiguredName", "HoldPosition", "StatusFault"],
                unique_id=f"bed_{axis}",
            )
            service.configure_char("Name", value=names[axis])
            service.configure_char(
                "ConfiguredName",
                value=names[axis],
                setter_callback=partial(self._rename_service, axis),
            )
            self.positions[axis] = {
                "current": service.configure_char(
                    "CurrentPosition", getter_callback=partial(self._read_position, axis)
                ),
                "target": service.configure_char(
                    "TargetPosition",
                    getter_callback=partial(self._target, axis),
                    setter_callback=partial(self._set_target, axis),
                ),
                "motion": service.configure_char("PositionState", value=2),
                "fault": service.configure_char("StatusFault", value=1),
                "hold": service.configure_char(
                    "HoldPosition", setter_callback=partial(self._hold, axis)
                ),
            }
            # HAP-python's helper matches by service type, marking BOTH covers primary.
            # Exactly one primary service is intended, so mark this instance directly.
            service.is_primary_service = axis == "head"
        for action in ACTIONS:
            service = cast(Any, self.add_preload_service)(
                "Switch", chars=["Name", "ConfiguredName"], unique_id=f"bed_{action}"
            )
            service.configure_char("Name", value=names[action])
            service.configure_char(
                "ConfiguredName",
                value=names[action],
                setter_callback=partial(self._rename_service, action),
            )
            self.actions[action] = service.configure_char(
                "On",
                value=False,
                getter_callback=lambda: False,
                setter_callback=partial(self._press, action),
            )

    @hap_callback
    def _rename_service(self, key: str, value: str) -> None:
        """Persist controller-written names independently of HAP pairing state."""
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Service name must not be empty")
        self.service_names[key] = value
        if self._save_names is not None:
            self.hass.loop.call_soon_threadsafe(self._save_names, dict(self.service_names))

    def setup_message(self) -> None:
        """Pairing credentials are shown only in HA's local notification, never stdout."""

    def to_HAP(self, include_value: bool = True) -> dict[str, Any]:
        """Serialize discovery values; read errors belong to /characteristics only."""
        result = deepcopy(super().to_HAP(include_value=False))
        if include_value:
            for service, serialized in zip(self.services, result["services"], strict=True):
                for char, data in zip(
                    service.characteristics, serialized["characteristics"], strict=True
                ):
                    if "pr" in data["perms"]:
                        try:
                            data["value"] = char.get_value()
                        except ValueError, RuntimeError:
                            # Match Homebridge discovery: a readable characteristic must
                            # retain its typed value, without a per-read status field.
                            # This is cached/default metadata, not a fresh measurement.
                            # The getter still raises on normal /characteristics reads.
                            if char.display_name == "TargetPosition":
                                data["value"] = service.get_characteristic("CurrentPosition").value
                            else:
                                data["value"] = char.value
        return result

    @staticmethod
    def _percentage(value: Any) -> int | None:
        if (
            isinstance(value, bool)
            or not isinstance(value, (float, int))
            or not math.isfinite(value)
            or not 0 <= value <= 100
        ):
            return None
        return round(value)

    def _source(self, entity_id: str, *, require_position: bool = False) -> State:
        state = self.hass.states.get(entity_id)
        if state is None or state.state == "unavailable":
            raise ValueError(f"Source entity {entity_id} is unavailable")
        if require_position and not (
            int(state.attributes.get("supported_features", 0)) & CoverEntityFeature.SET_POSITION
        ):
            raise ValueError(f"Source cover {entity_id} does not support SET_POSITION")
        return state

    def _live_position(self, state: State | None) -> int | None:
        if state is None or state.state in INVALID_STATES:
            return None
        return self._percentage(state.attributes.get("current_position"))

    def _read_position(self, axis: str) -> int:
        current = self._live_position(self._source(self.config[f"{axis}_entity_id"]))
        if current is not None:
            return current
        if axis in self._last_measured:
            return self._last_measured[axis]
        raise ValueError("No measured position is available yet")

    def _requested_position(self, axis: str, state: State | None) -> float | None:
        if axis in self._pending_targets:
            return self._pending_targets[axis]
        if state is not None and state.attributes.get("position_command_status") == "pending":
            return self._percentage(state.attributes.get("position_command_target"))
        return None

    def _target(self, axis: str) -> float:
        requested = self._requested_position(axis, self._source(self.config[f"{axis}_entity_id"]))
        return self._read_position(axis) if requested is None else requested

    @hap_callback
    def _set_target(self, axis: str, value: Any) -> None:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not 0 <= value <= 100
        ):
            raise ValueError("Target must be between 0 and 100")
        # A known offline source cannot accept a target. Unknown position alone
        # is fine: the HA service can connect and acquire fresh feedback.
        self._source(self.config[f"{axis}_entity_id"], require_position=True)
        self.hass.loop.call_soon_threadsafe(self._queue_target, axis, value)

    @callback
    def _queue_target(self, axis: str, value: float) -> None:
        if self._closed:
            return
        # HA owns physical serialization. Only a newer target for this axis supersedes it.
        self._epochs[axis] += 1
        self._pending_targets[axis] = value
        epoch = self._epochs[axis]
        self._spawn(
            self._call(
                "cover",
                "set_cover_position",
                self.config[f"{axis}_entity_id"],
                {"position": value},
                axis=axis,
                epoch=epoch,
            )
        )

    def _invalidate_targets(self) -> None:
        for axis in AXES:
            self._epochs[axis] += 1
        self._pending_targets.clear()
        if not self._closed:
            self.sync_positions()

    def _start_bed_action(self, domain: str, service: str, entity_id: str) -> None:
        self._invalidate_targets()
        # A later position command may complete while this STOP or preset is waiting.
        # Keep each section's local generation and HA request identity at dispatch.
        affected: dict[str, tuple[int, str | None]] = {}
        for axis in AXES:
            state = self.hass.states.get(self.config[f"{axis}_entity_id"])
            requested_at = state.attributes.get("position_command_requested_at") if state else None
            affected[axis] = (
                self._epochs[axis],
                requested_at or self._last_confirmed_requests.get(axis),
            )
        self._spawn(self._call(domain, service, entity_id, {}, bed_action=affected))

    @hap_callback
    def _hold(self, axis: str, value: Any) -> None:
        if value:
            self.hass.loop.call_soon_threadsafe(self._queue_stop, axis)

    @callback
    def _queue_stop(self, axis: str) -> None:
        if self._closed:
            return
        self._start_bed_action("cover", "stop_cover", self.config[f"{axis}_entity_id"])

    @hap_callback
    def _press(self, action: str, value: Any) -> None:
        if value:
            self.hass.loop.call_soon_threadsafe(self._queue_action, action)

    @callback
    def _queue_action(self, action: str) -> None:
        if self._closed:
            return
        entity_id = self.config[f"{action}_entity_id"]
        if action in ("flat", "zero_gravity"):
            self._start_bed_action("button", "press", entity_id)
        else:
            self._spawn(self._call("button", "press", entity_id, {}))
        old = self._reset_handles.pop(action, None)
        if old is not None:
            old.cancel()
        self._reset_handles[action] = self.hass.loop.call_later(0.3, self._reset_action, action)

    @callback
    def _reset_action(self, action: str) -> None:
        handle = self._reset_handles.pop(action, None)
        if handle is not None:
            handle.cancel()
        self.actions[action].set_value(False)

    def _record_fault(self, axis: str, requested_at: str | None) -> None:
        # HA reports all request timestamps in UTC ISO format. A delayed failure
        # cannot lower the timestamp a later success has to surpass.
        if requested_at and requested_at < self._last_confirmed_requests.get(axis, ""):
            return
        previous = self._position_faults.get(axis)
        if previous is None or (requested_at is not None and requested_at > previous):
            self._position_faults[axis] = requested_at

    def _spawn(self, coro: Any) -> None:
        task = self.hass.async_create_task(coro, "bed_homekit command", eager_start=False)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _call(
        self,
        domain: str,
        service: str,
        entity_id: str,
        data: dict[str, Any],
        *,
        axis: str | None = None,
        epoch: int | None = None,
        bed_action: dict[str, tuple[int, str | None]] | None = None,
    ) -> None:
        if self._closed or (axis is not None and epoch != self._epochs[axis]):
            return
        try:
            self._source(entity_id, require_position=(axis is not None))
            await self.hass.services.async_call(
                domain, service, {"entity_id": entity_id, **data}, blocking=True
            )
            if axis is not None and epoch == self._epochs[axis]:
                state = self.hass.states.get(entity_id)
                # Older drivers have no command result. A normal service return alone
                # cannot clear a fault when feedback still shows the previous position.
                if (
                    state is not None
                    and "position_command_status" not in state.attributes
                    and self._live_position(state) == data["position"]
                ):
                    self._position_faults.pop(axis, None)
        except Exception:
            if bed_action is not None:
                for section, (generation, request_id) in bed_action.items():
                    if generation == self._epochs[section] and self._last_confirmed_requests.get(
                        section, ""
                    ) <= (request_id or ""):
                        self._record_fault(section, request_id)
            if axis is not None and epoch == self._epochs[axis]:
                state = self.hass.states.get(entity_id)
                self._record_fault(
                    axis, state.attributes.get("position_command_requested_at") if state else None
                )
            _LOGGER.exception(
                "Bed HomeKit command failed: %s.%s for %s", domain, service, entity_id
            )
        finally:
            if axis is not None and epoch == self._epochs[axis]:
                self._pending_targets.pop(axis, None)
            if not self._closed:
                self.sync_positions()

    @callback
    def sync_positions(self, event: Any = None) -> None:
        for axis, chars in self.positions.items():
            state = self.hass.states.get(self.config[f"{axis}_entity_id"])
            attrs = state.attributes if state is not None else {}
            current = self._live_position(state)
            measured = current
            if measured is None and attrs.get("last_measured_at"):
                measured = self._percentage(attrs.get("last_measured_position"))
            if measured is not None:
                self._last_measured[axis] = measured
                chars["current"].set_value(measured)
            status = attrs.get("position_command_status")
            requested_at = attrs.get("position_command_requested_at")
            action_at = attrs.get("bed_action_requested_at")
            if status == "reached" and requested_at:
                self._last_confirmed_requests[axis] = max(
                    self._last_confirmed_requests.get(axis, ""), requested_at
                )
                if requested_at > (self._position_faults.get(axis) or ""):
                    self._position_faults.pop(axis, None)
            if attrs.get("bed_action_status") == "failed" and action_at:
                self._record_fault(axis, action_at)
            if status == "failed":
                self._record_fault(axis, requested_at)
            chars["fault"].set_value(int(current is None or axis in self._position_faults))
            target = self._requested_position(axis, state)
            if target is None:
                target = self._last_measured.get(axis)
            if target is not None:
                chars["target"].set_value(target)
            motion = {"opening": 1, "closing": 0}.get(state.state if state else "unknown", 2)
            chars["motion"].set_value(motion)

    @callback
    def attach(self) -> None:
        self._unsub = async_track_state_change_event(
            self.hass,
            [self.config[f"{axis}_entity_id"] for axis in AXES],
            self.sync_positions,
        )
        self.sync_positions()

    async def stop(self) -> None:
        """Remove this export's listeners and tasks; never alter HA's shared drivers."""
        self._closed = True
        self._invalidate_targets()
        if self._unsub:
            self._unsub()
            self._unsub = None
        for handle in self._reset_handles.values():
            handle.cancel()
        self._reset_handles.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
