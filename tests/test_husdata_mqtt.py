"""Husdata over MQTT, fed the messages an H66 on a Rego 2000/3000 published on 2026-12-06."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from custom_components.rego_local_easyconf.husdata_mqtt import (
    HusdataMqttSource,
    decode_display,
    encode_display,
    prefix_of,
)

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "husdata_h66_rego3000" / "mqtt_retained.json").read_text())
PREFIX = "02000000a1b2/HP"


class Broker:
    """Retained messages delivered on subscribe; SET topics answered as the interface does."""

    def __init__(self, retained: dict[str, str], subs_on: bool = True) -> None:
        self.retained = dict(retained)
        self.callbacks = []
        self.published: list[tuple[str, str]] = []
        self.subs_on = subs_on

    async def subscribe(self, topic, callback):
        self.callbacks.append((topic, callback))
        base = topic.rstrip("+").rstrip("/")
        for t, payload in self.retained.items():
            if t.startswith(base + "/") and t.count("/") == topic.count("/"):
                callback(SimpleNamespace(topic=t, payload=payload))

        def unsubscribe():
            self.callbacks.remove((topic, callback))

        return unsubscribe

    async def publish(self, topic, payload):
        self.published.append((topic, payload))
        if "/SET/" in topic and self.subs_on:
            idx = topic.rsplit("/", 1)[-1]
            value_topic = f"{PREFIX}/{idx}"
            self.retained[value_topic] = payload

            async def later():
                await asyncio.sleep(0.05)
                for _t, cb in list(self.callbacks):
                    cb(SimpleNamespace(topic=value_topic, payload=payload))

            asyncio.get_running_loop().create_task(later())


def test_topics_and_values():
    assert prefix_of("8813bf64e964/HP/0007") == "8813bf64e964/HP"
    assert prefix_of("8813bf64e964/HP/STATUS") is None
    assert prefix_of("homeassistant/sensor/x/config") is None
    assert decode_display("0002", "25.5") == 25.5
    assert decode_display("2C61", "5913.0") == 5913
    assert decode_display("5C51", "24028") == 24028
    assert decode_display("1A01", "1") is True
    assert decode_display("1231", "0") is False
    assert encode_display("0203", 21.5) == "21.5"
    assert encode_display("2202", 1.0) == "1"
    assert encode_display("1231", True) == "1"


async def test_the_recorded_h66_over_mqtt():
    broker = Broker(RECORDED)
    source = HusdataMqttSource(PREFIX, broker.subscribe, broker.publish)
    info = await source.async_info()
    assert info.unique_id == "husdata-02000000a1b2"
    assert source.controller == "10"
    points = {p.key: p for p in await source.async_points()}
    assert "5C57" not in points  # the aux counters copy the supplied energy here too
    values = await source.async_read(list(points.values()))
    assert values["husdata:heatpump:0002"] == 25.5
    assert values["husdata:heatpump:2C61"] == 5913
    assert values["husdata:heatpump:6C60"] == 34219
    assert values["husdata:heatpump:2202"] == 1.0
    assert values["husdata:heatpump:5C54+5C57"] == 12236
    assert values["husdata:heatpump:1A01"] is True


async def test_a_write_is_read_back_from_what_the_interface_publishes():
    broker = Broker(RECORDED)
    source = HusdataMqttSource(PREFIX, broker.subscribe, broker.publish)
    await source.async_info()
    points = {p.key: p for p in await source.async_points()}
    stored = await source.async_write(points["0203"], 20.5)
    assert ("02000000a1b2/HP/SET/0203", "20.5") in broker.published
    assert stored == 20.5


async def test_with_mqtt_subs_off_the_old_value_stands():
    import custom_components.rego_local_easyconf.husdata_mqtt as module

    module.WRITE_WAIT_S = 0.3
    broker = Broker(RECORDED, subs_on=False)
    source = HusdataMqttSource(PREFIX, broker.subscribe, broker.publish)
    await source.async_info()
    points = {p.key: p for p in await source.async_points()}
    assert await source.async_write(points["0203"], 20.5) == 19.0


async def test_offline_and_silent():
    import pytest

    from custom_components.rego_local_easyconf.model import SourceError

    broker = Broker({**RECORDED, f"{PREFIX}/STATUS": "offline"})
    source = HusdataMqttSource(PREFIX, broker.subscribe, broker.publish)
    await source.async_info()
    with pytest.raises(SourceError):
        await source.async_read([])
    import custom_components.rego_local_easyconf.husdata_mqtt as module

    module.WARM_UP_S = 0.2
    empty = HusdataMqttSource("02000000ffff/HP", Broker({}).subscribe, Broker({}).publish)
    with pytest.raises(SourceError):
        await empty.async_info()


async def test_a_pump_that_reports_no_power_gets_the_estimate():
    """C130 read 0 W with the compressor on: the role falls to consumption per run hour, 12236 kWh / 34219 h."""
    from custom_components.rego_local_easyconf.merge import bind, first_value

    broker = Broker(RECORDED)
    source = HusdataMqttSource(PREFIX, broker.subscribe, broker.publish)
    await source.async_info()
    points = await source.async_points()
    values = await source.async_read(points)
    assert values["husdata:heatpump:C130"] is None  # 0 W with 1A01 on
    assert values["husdata:heatpump:power_estimate"] == 358
    bindings, _own = bind({"husdata": points})
    value, point = first_value(bindings["compressor_power"], values, {"husdata": True})
    assert (value, point.key) == (358, "power_estimate")
    # compressor at rest: 0 W, and a real C130 reading stands as it is
    resting = {**values, "husdata:heatpump:1A01": False, "husdata:heatpump:C130": 0}
    from custom_components.rego_local_easyconf.husdata import finish_values

    rested = finish_values(resting)
    assert rested["husdata:heatpump:power_estimate"] == 0
    assert rested["husdata:heatpump:C130"] == 0


async def test_the_controls_are_switches_on_by_default_with_names():
    """The hot water program, the aux heater's permission and the four external
    inputs, as the H66 on Berneborg's Rego 2000/3000 publishes them: on by
    default from the first source, named in Swedish and English, the on/off
    ones as switches."""
    from custom_components.rego_local_easyconf.entity import platform_for_point
    from custom_components.rego_local_easyconf.explanations import explain_point
    from custom_components.rego_local_easyconf.names import default_on, name_for

    broker = Broker(RECORDED)
    source = HusdataMqttSource(PREFIX, broker.subscribe, broker.publish)
    await source.async_info()
    points = {p.key: p for p in await source.async_points()}
    values = await source.async_read(list(points.values()))
    controls = ("2213", "2215", "2233", "2234", "2235", "2236")
    assert {k: platform_for_point(points[k]) for k in controls} == {
        "2213": "number", "2215": "switch", "2233": "switch", "2234": "switch",
        "2235": "switch", "2236": "switch"}
    assert all(default_on(points[k], first_source=True) for k in controls)
    assert not any(default_on(points[k], first_source=False) for k in controls)
    # the rest of Husdata's own values stay off, as before
    assert not default_on(points["0009"], first_source=True)
    assert [name_for(points[k], "sv") for k in ("2213", "2215", "2233", "2236")] == [
        "Varmvattenprogram", "Elpatron tillåten", "Extern styrning 1", "Extern styrning 4"]
    assert name_for(points["2215"], "en") == "Immersion heater allowed"
    assert "pumpens egen meny" in explain_point(points["2233"], "sv")
    assert "immersion heater" in explain_point(points["2215"], "en")
    # read as published: program 1, the heater not allowed, the inputs open
    assert values["husdata:heatpump:2213"] == 1
    assert values["husdata:heatpump:2215"] == 0
    assert points["2215"].unit is None and points["2215"].minimum is None


async def test_a_switch_writes_one_or_zero_and_reads_the_pump_back():
    from custom_components.rego_local_easyconf.model import to_bool

    broker = Broker(RECORDED)
    source = HusdataMqttSource(PREFIX, broker.subscribe, broker.publish)
    await source.async_info()
    points = {p.key: p for p in await source.async_points()}
    stored = await source.async_write(points["2233"], True)
    assert broker.published[-1] == (f"{PREFIX}/SET/2233", "1")
    assert to_bool(stored) is True
    stored = await source.async_write(points["2233"], False)
    assert broker.published[-1] == (f"{PREFIX}/SET/2233", "0")
    assert to_bool(stored) is False
