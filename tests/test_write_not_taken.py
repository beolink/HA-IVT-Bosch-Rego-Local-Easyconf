"""A Husdata write the pump does not keep is an error, not a quiet success.

Husdata answers "Ok" to anything well formed; on Berneborg's Rego 2000/3000
the pump kept a hot water program of 1 when 0 was written, kept the aux
heater's permission off, and the external inputs never moved (no EXT cable).
The coordinator now says so; a pump that clamps to a new value has taken the
write, and EMS-ESP's queued writes are left as they were.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.rego_local_easyconf.coordinator import RegoCoordinator
from custom_components.rego_local_easyconf.model import BOOL, NUMBER, Point, same_value, shown

PROGRAM = Point("husdata", "heatpump", "2213", "Warm Water program", NUMBER, writable=True, step=1.0)
EXT = Point("husdata", "heatpump", "2233", "External control", BOOL, writable=True)
SETPOINT = Point("emsesp", "thermostat", "hc1.seltemp", "selected room temperature", NUMBER,
                 writable=True, step=0.5)


def test_same_value():
    assert same_value(EXT, True, 1.0) and same_value(EXT, False, 0.0) and not same_value(EXT, True, 0.0)
    assert same_value(PROGRAM, 1, 1.0) and not same_value(PROGRAM, 0, 1.0)
    assert same_value(SETPOINT, 21.0, 21.2) and not same_value(SETPOINT, 21.0, 21.5)


def test_shown_reads_as_a_person_would():
    assert shown(PROGRAM, 0.0) == "0" and shown(PROGRAM, 2) == "2"
    assert shown(SETPOINT, 20.5) == "20.5" and shown(SETPOINT, "21.0") == "21"
    assert shown(EXT, True) == "1" and shown(EXT, 0.0) == "0"


def _coordinator(kind, before, holds):
    coordinator = RegoCoordinator.__new__(RegoCoordinator)

    class Client:
        async def async_write(self, point, value):
            return holds

    state = SimpleNamespace(kind=kind, client=Client())
    coordinator.values = {}
    coordinator._write_lock = asyncio.Lock()
    coordinator.source = lambda _kind: state
    coordinator.async_set_updated_data = lambda data: None
    return coordinator


async def test_a_husdata_write_the_pump_does_not_keep_is_an_error():
    for point, before, asked, holds, said in (
        (PROGRAM, 1.0, 0, 1.0, ("0", "1")),
        (EXT, 0.0, True, 0.0, ("1", "0")),
    ):
        coordinator = _coordinator("husdata", before, holds)
        coordinator.values[point.uid] = before
        with pytest.raises(HomeAssistantError) as err:
            await coordinator.async_write_point(point, asked)
        assert err.value.translation_key == "write_not_taken"
        assert err.value.translation_placeholders == {"key": point.key, "asked": said[0], "held": said[1]}


async def test_taken_clamped_and_other_sources_are_no_error():
    # taken
    coordinator = _coordinator("husdata", 1.0, 2.0)
    coordinator.values[PROGRAM.uid] = 1.0
    assert await coordinator.async_write_point(PROGRAM, 2) == 2.0
    # the same value again
    coordinator = _coordinator("husdata", 0.0, 0.0)
    coordinator.values[EXT.uid] = 0.0
    assert await coordinator.async_write_point(EXT, False) == 0.0
    # clamped to a new value: taken, the pump's value stands
    coordinator = _coordinator("husdata", 20.0, 25.0)
    coordinator.values[SETPOINT.uid] = 20.0
    assert await coordinator.async_write_point(SETPOINT, 30.0) == 25.0
    assert coordinator.values[SETPOINT.uid] == 25.0
    # EMS-ESP queues its writes: an unchanged read-back is no error there
    coordinator = _coordinator("emsesp", 20.0, 20.0)
    coordinator.values[SETPOINT.uid] = 20.0
    assert await coordinator.async_write_point(SETPOINT, 21.0) == 20.0
    # nothing known before: no judgement
    coordinator = _coordinator("husdata", None, 1.0)
    assert await coordinator.async_write_point(PROGRAM, 0) == 1.0
