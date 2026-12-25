"""nut.reload_code is wired to the shared hot_reload helper."""

from __future__ import annotations

from collections.abc import Iterator
import sys
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant

from custom_components.nut.const import DOMAIN

PACKAGE = "custom_components.nut"


@pytest.fixture(autouse=True)
def keep_modules(
    monkeypatch: pytest.MonkeyPatch, mock_nut_client: Any
) -> Iterator[None]:
    """Put the originally imported modules back for other tests' patches."""
    # A reload that succeeds registers the new flow class for good; undo it afterwards.
    if old_flow := config_entries.HANDLERS.get(DOMAIN):
        monkeypatch.setitem(config_entries.HANDLERS, DOMAIN, old_flow)
    saved = {n: m for n, m in sys.modules.items() if n.startswith(PACKAGE)}
    # The conftest fake patches the old module; a re-imported one gets it from the library.
    with patch("aionut.AIONUTClient", mock_nut_client.factory):
        yield
    for name in [n for n in sys.modules if n.startswith(PACKAGE)]:
        del sys.modules[name]
    sys.modules.update(saved)
    sys.modules["custom_components"].nut = saved[PACKAGE]


@pytest.fixture
async def init_integration(hass: HomeAssistant) -> MockConfigEntry:
    """A set-up entry titled "UPS"."""
    return await add_entry(hass, "UPS")


async def add_entry(
    hass: HomeAssistant, title: str, entry_id: str | None = None
) -> MockConfigEntry:
    """Set up another entry of the domain."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        data={CONF_HOST: "mock", CONF_PORT: 3493},
        entry_id=entry_id or f"{title.lower()}_entry_id",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_reload_code_is_registered_and_leaves_the_entry_loaded(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    old = sys.modules[PACKAGE]
    assert hass.services.has_service(DOMAIN, "reload_code")

    await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)
    await hass.async_block_till_done()

    assert init_integration.state is ConfigEntryState.LOADED
    assert sys.modules[PACKAGE] is not old
    assert hass.services.has_service(DOMAIN, "reload_code")
