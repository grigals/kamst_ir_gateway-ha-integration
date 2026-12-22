"""Tests for zeros the gateway sends when it could not read the meter.

A meter register that has counted never goes back to 0. If a zero got through,
the statistics would take it for a new meter and count the whole register
again when the real value returns.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.const import STATE_ON, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    async_fire_mqtt_message,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)
from pytest_homeassistant_custom_component.typing import (
    RecorderInstanceContextManager,
)

from custom_components.kamstir.api import KamstirParser
from custom_components.kamstir.const import MODE_MQTT

from .conftest import PREFIX, load_payload, make_entry, setup_entry, url

HEAT = "sensor.kamstrup_k1_heat_energy"
VOLUME = "sensor.kamstrup_k1_volume"
POWER = "sensor.kamstrup_k1_power"
SUPPLY = "sensor.kamstrup_k1_supply_temperature"
COST = "sensor.kamstrup_k1_heat_cost"
PRICE = "number.kamstrup_k1_heat_price"

GATEWAY_FIELDS = {
    "mac_address",
    "gateway_model",
    "startup_time",
    "firmware_running",
    "firmware_available",
    "firmware_update_available",
    "wifi_rssi",
    "mqtt_configured",
    "mqtt_server",
}
TOTALS = ("heat_energy", "volume", "hourcounter", "temp1xm3", "temp2xm3")


@pytest.fixture
async def mock_recorder_before_hass(
    async_test_recorder: RecorderInstanceContextManager,
) -> None:
    """Prepare the recorder before hass, as its fixtures require."""


def zeroed(zero: str = "0.00") -> dict[str, Any]:
    """Return the heat payload with every meter field at zero."""
    return {
        key: value if key in GATEWAY_FIELDS else zero
        for key, value in load_payload("read_heat.json").items()
    }


async def poll(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    payload: dict[str, Any],
) -> None:
    """Serve a payload and let one poll happen."""
    aioclient_mock.clear_requests()
    aioclient_mock.get(url(), json=payload)
    freezer.tick(timedelta(seconds=61))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def heat(reading: str) -> dict[str, Any]:
    """Return the heat payload with this energy reading."""
    return {**load_payload("read_heat.json"), "heat_energy": reading}


async def set_price(hass: HomeAssistant, value: float) -> None:
    """Set the heat price."""
    await hass.services.async_call(
        "number", "set_value", {"entity_id": PRICE, "value": value}, blocking=True
    )


# --- Parser ----------------------------------------------------------------


@pytest.mark.parametrize("zero", ["0", "0.0", "0.000", "-0.0", 0])
def test_failed_read_has_no_meter_values(zero: Any) -> None:
    """With all registers at zero nothing from the meter is used."""
    parsed = KamstirParser().parse(zeroed(zero))
    values = {k: v for k, v in parsed.items() if k not in GATEWAY_FIELDS}
    assert set(values.values()) == {None}
    # The fields stay present, so their entities are still created.
    assert parsed.keys() == load_payload("read_heat.json").keys()
    assert parsed["wifi_rssi"] == -61


@pytest.mark.parametrize("field", TOTALS)
def test_single_zero_register_is_missing(field: str) -> None:
    """One register at zero is dropped, the rest of the reading is kept."""
    good = KamstirParser().parse(load_payload("read_heat.json"))
    parsed = KamstirParser().parse({**load_payload("read_heat.json"), field: "0"})
    assert parsed == {**good, field: None}


def test_real_zeros_are_kept() -> None:
    """No flow, no power and an unused cooling register are normal."""
    parsed = KamstirParser().parse(
        {
            **load_payload("read_heat.json"),
            "power": "0.0",
            "flow": "0",
            "tempdiff": "0.00",
            "cooling_energy": "0.000",
        }
    )
    for field in ("power", "flow", "tempdiff", "cooling_energy", "infoevent"):
        assert parsed[field] == 0


def test_water_meter_with_unused_registers_at_zero() -> None:
    """A water meter that reports 0 for heat registers still works."""
    parsed = KamstirParser().parse(
        {
            **load_payload("read_water.json"),
            "heat_energy": "0.00",
            "hourcounter": "0.00",
            "flow": "0",
        }
    )
    assert parsed["volume"] == 312.456
    assert parsed["flow"] == 0
    assert parsed["water_temp"] == 9.8


# --- Entities and statistics -----------------------------------------------


async def test_rest_zero_read_is_unknown(
    hass: HomeAssistant,
    mock_gateway: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A failed meter read shows unknown and the next good one recovers."""
    await setup_entry(hass, make_entry())
    await poll(hass, mock_gateway, freezer, zeroed())
    for entity_id in (HEAT, VOLUME, POWER, SUPPLY):
        assert hass.states.get(entity_id).state == STATE_UNKNOWN
    # The gateway itself did answer.
    assert hass.states.get("binary_sensor.kamstrup_k1_connected").state == STATE_ON

    await poll(hass, mock_gateway, freezer, heat("1234.600"))
    assert float(hass.states.get(HEAT).state) == 1234.6
    assert hass.states.get(POWER).state == "12.3"


