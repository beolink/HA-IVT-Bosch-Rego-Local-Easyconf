"""Husdata H60 and H66: IVT's older controllers, and the EMS ones, over HTTP.

Husdata's interfaces sit on the controller's own bus - the Rego 600's serial
port, the Rego 800/1000's CAN bus, the Rego 2000/3000's EMS bus - and give
every value as a variable ID over a small HTTP API:

* ``GET /api/alldata`` - every value, as raw integers keyed by a 4-digit hex ID;
* ``GET /api/set?idx=XXXX&val=N`` - a write, answered "Ok" whether or not the
  ID exists, so every write is read back;
* ``GET /api/status`` - firmware, the MAC address and the controller.

The API has to be switched on in the interface's settings (``API_ENABLED`` 1
to read, 2 to write too) and the interface restarted.

The first hex digit of an ID is its type: 0 temperature in tenths, 1 on/off,
2 a number, 3 percent in tenths, 5 kWh in tenths, 6 hours, 7 minutes, 8
degree minutes, 9 kW in tenths, C watts. An ID can be written exactly when its
second digit is 2 (Husdata's own firmware tests the same thing). The names,
units, scales and ranges per controller are Husdata's published variable
lists (husdata_ids.json, from online.husdata.se/h-docs/C00 ... C35.pdf, read
2026-11-24); a type-2 number's scale differs per ID and is null where Husdata
does not say.

Built from that documentation and Husdata's own example code only: no H60 or
H66 has been measured. What is known to vary, and handled here:

* the H60 sends negative numbers as unsigned 16-bit (``"0007": 65218`` is
  -31.8 °C), newer firmware as negative numbers - both are read;
* H66 firmware 360702 and later take every API write "x10", modes included;
  older firmware takes the raw value;
* IDs move between firmware versions, so the points are the IDs the interface
  actually sends, named from the list where the list knows them.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import re
from typing import Any

import aiohttp

from .const import SOURCE_HUSDATA
from .model import BOOL, NUMBER, DeviceDescription, Point, SourceError, SourceInfo, Value, WriteRefused, to_bool

_LOGGER = logging.getLogger(__name__)

TIMEOUT = aiohttp.ClientTimeout(total=10)
IDS_FILE = Path(__file__).parent / "husdata_ids.json"

#: Default scale and unit per first hex digit.
TYPES: dict[str, tuple[float, str | None, str | None]] = {
    # digit: (scale, unit, device_class)
    "0": (0.1, "°C", "temperature"),
    "1": (1.0, None, None),
    "2": (1.0, None, None),
    "3": (0.1, "%", None),
    "4": (0.1, "A", "current"),
    "5": (0.1, "kWh", "energy"),
    "6": (1.0, "h", "duration"),
    "7": (1.0, "min", "duration"),
    "8": (1.0, "K*min", None),
    "9": (0.1, "kW", "power"),
    "A": (1.0, None, None),
    "B": (1.0, None, None),
    "C": (1.0, "W", "power"),
}
SIGNED = frozenset({"0", "2", "8"})
#: Readings that mean "no sensor": 0x8000, NIBE's 32758, Rego 600's -48.3 °C.
SENTINELS_RAW = frozenset({-32768, 32768, 32758})
SENTINEL_TEMPS = frozenset({-48.3})

CONTROLLERS = {
    "00": "IVT Rego 600/637",
    "05": "IVT Rego 400",
    "10": "IVT Rego 2000/3000",
    "15": "IVT Rego 5200",
    "30": "IVT Rego 1000",
    "35": "IVT Rego 800",
}

_IDS: dict[str, Any] | None = None


def ids() -> dict[str, Any]:
    global _IDS
    if _IDS is None:
        try:
            _IDS = json.loads(IDS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _IDS = {}
    return _IDS


async def async_ids() -> dict[str, Any]:
    """ids(), its file read on an executor the first time: never in the event loop."""
    if _IDS is None:
        await asyncio.get_running_loop().run_in_executor(None, ids)
    return ids()


def guess_controller(keys: set[str]) -> str | None:
    """The controller whose list shares the most IDs with what the interface sends."""
    best, score = None, 0
    for code, table in ids().items():
        if code == "H66":
            continue
        overlap = len(keys & set(table["ids"]))
        if overlap > score:
            best, score = code, overlap
    return best


def controller_from_status(status: dict[str, Any]) -> str | None:
    h1 = str((status.get("status") or {}).get("H1ver") or "")
    if len(h1) >= 2 and h1[:2] in CONTROLLERS:
        return h1[:2]
    return None


def firmware_of(status: dict[str, Any]) -> tuple[str, str | None]:
    """("H60" | "H66", firmware) from /api/status.

    The H60 names its firmware ``H60ver``. The H66 (360501, measured) says
    ``Version``, which Husdata's documentation does not show."""
    inner = status.get("status") or {}
    for key, value in inner.items():
        match = re.fullmatch(r"(H6\d)ver", str(key), re.IGNORECASE)
        if match:
            return match.group(1).upper(), str(value)
    if inner.get("Version") is not None:
        return "H66", str(inner["Version"])
    return "H60", None


