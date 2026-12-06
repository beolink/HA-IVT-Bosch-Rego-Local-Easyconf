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
