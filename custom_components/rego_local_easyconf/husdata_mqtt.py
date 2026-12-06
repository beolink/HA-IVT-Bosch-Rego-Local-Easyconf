"""Husdata H60/H66 over MQTT: the same values, pushed, in the units the interface shows.

Many Husdata interfaces run with their HTTP API switched off and MQTT on - the
H66 on a Rego 2000/3000 this was built against did, publishing to the house's
own broker. Over MQTT (Husdata's MQTT specification, and that H66 recorded on
2026-12-06):

* every value is published on ``<mac>/<MQTT_NAME>/<IDX>``, ``MQTT_NAME``
  ``HP`` by default, as text in the interface's own units ("25.5", "5913.0",
  "24028") - none of the tenths, folded words and firmware differences the
  HTTP API has - and retained, so a new subscriber has them all at once;
* a value is published again when it changes and every ``MQTT_PUBALL``
  minutes (5 on that H66, 20 by default);
* ``<mac>/<name>/STATUS`` says ``online``;
* a write is a message on ``<mac>/<name>/SET/<IDX>`` in the same units, taken
  only with ``MQTT_SUBS`` on; ``GETALL`` on ``<mac>/<name>/CMD`` republishes
  everything.

It reads through Home Assistant's own MQTT integration, so it needs that set
up with the broker the interface publishes to. The names, units and ranges
come from the same list as the HTTP source (husdata.py), and so do the roles:
it is the same source, reached another way.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import re
import time
from typing import Any

from .const import SOURCE_HUSDATA
from .husdata import (
    CONTROLLERS,
    SENTINEL_TEMPS,
    async_ids,
    finish,
    finish_values,
    guess_controller,
    ids,
    point_for,
)
from .model import DeviceDescription, Point, SourceError, SourceInfo, Value, WriteRefused, to_bool

_LOGGER = logging.getLogger(__name__)

_IDX = re.compile(r"^[0-9A-Fa-f]{4}$")
#: Without a message for this long the source counts as away: three missed
#: rounds of Husdata's default MQTT_PUBALL of 20 minutes, beside the changes
#: it publishes in between.
STALE_S = 45 * 60
#: How long setup waits for the retained values to arrive.
WARM_UP_S = 5.0
WRITE_WAIT_S = 10.0

Subscribe = Callable[[str, Callable[[Any], None]], Awaitable[Callable[[], None]]]
Publish = Callable[[str, str], Awaitable[None]]


def mac_of(prefix: str) -> str:
    return prefix.split("/", 1)[0].lower()


def prefix_of(topic: str) -> str | None:
    """``<mac>/HP`` from a value topic ``<mac>/HP/0007``; None for anything else."""
    parts = topic.split("/")
    if len(parts) == 3 and _IDX.match(parts[2]) and re.fullmatch(r"[0-9a-fA-F]{12}", parts[0]):
        return f"{parts[0].lower()}/{parts[1]}"
    return None


def decode_display(idx: str, payload: str) -> Value:
    """A published value as what it measures: it is already in its units."""
    text = str(payload).strip()
    if idx[:1] == "1":
        return to_bool(text) if not text.replace(".", "").isdigit() else float(text) != 0
    try:
        value = float(text.replace(",", "."))
    except ValueError:
        return None
    if idx[:1] == "0" and (value in SENTINEL_TEMPS or not -60 <= value <= 150):
        return None
    return int(value) if value.is_integer() and idx[:1] in ("5", "6") else value


def encode_display(idx: str, value: Value) -> str:
    """A value to write, in the units the interface shows: "21.5", "1"."""
    if idx[:1] == "1":
        return "1" if to_bool(value) else "0"
    number = float(value)  # type: ignore[arg-type]
    return str(int(number)) if number.is_integer() else f"{number:g}"


class HusdataMqttSource:
    kind = SOURCE_HUSDATA
    min_interval = 10.0

    def __init__(self, prefix: str, subscribe: Subscribe, publish: Publish) -> None:
        self.prefix = prefix.strip("/")
        self.mac = mac_of(self.prefix)
        self._subscribe = subscribe
        self._publish = publish
        self._unsubscribe: Callable[[], None] | None = None
        self._raw: dict[str, str] = {}
        self._last_message: float | None = None
        self._online: bool | None = None
        self._changed = asyncio.Event()
        self.controller: str | None = None
        self.info: SourceInfo | None = None
        self.initial_values: dict[str, Value] = {}

    # -- messages --------------------------------------------------------------

    async def _ensure_subscribed(self) -> None:
        if self._unsubscribe is None:
            try:
                self._unsubscribe = await self._subscribe(f"{self.prefix}/+", self._message)
            except Exception as err:  # MQTT not set up, or the broker away
                raise SourceError(f"MQTT is not available for Husdata: {err}") from err

    def _message(self, msg: Any) -> None:
        topic = getattr(msg, "topic", "")
        payload = getattr(msg, "payload", "")
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8", "replace")
        last = topic.rsplit("/", 1)[-1]
        if last == "STATUS":
            self._online = str(payload).strip().lower() == "online"
            return
        if _IDX.match(last):
            self._raw[last.upper()] = str(payload)
            self._last_message = time.monotonic()
            self._changed.set()

    async def _wait_for_values(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            before = len(self._raw)
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=min(1.0, deadline - time.monotonic()))
            except TimeoutError:
                if self._raw and len(self._raw) == before:
                    return  # the retained burst is over

    # -- Source ------------------------------------------------------------------

    async def async_info(self) -> SourceInfo:
        await self._ensure_subscribed()
        if not self._raw:
            try:
                await self._publish(f"{self.prefix}/CMD", "GETALL")
            except Exception:  # republishing is a help, not a need: retained values come anyway
                _LOGGER.debug("Could not ask %s for all values", self.prefix, exc_info=True)
            await self._wait_for_values(WARM_UP_S)
        if not self._raw:
            raise SourceError(f"No Husdata values on MQTT under {self.prefix}/")
        await async_ids()
        self.controller = guess_controller(set(self._raw))
        controller = CONTROLLERS.get(self.controller or "", "IVT")
        self.info = SourceInfo(
            kind=SOURCE_HUSDATA,
            unique_id=f"husdata-{self.mac}",
            name="Husdata (MQTT)",
            model="MQTT",
            host=None,
            devices=[DeviceDescription(key="heatpump", name=controller, kind="heatpump", model=controller, brand="IVT")],
            extra={"transport": "mqtt", "prefix": self.prefix, "controller": self.controller},
            can_write=True,
        )
        return self.info

    async def async_points(self) -> list[Point]:
        if self.info is None:
            await self.async_info()
        await async_ids()
        table = (ids().get(self.controller or "") or {}).get("ids", {})
        extra = (ids().get("H66") or {}).get("ids", {})
        keys = set(self._raw)
        points = [point_for(idx, table.get(idx) or extra.get(idx) or {}) for idx in sorted(keys)]
        values = {p.uid: decode_display(p.key, self._raw[p.key]) for p in points}
        points, self.initial_values = finish(points, values, keys)
        return points

    async def async_read(self, points: list[Point]) -> dict[str, Value]:
        await self._ensure_subscribed()
        if self._online is False:
            raise SourceError(f"Husdata on {self.prefix} says it is offline")
        if self._last_message is None:
            await self._wait_for_values(WARM_UP_S)
        if self._last_message is None:
            raise SourceError(f"No Husdata values on MQTT under {self.prefix}/ yet")
        age = time.monotonic() - self._last_message
        if age > STALE_S:
            raise SourceError(f"No Husdata message on {self.prefix}/ for {age / 60:.0f} min")
        values = {f"{SOURCE_HUSDATA}:heatpump:{idx}": decode_display(idx, raw) for idx, raw in self._raw.items()}
        return finish_values(values)

    async def async_write(self, point: Point, value: Value) -> Value:
        if not point.writable:
            raise WriteRefused(f"{point.key} cannot be written")
        payload = encode_display(point.key, value)
        before = self._raw.get(point.key)
        try:
            await self._publish(f"{self.prefix}/SET/{point.key}", payload)
        except Exception as err:
            raise SourceError(f"MQTT did not take the write to {point.key}: {err}") from err
        # The interface publishes the value again once the controller holds it
        # (with MQTT_SUBS off it ignores the write, and the old value stands).
        deadline = time.monotonic() + WRITE_WAIT_S
        while time.monotonic() < deadline:
            current = self._raw.get(point.key)
            if current is not None and current != before:
                break
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=min(1.0, deadline - time.monotonic()))
            except TimeoutError:
                continue
        current = self._raw.get(point.key)
        return None if current is None else decode_display(point.key, current)

    async def async_close(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None


def for_hass(hass, prefix: str) -> HusdataMqttSource:
    """The source on Home Assistant's own MQTT integration."""
    from homeassistant.components import mqtt

    async def subscribe(topic: str, callback):
        await mqtt.async_wait_for_mqtt_client(hass)
        return await mqtt.async_subscribe(hass, topic, callback, qos=0)

    async def publish(topic: str, payload: str) -> None:
        await mqtt.async_publish(hass, topic, payload, qos=0, retain=False)

    return HusdataMqttSource(prefix, subscribe, publish)


async def async_find_prefix(hass, mac: str, timeout: float = 4.0) -> str | None:
    """``<mac>/<MQTT_NAME>`` for a Husdata interface with this MAC that publishes on the broker."""
    from homeassistant.components import mqtt

    if "mqtt" not in hass.config.components:
        return None
    found: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    def message(msg) -> None:
        prefix = prefix_of(getattr(msg, "topic", ""))
        if prefix and not found.done():
            found.set_result(prefix)

    try:
        unsubscribe = await mqtt.async_subscribe(hass, f"{mac.lower()}/+/+", message, qos=0)
    except Exception:
        return None
    try:
        return await asyncio.wait_for(found, timeout)
    except TimeoutError:
        return None
    finally:
        unsubscribe()