#: The value types an H66 sends multiplied by ten. Measured on an H66
#: (firmware 360501, Rego 2000/3000) against its own web page on 2026-12-06:
#: temperatures (0), numbers and modes (2: operating mode 1 came as 10,
#: compressor starts 5913 as 59130), percent (3), kWh (5), hours (6: 55231 h
#: as 552310) and kW (9). Amperes (4), minutes (7) and degree minutes (8) did
#: not occur there and are taken to follow the rest.
H66_TENTHS = frozenset("023456789")


def scale_for(idx: str, meta: dict, variant: str | None) -> float:
    """What a raw value is multiplied by: per Husdata's list on the H60, a tenth
    for every numeric type on the H66."""
    digit = idx[:1].upper()
    if variant == "H66":
        return 0.1 if digit in H66_TENTHS else 1.0
    if meta.get("scale") is not None:
        return float(meta["scale"])
    return TYPES.get(digit, (1.0, None, None))[0]


def write_right(api_enabled: str) -> bool:
    """Whether API_ENABLED lets the API write: ``2`` in the documentation,
    ``Read/Write`` on the H66 (measured); empty where the firmware omits it."""
    return api_enabled.strip().lower() in ("2", "read/write", "rw", "")


def decode(idx: str, raw: Any, scale: float | None, h66: bool = False) -> Value:
    """A raw alldata value as what it measures.

    The H60 sends 16-bit words, a negative temperature as 65218 for -31.8 °C.
    The H66 sends plain integers - 552310 for 55231 h, which no 16-bit word
    holds - so its values are never folded."""
    if raw is None:
        return None
    try:
        number = int(raw)
    except (TypeError, ValueError):
        try:
            number = int(float(raw))
        except (TypeError, ValueError):
            return None
    digit = idx[:1].upper()
    if not h66 and digit in SIGNED and 32768 <= number <= 65535:
        number -= 65536
    if number in SENTINELS_RAW:
        return None
    if digit == "1":
        return bool(number)
    value = number * (scale if scale is not None else TYPES.get(digit, (1.0, None, None))[0])
    value = round(value, 3)
    if digit == "0" and (value in SENTINEL_TEMPS or not -60 <= value <= 150):
        return None
    return value


def encode(idx: str, value: Value, scale: float | None, times_ten: bool, h66: bool = False) -> int:
    """The val= of a write.

    H66 360702 and later take every value x10, modes included ("mode 2 is now
    also set as 20", Husdata's release notes). Earlier H66 firmware takes a
    mode or number (type 2) as it is and the rest x10. The H60 takes the raw
    value its list gives."""
    if idx[:1] == "1":
        return 1 if to_bool(value) else 0
    number = float(value)  # type: ignore[arg-type]
    if times_ten:
        return round(number * 10)
    if h66:
        return round(number) if idx[:1] == "2" else round(number * 10)
    return round(number / (scale or 1.0))


_AUX = ("5C57", "5C58", "5C59")
_SUPPLIED = ("5C51", "5C52", "5C53")


def aux_copies_supplied(values: dict[str, Value]) -> bool:
    """True when the aux heater's three counters equal the supplied energy's.

    On an H66 on a Rego 2000/3000 (measured 2026-12-06) 5C57-5C59 read exactly
    5C51-5C53: 24028, 16253 and 7766 kWh. Added to the compressor's 12236 kWh
    that gave a coefficient of performance of 0.66 instead of 1.96. Counters
    that copy another to the kilowatt hour are no aux heater's."""
    pairs = [(values.get(f"{SOURCE_HUSDATA}:heatpump:{a}"), values.get(f"{SOURCE_HUSDATA}:heatpump:{s}"))
             for a, s in zip(_AUX, _SUPPLIED, strict=True)]
    known = [(a, s) for a, s in pairs if a is not None and s is not None]
    return bool(known) and all(a == s for a, s in known) and any(a for a, _s in known)


