"""Husdata's raw integers, from its documentation (no unit measured)."""

from __future__ import annotations

from custom_components.rego_local_easyconf.husdata import (
    controller_from_status,
    decode,
    encode,
    firmware_of,
    guess_controller,
)


def test_unsigned_16_bit_negatives():
    # Husdata's own example: "0007":65218 is -31.8 °C.
    assert decode("0007", 65218, 0.1) == -31.8
    assert decode("0007", -7, 0.1) == -0.7
    assert decode("0007", 275, 0.1) == 27.5


def test_counters_stay_unsigned_and_large():
    assert decode("6C55", 37018, 1.0) == 37018
    assert decode("5C52", 844329, 0.1) == 84432.9


def test_sentinels():
    assert decode("0009", 65053, 0.1) is None  # -48.3 °C, Rego 600 sensor not connected
    assert decode("0001", 32768, 0.1) is None


def test_on_off():
    assert decode("1A01", 1, None) is True
    assert decode("1A01", 0, None) is False


def test_writes_x10_on_h66_360702_and_raw_before():
    assert encode("0203", 21.5, 0.1, times_ten=True) == 215
    assert encode("0203", 21.5, 0.1, times_ten=False) == 215
    assert encode("2204", 3, 1.0, times_ten=True) == 30
    assert encode("2204", 3, 1.0, times_ten=False) == 3
    assert encode("1231", True, None, times_ten=True) == 1


def test_status_names_the_controller_and_firmware():
    status = {"status": {"H60ver": "191123", "H1ver": "001910", "mac": "cc50e348ccdf"}}
    assert controller_from_status(status) == "00"
    assert firmware_of(status) == ("H60", "191123")
    assert firmware_of({"status": {"H66ver": "360801"}}) == ("H66", "360801")


def test_controller_guessed_from_the_ids_sent():
    assert guess_controller({"0007", "5C51", "5C54", "C130", "9112", "3108"}) == "10"



class _Response:
    def __init__(self, status: int, text: str) -> None:
        self.status = status
        self._text = text

    async def text(self, errors: str = "strict") -> str:
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None


class _Session:
    """Answers like a web server: path -> (status, body)."""

    def __init__(self, pages: dict[str, tuple[int, str]]) -> None:
        self.pages = pages

    def get(self, url: str, timeout=None):
        path = "/" + url.split("/", 3)[3] if url.count("/") >= 3 else "/"
        return _Response(*self.pages.get(path, (404, f"Page Not Found\n\nURI: {path}")))


async def test_a_husdata_with_its_api_off_is_found_and_marked():
    """As the H66 (360501) on a Rego 2000/3000 answered: a web page, 404 on every /api/ address."""
    from custom_components.rego_local_easyconf.husdata import probe

    session = _Session({"/": (200, "<!DOCTYPE html><html><head><title>Husdata H66</title></head><body>Status</body></html>")})
    found = await probe(session, "10.0.47.242")
    assert found is not None and found.details["api_off"] is True
    assert "API_ENABLED" in found.label
    assert found.details["conf"]["variant"] == "H66"


async def test_a_page_that_is_not_husdata_is_not_found():
    from custom_components.rego_local_easyconf.husdata import probe

    session = _Session({"/": (200, "<html><head><title>Router</title></head></html>")})
    assert await probe(session, "10.0.47.1") is None


async def test_a_husdata_with_its_api_on_is_found_ready():
    import json

    from custom_components.rego_local_easyconf.husdata import probe

    status = {"status": {"H66ver": "360501", "mac": "8813bf64e964"}, "config": {"API_ENABLED": "2"}}
    alldata = {"0007": 42, "0002": 234, "0203": 210, "1A01": 0, "5C51": 845, "5C54": 300, "5C57": 10, "C130": 0}
    session = _Session({"/api/status": (200, json.dumps(status)), "/api/alldata": (200, json.dumps(alldata))})
    found = await probe(session, "10.0.47.242")
    assert found is not None and not found.details.get("api_off")
    assert found.unique_id == "husdata-8813bf64e964"
    assert found.details["controller"] == "10"


async def test_the_recorded_h66_reads_as_its_own_web_page_shows():
    """An H66 (360501) on a Rego 2000/3000, recorded 2026-12-06: every value the page shows as a number."""
    import json
    from pathlib import Path

    from custom_components.rego_local_easyconf.husdata import HusdataSource

    folder = Path(__file__).parent / "fixtures" / "husdata_h66_rego3000"
    status = (folder / "status.json").read_text()
    alldata = (folder / "alldata.json").read_text()
    web = json.loads((folder / "web_values.json").read_text())
    source = HusdataSource(_Session({"/api/status": (200, status), "/api/alldata": (200, alldata)}), "10.0.47.242")
    info = await source.async_info()
    assert (source.variant, source.firmware, source.controller) == ("H66", "360501", "10")
    assert info.can_write  # API_ENABLED "Read/Write"
    points = {p.key: p for p in await source.async_points()}
    values = await source.async_read(list(points.values()))
    wrong = {}
    for idx, shown in web.items():
        if idx not in points or idx[0] == "1":
            continue
        ours = values.get(f"husdata:heatpump:{idx}")
        if ours is None or abs(float(ours) - shown["value"]) > 0.05:
            wrong[idx] = (ours, shown["value"])
    # The aux counters copy the supplied energy on this controller and are left out.
    for idx in ("5C57", "5C58", "5C59"):
        wrong.pop(idx, None)
        assert idx not in points
    assert wrong == {}
    assert values["husdata:heatpump:2C61"] == 5913  # starts: x10 and never folded negative
    assert values["husdata:heatpump:6C60"] == 34219  # compressor hours
    assert values["husdata:heatpump:2202"] == 1  # operating mode 2
    # Consumption is the compressor's alone: 24028 / 12236 = 1.96, not 0.66.
    assert values["husdata:heatpump:5C54+5C57"] == 12236


def test_h66_writes():
    from custom_components.rego_local_easyconf.husdata import encode

    # Before 360702 a mode goes as it is, a temperature x10; from 360702 everything x10.
    assert encode("2202", 1, 0.1, times_ten=False, h66=True) == 1
    assert encode("0203", 21.5, 0.1, times_ten=False, h66=True) == 215
    assert encode("2202", 1, 0.1, times_ten=True, h66=True) == 10


async def test_a_husdata_that_resets_the_first_requests_is_still_found():
    """The H66 reset the first request on a fresh connection now and then; the search asks again."""
    import json

    import aiohttp

    from custom_components.rego_local_easyconf import scanner

    status = json.dumps({"status": {"Version": "360501", "H1ver": "10", "mac": "02000000a1b2"}, "config": {"API_ENABLED": "Read/Write"}})
    alldata = json.dumps({"0007": 43, "0203": 190})

    class Resetting(_Session):
        def __init__(self):
            super().__init__({"/api/status": (200, status), "/api/alldata": (200, alldata)})
            self.resets = 4  # every probe of the first round

        def get(self, url, timeout=None):
            if self.resets:
                self.resets -= 1
                raise aiohttp.ClientOSError(54, "Connection reset by peer")
            return super().get(url, timeout)

    scanner.RETRY_AFTER_S = 0
    found = await scanner.identify(Resetting(), "10.0.47.242")
    assert found is not None and found.kind == "husdata" and not found.details.get("api_off")
