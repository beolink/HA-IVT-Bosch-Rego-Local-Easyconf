"""The sidebar panel is named after the pump's brand.

As the NIBE integration's panel says NIBE, this one says what the gateway
reports (IVT, Bosch, Buderus), and falls back to the plain word in the
installation's language when no source names a brand or two pumps differ. A
second pump of another brand renames the panel at the same address; a panel
at that address that is not ours is never touched.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.rego_local_easyconf import frontend
from custom_components.rego_local_easyconf.entity import pump_brand
from custom_components.rego_local_easyconf.frontend import panel_title
from custom_components.rego_local_easyconf.model import DeviceDescription


def test_one_brand_names_the_panel():
    assert panel_title(["IVT"], "sv") == "IVT"
    assert panel_title(["IVT", " ivt "], "en") == "IVT"
    assert panel_title(["Buderus", None], "sv") == "Buderus"


def test_no_brand_or_two_brands_give_the_plain_word():
    assert panel_title([], "sv") == "Värmepump"
    assert panel_title([None, ""], "sv-SE") == "Värmepump"
    assert panel_title(["IVT", "Bosch"], "sv") == "Värmepump"
    assert panel_title(["IVT", "Bosch"], "en") == "Heat pump"
    assert panel_title([None], None) == "Heat pump"


def _coordinator(*devices):
    info = SimpleNamespace(devices=list(devices))
    return SimpleNamespace(sources=[SimpleNamespace(info=None), SimpleNamespace(info=info)])


def test_the_brand_comes_from_the_pump_device_not_a_gateway_part():
    mixer = DeviceDescription(key="mixer", name="MM100", kind="mixer", brand="Bosch")
    pump = DeviceDescription(key="boiler", name="Geo 608C", kind="boiler", brand="IVT")
    assert pump_brand(_coordinator(mixer, pump)) == "IVT"
    assert pump_brand(_coordinator(mixer)) is None


def _hass():
    http = SimpleNamespace(async_register_static_paths=AsyncMock())
    return SimpleNamespace(data={}, http=http)


def test_a_pump_of_another_brand_renames_the_panel_once():
    hass = _hass()
    register, remove = AsyncMock(), MagicMock()
    with (
        patch.object(frontend.panel_custom, "async_register_panel", register),
        patch.object(frontend.frontend, "async_remove_panel", remove),
    ):
        asyncio.run(frontend.async_register_frontend(hass, "0.2.5", "IVT"))
        assert register.call_args.kwargs["sidebar_title"] == "IVT"
        assert register.call_args.kwargs["frontend_url_path"] == "rego-easyconf"
        assert register.call_args.kwargs["module_url"].endswith("?v=0.2.5")

        asyncio.run(frontend.async_register_frontend(hass, "0.2.5", "IVT"))
        assert register.call_count == 1 and not remove.called

        asyncio.run(frontend.async_register_frontend(hass, "0.2.5", "Värmepump"))
        assert remove.call_count == 1 and register.call_count == 2
        assert register.call_args.kwargs["sidebar_title"] == "Värmepump"
        assert register.call_args.kwargs["frontend_url_path"] == "rego-easyconf"

        frontend.async_unregister_frontend(hass)
        assert remove.call_count == 2 and not hass.data


def test_a_panel_that_is_not_ours_is_left_alone():
    hass = _hass()
    register, remove = AsyncMock(side_effect=ValueError("Overwriting panel rego-easyconf")), MagicMock()
    with (
        patch.object(frontend.panel_custom, "async_register_panel", register),
        patch.object(frontend.frontend, "async_remove_panel", remove),
    ):
        asyncio.run(frontend.async_register_frontend(hass, "0.2.5", "IVT"))
        asyncio.run(frontend.async_retitle_frontend(hass, "Värmepump"))
        frontend.async_unregister_frontend(hass)
    assert register.call_count == 1 and not remove.called