#: Settings (type 2) that are on or off although Husdata's list gives them as
#: numbers: the aux heater's permission ("Add heat enabled" on a Rego 2000)
#: and the Rego 2000/3000's four external inputs (EXT 1-4: the pump does
#: what its own menu says an active input does). A setting the list ranges
#: 0-1 counts too.
ON_OFF_SETTINGS = frozenset({"2215", "2233", "2234", "2235", "2236"})


def on_off(idx: str, meta: dict) -> bool:
    if idx[:1] == "1":
        return True
    if idx[:1] != "2":
        return False
    return idx.upper() in ON_OFF_SETTINGS or (meta.get("min") == 0 and meta.get("max") == 1)


def point_for(idx: str, meta: dict) -> Point:
    """The point of one variable ID, named and ranged from Husdata's list where it knows it."""
    digit = idx[:1]
    _default, unit, device_class = TYPES.get(digit, (1.0, None, None))
    unit = meta.get("unit") or unit
    writable = len(idx) == 4 and idx[1] == "2"
    options = meta.get("options") or []
    switch = on_off(idx, meta)
    return Point(
        source=SOURCE_HUSDATA,
        device="heatpump",
        key=idx,
        title=meta.get("name_en") or f"Husdata {idx}",
        kind=BOOL if switch else NUMBER,
        unit=None if switch else unit,
        device_class=None if switch else device_class,
        state_class=(
            "total_increasing" if digit in ("5", "6") or idx in ("2C61",)
            else ("measurement" if digit in ("0", "3", "4", "9", "C") and not writable else None)
        ),
        writable=writable,
        minimum=None if switch else (float(meta["min"]) if "min" in meta else (float(min(options)) if options else None)),
        maximum=None if switch else (float(meta["max"]) if "max" in meta else (float(max(options)) if options else None)),
        step=None if switch else (0.5 if unit == "°C" and writable else 1.0),
    )


TOTAL = Point(SOURCE_HUSDATA, "heatpump", "5C54+5C57", "Compr. + aux consumption", NUMBER,
              unit="kWh", device_class="energy", state_class="total_increasing")


def consumption(values: dict[str, Value]) -> Value:
    """Compressor plus aux heater consumption; the compressor's alone where the
    aux counters only copy the supplied energy."""
    a = values.get(f"{SOURCE_HUSDATA}:heatpump:5C54")
    b = values.get(f"{SOURCE_HUSDATA}:heatpump:5C57")
    if a is None:
        return None
    if b is None or aux_copies_supplied(values):
        return round(float(a), 1)
    return round(float(a) + float(b), 1)


#: The compressor's electric power where the pump reports none, from its own
#: counters: the compressor's consumption over its run time (5C54 kWh / 6C60 h)
#: while the compressor runs (1A01), 0 while it rests. The H66 on an exhaust
#: air IVT (Rego 2000/3000) sent C130 "Power draw HP" 0, the compressor speed
#: 0 % and the compressor power 0 kW with the compressor on (2026-12-06), so
#: the house card had no power for it; its counters gave 12236 kWh over
#: 34219 h, 358 W. An average over the pump's life: a single-speed compressor
#: draws close to it, an inverter one more at full speed and less at low.
ESTIMATE = Point(SOURCE_HUSDATA, "heatpump", "power_estimate",
                 "Electric power (estimated: compressor consumption per run hour)", NUMBER,
                 unit="W", device_class="power", state_class="measurement")
_ESTIMATE_KEYS = frozenset({"1A01", "5C54", "6C60"})


def _num(values: dict[str, Value], idx: str) -> float | None:
    v = values.get(f"{SOURCE_HUSDATA}:heatpump:{idx}")
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def power_estimate(values: dict[str, Value]) -> Value:
    running = values.get(f"{SOURCE_HUSDATA}:heatpump:1A01")
    kwh, hours = _num(values, "5C54"), _num(values, "6C60")
    if running is None or kwh is None or not hours:
        return None
    return round(kwh / hours * 1000) if running else 0


