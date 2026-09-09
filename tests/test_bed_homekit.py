"""Compound HAP shape, real HA service dispatch, state and lifecycle checks."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from pyhap.accessory_driver import AccessoryDriver
from pyhap.const import HAP_SERVER_STATUS

from custom_components.bed_homekit import BED_SCHEMA, Runtime, build_driver
from custom_components.bed_homekit.accessory import BedAccessory


@pytest.fixture
def config():
    return BED_SCHEMA(
        {
            "address": "192.0.2.10",
            "head_entity_id": "cover.test_head",
            "legs_entity_id": "cover.test_legs",
            "flat_entity_id": "button.test_flat",
            "zero_gravity_entity_id": "button.test_zero",
            "toggle_light_entity_id": "button.test_light",
        }
    )


@pytest.fixture
async def bed(hass, config, tmp_path):
    driver = await hass.async_add_executor_job(
        lambda: AccessoryDriver(
            address="127.0.0.1",
            loop=hass.loop,
            persist_file=str(tmp_path / "state"),
        )
    )
    accessory = BedAccessory(driver, hass, config)
    driver.accessory = accessory
    for axis in ("head", "legs"):
        hass.states.async_set(
            config[f"{axis}_entity_id"], "open", {"current_position": 25, "supported_features": 15}
        )
    for action in ("flat", "zero_gravity", "toggle_light"):
        hass.states.async_set(config[f"{action}_entity_id"], "unknown")
    accessory.attach()
    yield accessory
    await accessory.stop()


async def test_single_accessory_two_distinct_covers_three_switches(bed):
    data = bed.driver.get_accessories()
    assert len(data["accessories"]) == 1
    assert data["accessories"][0]["aid"] == 1
    covers = [
        s
        for s in bed.services
        if s.unique_id
        and s.unique_id.startswith("bed_")
        and "CurrentPosition" in [c.display_name for c in s.characteristics]
    ]
    switches = [s for s in bed.services if "On" in [c.display_name for c in s.characteristics]]
    assert len(covers) == 2
    assert len(switches) == 3
    assert len({s.unique_id for s in covers + switches}) == 5
    assert sum(bool(s.is_primary_service) for s in bed.services) == 1
    ids = [c["iid"] for s in data["accessories"][0]["services"] for c in s["characteristics"]]
    assert len(ids) == len(set(ids))


async def test_pairing_state_survives_recreation_and_services_stable(hass, config, tmp_path):
    hass.config.config_dir = str(tmp_path)
    one = await hass.async_add_executor_job(build_driver, hass, config)
    mac = one.state.mac
    public_key = one.state.public_key.public_bytes_raw()
    before = one.accessory.to_HAP(include_value=False)
    two = await hass.async_add_executor_job(build_driver, hass, config)
    assert two.state.mac == mac and two.state.public_key.public_bytes_raw() == public_key
    assert two.accessory.to_HAP(include_value=False) == before
    assert (tmp_path / ".storage/bed_homekit/accessory.state").exists()
    assert not (tmp_path / ".storage/homekit.state").exists()
    await one.accessory.stop()
    await two.accessory.stop()


@pytest.mark.parametrize("axis", ["head", "legs"])
async def test_independent_absolute_targets(hass, bed, axis):
    calls = []

    async def handler(call):
        calls.append(call.data)

    hass.services.async_register("cover", "set_cover_position", handler)
    bed._set_target(axis, 50)
    await hass.async_block_till_done()
    assert calls == [{"entity_id": f"cover.test_{axis}", "position": 50}]


async def test_stop_invalidates_target_queued_before_dispatch(hass, bed):
    calls = []

    async def handler(call):
        calls.append(call.service)

    hass.services.async_register("cover", "set_cover_position", handler)
    hass.services.async_register("cover", "stop_cover", handler)
    bed._queue_target("head", 50)
    bed._queue_stop("head")
    await hass.async_block_till_done()
    assert calls == ["stop_cover"]


async def test_stop_dispatches_while_position_service_is_busy(hass, bed):
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def target(call):
        started.set()
        await stopped.wait()

    async def stop(call):
        stopped.set()

    hass.services.async_register("cover", "set_cover_position", target)
    hass.services.async_register("cover", "stop_cover", stop)
    bed._queue_target("legs", 70)
    await started.wait()
    bed._hold("legs", True)
    await asyncio.wait_for(stopped.wait(), 1)
    await hass.async_block_till_done()
    assert not bed._pending_targets


async def test_new_axis_target_supersedes_queued_old_target(hass, bed):
    calls = []

    async def handler(call):
        calls.append(call.data)

    hass.services.async_register("cover", "set_cover_position", handler)
    bed._queue_target("head", 50)
    bed._queue_target("legs", 30)
    await hass.async_block_till_done()
    assert calls == [{"entity_id": "cover.test_legs", "position": 30}]


@pytest.mark.parametrize("action", ["flat", "zero_gravity", "toggle_light"])
async def test_action_is_press_only_and_self_resets(hass, bed, action):
    calls = []

    async def handler(call):
        calls.append(call.data)

    hass.services.async_register("button", "press", handler)
    bed._press(action, False)
    await hass.async_block_till_done()
    assert not calls
    bed._press(action, True)
    await hass.async_block_till_done()
    assert calls == [{"entity_id": bed.config[f"{action}_entity_id"]}]
    assert bed.actions[action].get_value() == 0
    bed._reset_action(action)
    assert bed.actions[action].value == 0


async def test_remote_state_and_no_position_read_side_effects(hass, bed):
    hass.states.async_set(
        "cover.test_legs", "opening", {"current_position": 63, "supported_features": 15}
    )
    await hass.async_block_till_done()
    assert bed.positions["legs"]["current"].get_value() == 63
    assert bed.positions["head"]["current"].get_value() == 25
    assert bed.positions["legs"]["motion"].get_value() == 1
    with patch.object(type(hass.services), "async_call", new_callable=AsyncMock) as call:
        bed.driver.get_accessories()
        await hass.async_block_till_done()
        call.assert_not_awaited()


async def test_unknown_feedback_uses_cache_without_read_error(hass, bed):
    hass.states.async_set("cover.test_head", "unknown", {"supported_features": 15})
    await hass.async_block_till_done()
    assert bed.positions["head"]["current"].get_value() == 25
    assert bed.positions["head"]["fault"].value == 0
    iid = bed.iid_manager.get_iid(bed.positions["head"]["current"])
    data = bed.driver.get_accessories()["accessories"][0]
    char = next(c for s in data["services"] for c in s["characteristics"] if c["iid"] == iid)
    assert char["value"] == 25 and "status" not in char
    read = bed.driver.get_characteristics([f"1.{iid}"])["characteristics"][0]
    assert read["status"] == HAP_SERVER_STATUS.SUCCESS
    assert read["value"] == 25
    # Restored feedback must replace the error, without polluting metadata cache.
    hass.states.async_set(
        "cover.test_head", "open", {"current_position": 41, "supported_features": 15}
    )
    await hass.async_block_till_done()
    data = bed.driver.get_accessories()["accessories"][0]
    char = next(c for s in data["services"] for c in s["characteristics"] if c["iid"] == iid)
    assert char["value"] == 41 and "status" not in char


async def test_unknown_cover_can_receive_explicit_target(hass, bed):
    hass.states.async_set("cover.test_head", "unknown", {"supported_features": 15})
    calls = []

    async def handler(call):
        calls.append(call.data)

    hass.services.async_register("cover", "set_cover_position", handler)
    bed._set_target("head", 10)
    await hass.async_block_till_done()
    assert len(calls) == 1


async def test_missing_cover_feature_never_moves(hass, bed):
    hass.states.async_set(
        "cover.test_head", "open", {"current_position": 20, "supported_features": 11}
    )
    with patch.object(type(hass.services), "async_call", new_callable=AsyncMock) as call:
        bed._set_target("head", 10)
        await hass.async_block_till_done()
        call.assert_not_awaited()


async def test_stop_detaches_and_prevents_delayed_commands(hass, bed):
    bed._queue_target("head", 50)
    await bed.stop()
    with patch.object(type(hass.services), "async_call", new_callable=AsyncMock) as call:
        bed._set_target("legs", 10)
        bed._press("toggle_light", True)
        await hass.async_block_till_done()
        call.assert_not_awaited()
    assert bed._unsub is None and not bed._reset_handles


async def test_partial_driver_start_cleanup_is_isolated(hass, config, tmp_path):
    hass.config.config_dir = str(tmp_path)
    driver = await hass.async_add_executor_job(build_driver, hass, config)
    driver.advertiser = MagicMock()
    driver.advertiser.async_close = AsyncMock()
    driver.advertiser.async_unregister_service = AsyncMock()
    driver.mdns_service_info = None
    advertiser = driver.advertiser
    await driver.async_stop()
    advertiser.async_close.assert_awaited_once()
    advertiser.async_unregister_service.assert_not_awaited()


async def test_runtime_failed_start_cleans_up_and_reports(hass, config):
    runtime = Runtime(hass, config)
    driver = MagicMock()
    driver.async_start = AsyncMock(side_effect=OSError("port in use"))
    driver.async_stop = AsyncMock()
    with (
        patch("custom_components.bed_homekit.build_driver", return_value=driver),
        patch("custom_components.bed_homekit.persistent_notification.async_create") as notice,
    ):
        await runtime.start(hass)
        driver.async_stop.assert_awaited_once()
        assert notice.called
        assert runtime.driver is None


@pytest.mark.parametrize(
    "change",
    [
        {"address": "127.0.0.1"},
        {"port": 80},
        {"head_entity_id": "number.foo"},
        {"flat_entity_id": "light.foo"},
    ],
)
def test_invalid_config(config, change):
    with pytest.raises(vol.Invalid):
        BED_SCHEMA({**config, **change})


async def test_paired_client_survives_restart(hass, config, tmp_path):
    hass.config.config_dir = str(tmp_path)
    one = await hass.async_add_executor_job(build_driver, hass, config)
    one.state.add_paired_client(b"11111111-2222-3333-4444-555555555555", bytes(range(32)), b"\x01")
    await hass.async_add_executor_job(one.persist)
    two = await hass.async_add_executor_job(build_driver, hass, config)
    assert two.state.paired
    assert two.state.paired_clients == one.state.paired_clients
    assert two.state.client_properties == one.state.client_properties
    await one.accessory.stop()
    await two.accessory.stop()


@pytest.mark.enable_socket
@pytest.mark.allow_hosts(["127.0.0.1"])
async def test_real_hap_listener_start_and_stop(hass, config, tmp_path):
    """Local transport only: no mDNS broadcast and no physical HA or bed access."""
    from custom_components.bed_homekit import BedDriver

    advertiser = MagicMock()
    advertiser.async_register_service = AsyncMock()
    advertiser.async_unregister_service = AsyncMock()
    advertiser.async_close = AsyncMock()
    driver = await hass.async_add_executor_job(
        lambda: BedDriver(
            hass,
            address="127.0.0.1",
            listen_address="127.0.0.1",
            port=0,
            persist_file=str(tmp_path / "listener.state"),
            async_zeroconf_instance=advertiser,
        )
    )
    bed = BedAccessory(driver, hass, config)
    await hass.async_add_executor_job(driver.add_accessory, bed)
    with patch.object(bed, "setup_message") as setup_message:
        await driver.async_start()
        port = driver.http_server.server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /accessories HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        await writer.drain()
        response = await asyncio.wait_for(reader.read(4096), 2)
        # HAP must require an authenticated paired session for accessory access.
        assert b"401 Unauthorized" in response.split(b"\r\n", 1)[0]
        writer.close()
        await writer.wait_closed()
        setup_message.assert_called_once()
    await driver.async_stop()
    advertiser.async_unregister_service.assert_awaited_once()
    advertiser.async_close.assert_awaited_once()
    assert not driver.http_server.server.is_serving()


@pytest.mark.parametrize("unknown", [False, True])
async def test_discovery_readable_values_and_unique_ids(hass, bed, unknown):
    if unknown:
        for axis in ("head", "legs"):
            hass.states.async_set(bed.config[f"{axis}_entity_id"], "unknown")
        await hass.async_block_till_done()
    data = bed.driver.get_accessories()["accessories"][0]
    ids = []
    for service in data["services"]:
        ids.append(service["iid"])
        for char in service["characteristics"]:
            ids.append(char["iid"])
            assert "status" not in char
            if "pr" in char["perms"]:
                assert "value" in char
                if char["format"] in ("uint8", "uint16", "uint32", "int", "float"):
                    assert isinstance(char["value"], (int, float))
                    assert char.get("minValue", float("-inf")) <= char["value"]
                    assert char["value"] <= char.get("maxValue", float("inf"))
            else:
                assert "value" not in char
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("action", ["flat", "zero_gravity", "toggle_light"])
async def test_switch_writes_repeat_once_and_off_is_inert(hass, bed, action):
    calls = []

    async def handler(call):
        calls.append(call.data)

    hass.services.async_register("button", "press", handler)
    char = bed.actions[action]
    for _ in range(2):
        char.client_update_value(1)
        await hass.async_block_till_done()
        await asyncio.sleep(0.35)
        assert char.value == 0
        char.client_update_value(0)
        await hass.async_block_till_done()
    assert calls == [{"entity_id": bed.config[f"{action}_entity_id"]}] * 2


async def test_switch_fields_and_discovery_do_not_press(hass, bed):
    calls = []

    async def handler(call):
        calls.append(call.data)

    hass.services.async_register("button", "press", handler)
    tvs = [s for s in bed.services if str(s.type_id).startswith("00000049-")]
    assert len(tvs) == 3
    for service in tvs:
        names = {c.display_name for c in service.characteristics}
        assert {"On", "Name", "ConfiguredName"} <= names
        assert not {"Active", "RemoteKey", "PowerModeSelection"} & names
    bed.driver.get_accessories()
    await hass.async_block_till_done()
    assert not calls


@pytest.mark.parametrize("axis", ["head", "legs"])
@pytest.mark.parametrize("raised", [0, 20, 50, 80, 100])
async def test_native_homekit_read_and_write_roundtrip(hass, bed, axis, raised):
    calls = []

    async def handler(call):
        calls.append(call.data)

    hass.services.async_register("cover", "set_cover_position", handler)
    entity = bed.config[f"{axis}_entity_id"]
    hass.states.async_set(entity, "open", {"current_position": raised, "supported_features": 15})
    await hass.async_block_till_done()
    assert bed.positions[axis]["current"].get_value() == raised
    assert bed.positions[axis]["target"].get_value() == raised
    bed.positions[axis]["target"].client_update_value(raised)
    await hass.async_block_till_done()
    assert calls == [{"entity_id": entity, "position": raised}]


@pytest.mark.parametrize("source", ["missing", "unavailable"])
async def test_real_unavailability_and_recovery(hass, bed, source):
    if source == "missing":
        hass.states.async_remove("cover.test_head")
    else:
        hass.states.async_set("cover.test_head", "unavailable")
    await hass.async_block_till_done()
    for key in ("current", "target"):
        iid = bed.iid_manager.get_iid(bed.positions["head"][key])
        result = bed.driver.get_characteristics([f"1.{iid}"])["characteristics"][0]
        assert result["status"] == HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
        assert "value" not in result
    assert bed.positions["head"]["fault"].value == 1
    hass.states.async_set(
        "cover.test_head", "open", {"current_position": 80, "supported_features": 15}
    )
    await hass.async_block_till_done()
    assert bed.positions["head"]["fault"].value == 0
    for key in ("current", "target"):
        iid = bed.iid_manager.get_iid(bed.positions["head"][key])
        result = bed.driver.get_characteristics([f"1.{iid}"])["characteristics"][0]
        assert result["status"] == HAP_SERVER_STATUS.SUCCESS
        assert result["value"] == 80


@pytest.mark.parametrize("feedback", [None, float("nan"), 101])
async def test_bad_feedback_does_not_make_online_cover_unavailable(hass, bed, feedback):
    hass.states.async_set(
        "cover.test_head", "open", {"current_position": feedback, "supported_features": 15}
    )
    await hass.async_block_till_done()
    assert bed.positions["head"]["current"].get_value() == 25
    assert bed.positions["head"]["target"].get_value() == 25
    assert bed.positions["head"]["fault"].value == 0


@pytest.mark.parametrize("motion,expected", [("opening", 1), ("closing", 0), ("open", 2)])
async def test_feedback_updates_current_immediately_preserves_moving_target(
    hass, bed, motion, expected
):
    bed.positions["head"]["target"].set_value(90)
    hass.states.async_set(
        "cover.test_head", motion, {"current_position": 45, "supported_features": 15}
    )
    await hass.async_block_till_done()
    assert bed.positions["head"]["current"].value == 45
    assert bed.positions["head"]["motion"].value == expected
    assert bed.positions["head"]["target"].value == (45 if motion == "open" else 90)


async def test_homekit_names_survive_runtime_restart(hass, config):
    from pathlib import Path

    from custom_components.bed_homekit import BedDriver

    expected = {
        "head": "Голова",
        "legs": "Ноги",
        "flat": "Опустить всё",
        "zero_gravity": "Отдых в невесомости",
        "toggle_light": "Подсветка",
    }
    first = Runtime(hass, config)
    with patch.object(BedDriver, "async_start", new_callable=AsyncMock):
        await first.start(hass)
        accessory = first.driver.accessory
        original_ids = [(s.unique_id, accessory.iid_manager.get_iid(s)) for s in accessory.services]
        for key, value in expected.items():
            service = next(s for s in accessory.services if s.unique_id == f"bed_{key}")
            service.get_characteristic("ConfiguredName").client_update_value(value)
        await hass.async_block_till_done()
        pairing_path = Path(hass.config.path(".storage", "bed_homekit", "accessory.state"))
        pairing_before = pairing_path.read_bytes()
        await first.stop()
        second = Runtime(hass, config)
        await second.start(hass)
        restored = second.driver.accessory
        assert restored.service_names == expected
        assert [
            (s.unique_id, restored.iid_manager.get_iid(s)) for s in restored.services
        ] == original_ids
        for key, value in expected.items():
            service = next(s for s in restored.services if s.unique_id == f"bed_{key}")
            assert service.get_characteristic("ConfiguredName").get_value() == value
            assert service.get_characteristic("Name").get_value() == value
        assert pairing_path.read_bytes() == pairing_before
        await second.stop()


async def test_repeated_name_changes_save_latest_without_losing_other_names(hass, config):
    runtime = Runtime(hass, config)
    runtime.save_names({"head": "Голова", "legs": "Ноги"})
    runtime.save_names({"head": "Изголовье", "legs": "Ноги"})
    await runtime.stop()
    assert await Runtime(hass, config)._name_store.async_load() == {
        "head": "Изголовье",
        "legs": "Ноги",
    }


async def test_old_pairing_without_names_keeps_defaults(bed):
    assert bed.service_names["head"] == "Спинка"
    assert bed.service_names["legs"] == "Ноги"