@pytest.mark.parametrize("one_by_one", [False, True])
async def test_mqtt_zero_read_is_unknown(
    hass: HomeAssistant,
    mock_gateway: AiohttpClientMocker,
    mqtt_mock: MagicMock,
    freezer: FrozenDateTimeFactory,
    one_by_one: bool,
) -> None:
    """The same over MQTT, also when the fields arrive in separate updates."""
    await setup_entry(hass, make_entry(mode=MODE_MQTT))

    async def flush() -> None:
        freezer.tick(timedelta(seconds=2))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

    async def publish(payload: dict[str, Any]) -> None:
        for field, value in payload.items():
            if field in GATEWAY_FIELDS:
                continue
            async_fire_mqtt_message(hass, f"{PREFIX}/reading/{field}", value)
            if one_by_one:
                await flush()
                assert hass.states.get(HEAT).state != "0.0"
                assert hass.states.get(VOLUME).state != "0.0"
        await flush()

    await publish(zeroed())
    for entity_id in (HEAT, VOLUME, POWER, SUPPLY):
        assert hass.states.get(entity_id).state == STATE_UNKNOWN

    await publish(heat("1234.600"))
    assert float(hass.states.get(HEAT).state) == 1234.6
    assert hass.states.get(POWER).state == "12.3"


@pytest.mark.parametrize("bad", [zeroed(), heat("0")], ids=["all", "energy_only"])
async def test_zero_read_does_not_spike_statistics(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_gateway: AiohttpClientMocker,
    bad: dict[str, Any],
) -> None:
    """The recorder books only what was used, not the whole register."""
    entry = await setup_entry(hass, make_entry())
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) + timedelta(
        hours=1
    )

    async def read(payload: dict[str, Any]) -> None:
        mock_gateway.clear_requests()
        mock_gateway.get(url(), json=payload)
        await entry.runtime_data.async_refresh()
        await async_wait_recording_done(hass)

    async def compile_period(period: datetime) -> None:
        do_adhoc_statistics(hass, start=period)
        await async_wait_recording_done(hass)

    await compile_period(start)
    await read(bad)
    await compile_period(start + timedelta(minutes=5))
    await read(heat("1234.667"))
    await compile_period(start + timedelta(minutes=10))

    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {HEAT},
        "5minute",
        None,
        {"sum"},
    )
    totals = [row["sum"] for row in stats[HEAT]]
    assert totals[-1] - totals[0] == pytest.approx(0.1)


# --- Cost ------------------------------------------------------------------


async def test_cost_survives_repeated_zero_reads(
    hass: HomeAssistant,
    mock_gateway: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Zeros for longer than the new-meter check do not reprice the register."""
    await setup_entry(hass, make_entry(cost_tracking=True))
    await set_price(hass, 100)
    for _ in range(5):
        await poll(hass, mock_gateway, freezer, zeroed())
    await poll(hass, mock_gateway, freezer, heat("1234.667"))
    assert float(hass.states.get(COST).state) == pytest.approx(10.0)


async def test_cost_with_zero_as_first_reading(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Counting starts at the first real reading."""
    aioclient_mock.get(url(), json=zeroed())
    await setup_entry(hass, make_entry(cost_tracking=True))
    await set_price(hass, 100)
    await poll(hass, aioclient_mock, freezer, heat("1234.567"))
    assert float(hass.states.get(COST).state) == 0
    await poll(hass, aioclient_mock, freezer, heat("1234.667"))
    assert float(hass.states.get(COST).state) == pytest.approx(10.0)


async def test_cost_ignores_zero_stored_by_older_version(
    hass: HomeAssistant,
    mock_gateway: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A zero saved as last reading must not price the whole register."""
    now = dt_util.utcnow().isoformat()
    hass.states.async_set("input_number.heat_price", "100")
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(COST, "5"),
                {"total": 5.0, "since": now, "last_reading": 0.0, "last_time": now},
            )
        ],
    )
    await setup_entry(
        hass, make_entry(cost_tracking=True, price_entity="input_number.heat_price")
    )
    assert float(hass.states.get(COST).state) == 5
    await poll(hass, mock_gateway, freezer, heat("1234.667"))
    assert float(hass.states.get(COST).state) == pytest.approx(15.0)