def finish(points: list[Point], values: dict[str, Value], keys: set[str]) -> tuple[list[Point], dict[str, Value]]:
    """The points and first values of an installation, with the total consumption
    beside them and no aux counters that only copy the supplied energy."""
    if {"5C54", "5C57"} <= keys:
        # Total consumption is the compressor's and the aux heater's together,
        # as on the EMS bus; Husdata lists them apart.
        points = [*points, TOTAL]
    if keys >= _ESTIMATE_KEYS:
        points = [*points, ESTIMATE]
    copies = aux_copies_supplied(values)
    values = finish_values(values)
    if copies:
        points = [p for p in points if p.key not in _AUX]
        for idx in _AUX:
            values.pop(f"{SOURCE_HUSDATA}:heatpump:{idx}", None)
    return points, values


def finish_values(values: dict[str, Value]) -> dict[str, Value]:
    values = dict(values)
    values[TOTAL.uid] = consumption(values)
    values[ESTIMATE.uid] = power_estimate(values)
    # A power draw of 0 W with the compressor running is no reading: the pump
    # does not report it, and the estimate stands in.
    draw = f"{SOURCE_HUSDATA}:heatpump:C130"
    if values.get(f"{SOURCE_HUSDATA}:heatpump:1A01") is True and values.get(draw) in (0, 0.0):
        values[draw] = None
    if aux_copies_supplied(values):
        for idx in _AUX:
            values[f"{SOURCE_HUSDATA}:heatpump:{idx}"] = None
    return values


class HusdataSource:
    kind = SOURCE_HUSDATA
    min_interval = 15.0

    def __init__(self, session: aiohttp.ClientSession, host: str, variant: str | None = None) -> None:
        self._session = session
        self.host = host.strip().rstrip("/")
        self.variant = variant
        self.firmware: str | None = None
        self.controller: str | None = None
        self._scales: dict[str, float | None] = {}
        self._lock = asyncio.Lock()
        self.info: SourceInfo | None = None
        self.initial_values: dict[str, Value] = {}

    @property
    def base(self) -> str:
        return self.host if self.host.startswith("http") else f"http://{self.host}"

    async def _get(self, path: str) -> Any:
        async with self._lock:
            try:
                async with self._session.get(self.base + path, timeout=TIMEOUT) as response:
                    status = response.status
                    text = await response.text()
            except (aiohttp.ClientError, TimeoutError) as err:
                raise SourceError(f"Husdata at {self.host} did not answer {path}: {err}") from err
        if status != 200:
            raise SourceError(f"Husdata at {self.host} answered {status} to {path}")
        try:
            return json.loads(text)
        except ValueError as err:
            raise SourceError(f"Husdata at {self.host} answered {path} with {text[:60]!r}") from err

    @property
    def h66(self) -> bool:
        return self.variant == "H66"

    @property
    def times_ten(self) -> bool:
        if self.variant != "H66" or not self.firmware:
            return False
        try:
            return int(re.sub(r"\D", "", self.firmware)[:6]) >= 360702
        except ValueError:
            return False

    async def async_info(self) -> SourceInfo:
        status = await self._get("/api/status")
        if not isinstance(status, dict) or "status" not in status:
            raise SourceError(f"{self.host} does not answer like a Husdata interface")
        self.variant, self.firmware = firmware_of(status)
        inner = status.get("status") or {}
        mac = str(inner.get("mac") or "").lower().replace(":", "")
        self.controller = controller_from_status(status)
        api = str((status.get("config") or {}).get("API_ENABLED", "")).strip()
        self.info = SourceInfo(
            kind=SOURCE_HUSDATA,
            unique_id=f"husdata-{mac or self.host}",
            name=f"Husdata {self.variant}",
            model=self.variant,
            sw_version=self.firmware,
            host=self.host,
            devices=[DeviceDescription(key="heatpump", name=CONTROLLERS.get(self.controller or "", "IVT"), kind="heatpump",
                                       model=CONTROLLERS.get(self.controller or ""), brand="IVT")],
            extra={"api_enabled": api, "controller": self.controller, "mac": mac},
            can_write=write_right(api),
        )
        return self.info

    async def async_points(self) -> list[Point]:
        data = await self._get("/api/alldata")
        if not isinstance(data, dict):
            raise SourceError("Husdata's alldata is not a list of values; is the API switched on (API_ENABLED)?")
        keys = {str(k).upper() for k in data}
        await async_ids()
        if self.controller is None:
            self.controller = guess_controller(keys)
            if self.info is not None and self.controller:
                self.info.devices[0].model = CONTROLLERS.get(self.controller)
        table = (ids().get(self.controller or "") or {}).get("ids", {})
        extra = (ids().get("H66") or {}).get("ids", {})
        points: list[Point] = []
        values: dict[str, Value] = {}
        for idx in sorted(keys):
            meta = table.get(idx) or extra.get(idx) or {}
            scale = scale_for(idx, meta, self.variant)
            self._scales[idx] = scale
            point = point_for(idx, meta)
            points.append(point)
            values[point.uid] = decode(idx, data.get(idx, data.get(idx.lower())), scale, self.h66)
        points, self.initial_values = finish(points, values, keys)
        return points

    async def async_read(self, points: list[Point]) -> dict[str, Value]:
        data = await self._get("/api/alldata")
        if not isinstance(data, dict):
            raise SourceError("Husdata's alldata is not a list of values")
        upper = {str(k).upper(): v for k, v in data.items()}
        if upper and all(v in (0, "0") for v in upper.values()):
            # Right after the interface restarts it can send all zeros.
            raise SourceError("Husdata sent only zeros (restarting?)")
        values: dict[str, Value] = {}
        for idx, raw in upper.items():
            values[f"{SOURCE_HUSDATA}:heatpump:{idx}"] = decode(idx, raw, self._scales.get(idx), self.h66)
        return finish_values(values)

    async def async_write(self, point: Point, value: Value) -> Value:
        if not point.writable:
            raise WriteRefused(f"{point.key} cannot be written")
        val = encode(point.key, value, self._scales.get(point.key), self.times_ten, self.h66)
        answer = await self._get(f"/api/set?idx={point.key}&val={val}")
        if isinstance(answer, dict) and str(answer.get("response", "")).lower() not in ("ok", ""):
            raise WriteRefused(f"Husdata refused {point.key}={val}: {answer.get('response')}")
        await asyncio.sleep(2)
        values = await self.async_read([point])
        return values.get(point.uid)

    async def async_close(self) -> None:
        """The session is Home Assistant's."""


async def probe(session: aiohttp.ClientSession, host: str):
    """A Found for a Husdata interface at ``host``, else None.

    A Husdata whose API is switched off (``API_ENABLED`` OFF, the factory
    setting) answers 404 to every ``/api/`` address while its web page is
    there, titled "Husdata H66". Seen on an H66 (firmware 360501, Rego
    2000/3000) that sent everything over MQTT instead: the setup said nothing
    answered, which was not true. It is found by that page and marked
    ``api_off``, so the flow can say which setting to change.
    """
    from .scanner import Found

    source = HusdataSource(session, host)
    try:
        info = await source.async_info()
    except SourceError:
        page = await _web_page(session, source.base)
        if page is None:
            return None
        variant, mac = page
        return Found(
            kind=SOURCE_HUSDATA,
            host=host,
            label=f"Husdata {variant} på {host}: API avstängt (API_ENABLED är OFF)",
            unique_id=f"husdata-{mac}" if mac else None,
            details={"brand": "IVT", "api_off": True, "mac": mac, "conf": {"variant": variant}},
        )
    try:
        points = await source.async_points()
    except SourceError:
        points = []
    controller = CONTROLLERS.get(source.controller or "", "IVT")
    label = f"Husdata {source.variant} {source.firmware or ''} på {host}: {controller}".replace("  ", " ")
    details = {"brand": "IVT", "controller": source.controller, "conf": {"variant": source.variant}}
    if not points:
        label += " (API avstängt? Sätt API_ENABLED till Read/Write)"
        details["api_off"] = True
    return Found(kind=SOURCE_HUSDATA, host=host, label=label, unique_id=info.unique_id, details=details)


_TITLE = re.compile(r"<title>\s*Husdata\s+(H6\d)\s*</title>", re.IGNORECASE)


_MAC = re.compile(r"Mac Address.{0,80}?([0-9a-fA-F]{12})", re.IGNORECASE | re.DOTALL)


async def _web_page(session: aiohttp.ClientSession, base: str) -> tuple[str, str | None] | None:
    """("H60" | "H66", MAC) when the address serves Husdata's own web page.

    The H66's status page shows its MAC address ("Mac Address" then
    ``8813bf64e964``), which is also the first part of its MQTT topics."""
    try:
        async with session.get(base + "/", timeout=TIMEOUT) as response:
            if response.status != 200:
                return None
            text = await response.text(errors="replace")
    except (aiohttp.ClientError, TimeoutError):
        return None
    match = _TITLE.search(text[:4096])
    if not match:
        return None
    mac = _MAC.search(text)
    return match.group(1).upper(), (mac.group(1).lower() if mac else None)
