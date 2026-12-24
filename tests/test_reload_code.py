"""nut.reload_code loads the Python files from disk again, and puts the old ones back."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import json
from pathlib import Path
import sys
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState, OperationNotAllowed
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from custom_components.nut import _CODE_VERSION, _clear_restart_repairs
from custom_components.nut.const import DOMAIN

PACKAGE = "custom_components.nut"
ROOT = Path(__file__).parents[1] / "custom_components" / "nut"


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
def edit_code() -> Iterator[Callable[[str, str], None]]:
    """Append to a real package file for one test; the original comes back after."""
    saved: dict[Path, bytes] = {}

    def edit(name: str, text: str, *, replace: bool = False) -> None:
        path = ROOT / name
        saved.setdefault(path, path.read_bytes())
        path.write_text(text if replace else saved[path].decode() + text)

    yield edit
    for path, data in saved.items():
        path.write_bytes(data)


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


def wrap_setup(*, before: str = "", after: str = "") -> str:
    """Code for the end of __init__.py that wraps async_setup_entry."""
    return (
        "\n\n_real_setup_entry = async_setup_entry\n\n\n"
        "async def async_setup_entry(hass, entry):\n"
        + before
        + "    result = await _real_setup_entry(hass, entry)\n"
        + after
        + "    return result\n"
    )


def fail_for(title: str) -> str:
    """A line for wrap_setup that makes the setup of one entry fail."""
    return f"    if entry.title == {title!r}:\n        raise RuntimeError('boom')\n"


RETRY = (
    "    if entry.title == 'Retrying':\n"
    "        from homeassistant.exceptions import ConfigEntryNotReady\n"
    "        raise ConfigEntryNotReady\n"
)


def current() -> Any:
    """The package as it is in sys.modules now."""
    return sys.modules[PACKAGE]


async def reload_code(hass: HomeAssistant) -> None:
    """Call the action and let everything settle."""
    await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)
    await hass.async_block_till_done()


def refuse_unload(
    hass: HomeAssistant,
    entry_id: str,
    failure: bool | Exception,
    when: Callable[[], bool] = lambda: True,
) -> Any:
    """Make async_unload fail for one entry: return False, or raise the exception."""
    real = hass.config_entries.async_unload

    async def unload(eid: str, *args: Any, **kwargs: Any) -> bool:
        if eid == entry_id and when():
            if isinstance(failure, Exception):
                raise failure
            return failure
        return await real(eid, *args, **kwargs)

    return patch.object(hass.config_entries, "async_unload", unload)


def capture(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Collect the hot_reload events."""
    events: list[dict[str, Any]] = []
    hass.bus.async_listen("hot_reload", lambda event: events.append(event.data))
    return events


async def test_reload_code_replaces_the_modules(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    entry = init_integration
    old = {n: m for n, m in sys.modules.items() if n.startswith(PACKAGE)}
    events = capture(hass)
    assert hass.services.has_service(DOMAIN, "reload_code")

    with patch.object(old[PACKAGE], "_CODE_VERSION", "2000.1.1.1"):
        await reload_code(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert current() is not old[PACKAGE]
    assert sys.modules[f"{PACKAGE}.const"] is not old[f"{PACKAGE}.const"]
    assert hass.services.has_service(DOMAIN, "reload_code")
    assert events == [
        {
            "domain": DOMAIN,
            "ok": True,
            "version": current()._CODE_VERSION,
            "previous_version": "2000.1.1.1",
            "error": None,
        }
    ]


async def test_a_disabled_entry_is_left_alone(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    disabled = MockConfigEntry(
        domain=DOMAIN,
        title="Off",
        data={CONF_HOST: "mock", CONF_PORT: 3493},
        disabled_by=config_entries.ConfigEntryDisabler.USER,
    )
    disabled.add_to_hass(hass)
    await reload_code(hass)
    assert disabled.state is ConfigEntryState.NOT_LOADED


async def test_setup_that_does_not_finish_is_reported(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    with (
        patch.object(
            config_entries.ConfigEntries, "async_setup", AsyncMock(return_value=False)
        ),
        pytest.raises(HomeAssistantError, match="is not set up yet"),
    ):
        await reload_code(hass)
    assert hass.services.has_service(DOMAIN, "reload_code")


async def test_a_syntax_error_unloads_nothing(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    old = current()
    events = capture(hass)
    edit_code("const.py", "\nX = (\n")

    with pytest.raises(HomeAssistantError, match=r"const\.py line \d+.*unchanged"):
        await reload_code(hass)

    assert init_integration.state is ConfigEntryState.LOADED
    assert current() is old
    [event] = events
    assert event["ok"] is False
    assert event["version"] == event["previous_version"] == _CODE_VERSION
    assert "const.py line" in event["error"]


async def test_an_import_error_puts_the_previous_code_back(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    old = current()
    old_flow = config_entries.HANDLERS[DOMAIN]
    edit_code("const.py", "\nNAME = no_such_name\n")

    with pytest.raises(HomeAssistantError, match="previous code is running again"):
        await reload_code(hass)

    assert init_integration.state is ConfigEntryState.LOADED
    assert current() is old
    assert sys.modules["custom_components"].nut is old
    assert config_entries.HANDLERS[DOMAIN] is old_flow
    assert hass.services.has_service(DOMAIN, "reload_code")

    (ROOT / "const.py").write_bytes(
        (ROOT / "const.py").read_bytes().split(b"\nNAME")[0]
    )
    await reload_code(hass)  # the action works again once the code is fixed
    assert current() is not old
    assert init_integration.state is ConfigEntryState.LOADED


async def test_an_async_setup_that_returns_false_puts_the_previous_code_back(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    old = current()
    edit_code(
        "__init__.py", "\n\nasync def async_setup(hass, config):\n    return False\n"
    )
    with pytest.raises(HomeAssistantError, match="async_setup returned False"):
        await reload_code(hass)
    assert current() is old
    assert init_integration.state is ConfigEntryState.LOADED


async def test_a_late_setup_error_puts_the_previous_code_back(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    """The new code fails after its platforms are up: no new entities are left."""
    old = current()
    count = len(hass.states.async_entity_ids())
    listeners = hass.bus.async_listeners().get(
        ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, 0
    )
    edit_code("__init__.py", wrap_setup(after="    raise RuntimeError('boom')\n"))

    with pytest.raises(HomeAssistantError, match=r"did not set up.*previous code"):
        await reload_code(hass)

    assert current() is old
    assert init_integration.state is ConfigEntryState.LOADED
    assert len(hass.states.async_entity_ids()) == count
    assert (
        hass.bus.async_listeners().get(ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, 0)
        == listeners
    )


async def test_a_rollback_fires_an_event_with_the_old_version(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    events = capture(hass)
    edit_code("const.py", "\nNAME = no_such_name\n")
    with pytest.raises(HomeAssistantError):
        await reload_code(hass)
    [event] = events
    assert event["ok"] is False
    assert event["version"] == event["previous_version"] == _CODE_VERSION
    assert "previous code is running again" in event["error"]


async def test_a_rollback_that_cannot_set_the_entry_up_says_so(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    edit_code("const.py", "\nNAME = no_such_name\n")
    real_setup = hass.config_entries.async_setup
    calls: list[str] = []

    async def setup(entry_id: str) -> bool:
        calls.append(entry_id)
        return False if len(calls) else await real_setup(entry_id)

    with (
        patch.object(hass.config_entries, "async_setup", setup),
        pytest.raises(HomeAssistantError, match=r"did not set up .* again either"),
    ):
        await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)


async def test_overlapping_reloads_are_refused(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    hass.data[f"{DOMAIN}_hot_reload_running"] = True  # as while another call imports
    with pytest.raises(HomeAssistantError, match="already reloading"):
        await reload_code(hass)
    hass.data.pop(f"{DOMAIN}_hot_reload_running")
    await reload_code(hass)
    assert f"{DOMAIN}_hot_reload_running" not in hass.data


@pytest.mark.parametrize(
    ("failure", "message"),
    [(False, "Second did not unload"), (OperationNotAllowed("nope"), "nope")],
)
async def test_a_refused_unload_sets_the_earlier_entries_up_again(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    failure: bool | Exception,
    message: str,
) -> None:
    second = await add_entry(hass, "Second")
    old = current()
    with (
        refuse_unload(hass, second.entry_id, failure),
        pytest.raises(HomeAssistantError, match=message),
    ):
        await reload_code(hass)

    assert init_integration.state is ConfigEntryState.LOADED
    assert current() is old
    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await reload_code(hass)  # latched: the stuck entry may be partly torn down


async def test_a_refused_unload_names_entries_that_stay_down(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    second = await add_entry(hass, "Second")
    real_setup = hass.config_entries.async_setup

    async def setup(entry_id: str) -> bool:
        if entry_id == init_integration.entry_id:
            raise RuntimeError("boom")
        return await real_setup(entry_id)

    with (
        refuse_unload(hass, second.entry_id, False),
        patch.object(hass.config_entries, "async_setup", setup),
        pytest.raises(HomeAssistantError, match=r"\['UPS'\] did not set up"),
    ):
        await reload_code(hass)


async def test_a_rollback_puts_the_config_flow_handler_back(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    old_flow = config_entries.HANDLERS[DOMAIN]
    edit_code("const.py", "\nNAME = no_such_name\n")
    with pytest.raises(HomeAssistantError, match="previous code is running again"):
        await reload_code(hass)
    assert config_entries.HANDLERS[DOMAIN] is old_flow


async def test_a_rollback_removes_a_handler_that_was_not_registered(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    edit_code("const.py", "\nNAME = no_such_name\n")
    real_get = config_entries.HANDLERS.get
    # The snapshot sees none; the import registers the new class, the rollback drops it.
    with (
        patch.object(
            config_entries.HANDLERS,
            "get",
            lambda k, d=None: None if k == DOMAIN else real_get(k, d),
        ),
        pytest.raises(HomeAssistantError),
    ):
        await reload_code(hass)
    assert DOMAIN not in config_entries.HANDLERS


@pytest.mark.parametrize("failure", [False, OperationNotAllowed("nope")])
async def test_a_refused_unload_in_the_rollback_keeps_the_other_entries_running(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
    failure: bool | Exception,
) -> None:
    second = await add_entry(hass, "Second")
    # The new code sets the first entry up, then fails on the second
    edit_code("__init__.py", wrap_setup(before=fail_for("Second")))
    old = current()
    with (
        refuse_unload(
            hass, second.entry_id, failure, when=lambda: current() is not old
        ),
        pytest.raises(
            HomeAssistantError, match=r"\['Second'\] did not unload"
        ) as raised,
    ):
        await reload_code(hass)

    assert current() is not old  # the new package stays in place: nothing was swapped
    assert "new code is still running" in str(raised.value)
    assert "did not set up again" not in str(raised.value)
    assert init_integration.state is ConfigEntryState.LOADED  # on the new code
    assert hass.services.has_service(DOMAIN, "reload_code")
    with pytest.raises(HomeAssistantError, match="restart Home Assistant"):
        await reload_code(hass)  # the guard refuses


async def test_failed_platform_cleanup_blocks_the_module_swap(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    old = current()
    edit_code("__init__.py", wrap_setup(after="    raise RuntimeError('boom')\n"))
    real = hass.config_entries.async_forward_entry_unload

    async def forward_unload(entry: Any, platform: Any) -> bool:
        # Only the rollback's cleanup of the failed entry fails, not the first unload
        return False if current() is not old else await real(entry, platform)

    with (
        patch.object(hass.config_entries, "async_forward_entry_unload", forward_unload),
        pytest.raises(HomeAssistantError, match="new code is still running"),
    ):
        await reload_code(hass)
    stuck_code = current()
    assert stuck_code is not old

    with pytest.raises(HomeAssistantError, match="restart Home Assistant"):
        await reload_code(hass)  # refused before anything is torn down
    assert current() is stuck_code


async def test_a_platform_cleanup_that_raises_blocks_the_module_swap(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    old = current()
    edit_code("__init__.py", wrap_setup(after="    raise RuntimeError('boom')\n"))
    real = hass.config_entries.async_forward_entry_unload

    async def forward_unload(entry: Any, platform: Any) -> bool:
        if current() is old:
            return await real(entry, platform)
        raise RuntimeError("boom")

    with (
        patch.object(hass.config_entries, "async_forward_entry_unload", forward_unload),
        pytest.raises(HomeAssistantError, match="new code is still running"),
    ):
        await reload_code(hass)
    assert current() is not old


async def test_a_retrying_entry_is_set_up_again_when_the_rollback_keeps_the_new_code(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    broken = await add_entry(hass, "Second")
    retrying = await add_entry(hass, "Retrying")
    old = current()
    edit_code("__init__.py", wrap_setup(before=fail_for("Second") + RETRY))
    with (
        refuse_unload(hass, broken.entry_id, False, when=lambda: current() is not old),
        pytest.raises(HomeAssistantError, match="new code is still running") as raised,
    ):
        await reload_code(hass)

    assert "did not set up again" not in str(raised.value)
    assert (
        retrying.state is ConfigEntryState.SETUP_RETRY
    )  # reset by the unload, set up again
    assert init_integration.state is ConfigEntryState.LOADED


async def test_a_stuck_rollback_names_the_entries_it_could_not_bring_back(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    broken = await add_entry(hass, "Second")
    old = current()
    edit_code("__init__.py", wrap_setup(before=fail_for("Second")))
    real_setup = hass.config_entries.async_setup

    async def setup(entry_id: str) -> bool:
        # Only the rollback's setup fails: by then the second entry's setup has failed
        if (
            entry_id == init_integration.entry_id
            and broken.state is ConfigEntryState.SETUP_ERROR
        ):
            raise RuntimeError("boom")
        return await real_setup(entry_id)

    with (
        refuse_unload(hass, broken.entry_id, False, when=lambda: current() is not old),
        patch.object(hass.config_entries, "async_setup", setup),
        pytest.raises(HomeAssistantError, match=r"did not set up again"),
    ):
        await reload_code(hass)


async def test_a_retrying_entry_that_forwarded_a_platform_is_cleaned_up(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    await add_entry(hass, "Second")
    retrying = await add_entry(hass, "Retrying")
    count = len(hass.states.async_entity_ids())
    edit_code("__init__.py", wrap_setup(after=fail_for("Second") + RETRY))
    with pytest.raises(HomeAssistantError, match="previous code is running again"):
        await reload_code(hass)

    assert retrying.state is ConfigEntryState.LOADED
    assert len(hass.states.async_entity_ids()) == count  # none left from the new code


async def test_an_entry_whose_platform_cleanup_failed_is_not_set_up_again(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    broken = await add_entry(hass, "Second")
    old = current()
    edit_code("__init__.py", wrap_setup(after=fail_for("Second")))
    real = hass.config_entries.async_forward_entry_unload

    async def forward_unload(entry: Any, platform: Any) -> bool:
        return (
            False
            if current() is not old and entry is broken
            else await real(entry, platform)
        )

    with (
        patch.object(hass.config_entries, "async_forward_entry_unload", forward_unload),
        patch.object(
            hass.config_entries, "async_setup", wraps=hass.config_entries.async_setup
        ) as setup,
        pytest.raises(HomeAssistantError, match="new code is still running"),
    ):
        await reload_code(hass)

    # once for the new code's failed setup, not again by the fallback
    assert [c.args[0] for c in setup.call_args_list].count(broken.entry_id) == 1


async def test_entries_with_the_same_title_are_told_apart(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    """Only the entry whose platform cleanup failed is held back, not its namesake."""
    twin = await add_entry(hass, init_integration.title, "twin_entry_id")
    old = current()
    edit_code(
        "__init__.py",
        wrap_setup(
            after=f"    if entry.entry_id == {init_integration.entry_id!r}:\n"
            "        raise RuntimeError('boom')\n"
        ),
    )
    real = hass.config_entries.async_forward_entry_unload

    async def forward_unload(entry: Any, platform: Any) -> bool:
        stuck = current() is not old and entry is init_integration
        return False if stuck else await real(entry, platform)

    with (
        patch.object(hass.config_entries, "async_forward_entry_unload", forward_unload),
        pytest.raises(HomeAssistantError, match="new code is still running") as raised,
    ):
        await reload_code(hass)

    assert "did not set up again" not in str(raised.value)
    assert (
        twin.state is ConfigEntryState.LOADED
    )  # set up again, though it shares a title
    assert init_integration.state is not ConfigEntryState.LOADED


async def test_entities_left_after_an_apparent_unload_block_the_swap(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    old = current()
    edit_code("__init__.py", wrap_setup(after="    raise RuntimeError('boom')\n"))
    real = hass.config_entries.async_forward_entry_unload

    async def pretend(entry: Any, platform: Any) -> bool:
        if current() is old:
            return await real(entry, platform)  # the first unload is real
        return True  # the rollback's cleanup reports success, removes nothing

    with (
        patch.object(hass.config_entries, "async_forward_entry_unload", pretend),
        pytest.raises(HomeAssistantError, match="new code is still running"),
    ):
        await reload_code(hass)
    assert current() is not old


async def test_a_loaded_entry_whose_entities_survive_its_unload_blocks_the_swap(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    await add_entry(hass, "Second")
    old = current()
    edit_code("__init__.py", wrap_setup(after=fail_for("Second")))
    real = hass.config_entries.async_unload_platforms

    async def keep_entities(entry: Any, platforms: Any) -> bool:
        # Reports success without removing the first entry's entities
        if entry is init_integration and current() is not old:
            return True
        return await real(entry, platforms)

    with (
        patch.object(hass.config_entries, "async_unload_platforms", keep_entities),
        pytest.raises(HomeAssistantError, match="new code is still running"),
    ):
        await reload_code(hass)


async def test_entities_left_by_the_first_unload_stop_the_reload(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    second = await add_entry(hass, "Second")
    old = current()
    real = hass.config_entries.async_unload_platforms

    async def keep_entities(entry: Any, platforms: Any) -> bool:
        return True if entry is second else await real(entry, platforms)

    with (
        patch.object(hass.config_entries, "async_unload_platforms", keep_entities),
        pytest.raises(HomeAssistantError, match="left entities behind"),
    ):
        await reload_code(hass)
    assert current() is old
    assert init_integration.state is ConfigEntryState.LOADED
    with pytest.raises(HomeAssistantError, match="restart Home Assistant"):
        await reload_code(hass)  # latched: a retry leaves the modules in place too
    assert current() is old


async def test_an_entry_added_during_the_reload_is_rolled_back_too(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[[str, str], None],
) -> None:
    other = await add_entry(hass, "Second")
    old = current()
    edit_code("__init__.py", wrap_setup(before=fail_for("Second")))
    added = MockConfigEntry(
        domain=DOMAIN,
        title="Added",
        unique_id="added",
        data={CONF_HOST: "mock", CONF_PORT: 3493},
        entry_id="added_entry_id",
    )
    real_setup = hass.config_entries.async_setup

    async def setup(entry_id: str) -> bool:
        if entry_id == other.entry_id and current() is not old:
            added.add_to_hass(hass)  # the user adds a server, set up on the new code
            await real_setup(added.entry_id)
        return await real_setup(entry_id)

    with (
        patch.object(hass.config_entries, "async_setup", setup),
        pytest.raises(HomeAssistantError, match="previous code is running again"),
    ):
        await reload_code(hass)
    assert current() is old
    assert added.state is ConfigEntryState.LOADED


async def test_reload_clears_only_the_running_versions_restart_repair(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(_clear_restart_repairs.__globals__, "_CODE_VERSION", "1.2.3")
    for domain, issue_id, issue_domain in (
        ("marketplace", "restart_required_1_tags/1.2.3", DOMAIN),
        ("marketplace", "restart_required_2_tags/v1.2.3", DOMAIN),
        ("marketplace", "restart_required_3_tags/1.2.4", DOMAIN),
        ("marketplace", "restart_required_4_tags/1.2.3", "ssh"),
        ("marketplace", "critical_x", DOMAIN),
        (DOMAIN, "restart_required_x", DOMAIN),
    ):
        ir.async_create_issue(
            hass,
            domain,
            issue_id,
            is_fixable=False,
            issue_domain=issue_domain,
            severity=ir.IssueSeverity.WARNING,
            translation_key="x",
        )
    baseline(hass)
    _clear_restart_repairs(hass)
    assert set(ir.async_get(hass).issues) == {
        ("marketplace", "restart_required_3_tags/1.2.4"),
        ("marketplace", "restart_required_4_tags/1.2.3"),
        ("marketplace", "critical_x"),
        (DOMAIN, "restart_required_x"),
    }


def test_code_version_is_the_manifest_version() -> None:
    manifest = json.loads((ROOT / "manifest.json").read_text())
    assert manifest["version"] == _CODE_VERSION


async def test_an_entry_removed_during_the_reload_is_skipped(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    other = await add_entry(hass, "Second")
    real_setup = hass.config_entries.async_setup

    async def setup(entry_id: str) -> bool:
        if entry_id == init_integration.entry_id:  # first up: the other goes meanwhile
            await hass.config_entries.async_remove(other.entry_id)
        return await real_setup(entry_id)

    old = current()
    with patch.object(hass.config_entries, "async_setup", setup):
        await reload_code(hass)

    assert hass.config_entries.async_get_entry(other.entry_id) is None
    assert init_integration.state is ConfigEntryState.LOADED
    assert current() is not old


async def test_a_setup_that_raises_after_the_swap_puts_the_previous_code_back(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    other = await add_entry(hass, "Second")
    old = current()
    real_setup = hass.config_entries.async_setup

    async def setup(entry_id: str) -> bool:
        if entry_id == init_integration.entry_id and current() is not old:
            raise OperationNotAllowed("state changed")
        return await real_setup(entry_id)

    with (
        patch.object(hass.config_entries, "async_setup", setup),
        pytest.raises(HomeAssistantError, match="previous code is running again"),
    ):
        await reload_code(hass)

    assert current() is old
    assert init_integration.state is ConfigEntryState.LOADED
    assert other.state is ConfigEntryState.LOADED


def baseline(hass: HomeAssistant) -> None:
    """The requirements this process started with, as an entry setup records them."""
    data = hass.data.setdefault(f"{DOMAIN}_hot_reload", {})
    data["requirements"] = current()._REQUIREMENTS


def restart_repairs(hass: HomeAssistant) -> None:
    """Marketplace's restart repairs: two of ours, and two that are not."""
    for domain, issue_id, issue_domain in (
        ("marketplace", "restart_required_1_tags/1.2.3", DOMAIN),
        ("marketplace", "restart_required_1_tags/1.2.4", DOMAIN),
        ("marketplace", "restart_required_2_tags/1.2.3", "ssh"),
        ("marketplace", "critical_x/1.2.3", DOMAIN),
    ):
        ir.async_create_issue(
            hass,
            domain,
            issue_id,
            is_fixable=False,
            issue_domain=issue_domain,
            severity=ir.IssueSeverity.WARNING,
            translation_key="x",
        )


KEPT_REPAIRS = {
    ("marketplace", "restart_required_2_tags/1.2.3"),
    ("marketplace", "critical_x/1.2.3"),
}


async def test_same_python_clears_every_restart_repair_for_us(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A different signature leaves them; the same one (no Python change) drops ours."""
    restart_repairs(hass)
    baseline(hass)
    monkeypatch.setattr(current(), "_RUNNING_CODE", "old")
    monkeypatch.setattr(current(), "_code_signature", lambda: "new")
    await current()._async_clear_if_same_code(hass)
    assert len(ir.async_get(hass).issues) == 4
    monkeypatch.setattr(current(), "_code_signature", lambda: "old")
    await current()._async_clear_if_same_code(hass)
    assert set(ir.async_get(hass).issues) == KEPT_REPAIRS


async def test_unreadable_code_clears_nothing(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    restart_repairs(hass)
    monkeypatch.setattr(current(), "_RUNNING_CODE", None)
    await current()._async_clear_if_same_code(hass)
    assert len(ir.async_get(hass).issues) == 4


async def test_a_new_repair_is_cleared_by_the_listener(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Marketplace raises its repair after setup: dropped if the Python is unchanged."""
    monkeypatch.setattr(current(), "_code_signature", lambda: current()._RUNNING_CODE)
    restart_repairs(hass)
    await hass.async_block_till_done()
    assert set(ir.async_get(hass).issues) == KEPT_REPAIRS


def test_signature_follows_python_and_requirements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.py").write_text("x = 1")
    (tmp_path / "sub" / "b.py").write_text("y = 2")
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"requirements": []}')
    monkeypatch.setattr(current(), "__file__", str(tmp_path / "__init__.py"))
    base = current()._code_signature()
    manifest.write_text('{"requirements": ["foo==1"]}')
    assert current()._code_signature() != base
    manifest.write_text('{"requirements": []}')
    assert current()._code_signature() == base
    (tmp_path / "sub" / "b.py").write_text("y = 3")
    assert current()._code_signature() != base
    manifest.unlink()
    assert current()._code_signature() is None


async def test_one_listener_and_it_goes_with_the_last_entry(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    def listeners() -> int:
        return hass.bus.async_listeners().get(
            ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, 0
        )

    before = listeners()
    await current()._async_setup_entry_done(hass)  # as a second entry's setup would
    assert listeners() == before

    second = await add_entry(hass, "Second")
    assert await hass.config_entries.async_unload(init_integration.entry_id)
    assert listeners() == before  # another entry is still loaded
    assert await hass.config_entries.async_unload(second.entry_id)
    assert listeners() == before - 1


async def test_a_failed_unload_keeps_the_listener(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    def listeners() -> int:
        return hass.bus.async_listeners().get(
            ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, 0
        )

    before = listeners()
    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=False)
    ):
        assert not await hass.config_entries.async_unload(init_integration.entry_id)
    assert listeners() == before


def restart_repair(
    hass: HomeAssistant, version: str, issue_domain: str = DOMAIN
) -> str:
    """One Marketplace restart repair; returns its issue id."""
    issue_id = f"restart_required_123_tags/{version}"
    ir.async_create_issue(
        hass,
        "marketplace",
        issue_id,
        is_fixable=True,
        issue_domain=issue_domain,
        severity=ir.IssueSeverity.WARNING,
        translation_key="restart_required",
    )
    return issue_id


def repairs(hass: HomeAssistant) -> set[str]:
    """The ids of the Marketplace's repairs."""
    return {i for (d, i) in ir.async_get(hass).issues if d == "marketplace"}


def manifest_text(**changes: Any) -> str:
    """The manifest as it is now, with some keys changed."""
    manifest = json.loads((current_dir() / "manifest.json").read_text())
    return json.dumps(manifest | changes)


def current_dir() -> Path:
    """The folder of the package that is running."""
    return Path(current().__file__).parent


async def test_a_rollback_leaves_the_restart_repair(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[..., None],
) -> None:
    await add_entry(hass, "Second")
    edit_code("__init__.py", wrap_setup(before=fail_for("Second")))
    edit_code("manifest.json", manifest_text(version="2.0.0"), replace=True)
    waiting = restart_repair(hass, "v2.0.0")
    await hass.async_block_till_done()

    with pytest.raises(HomeAssistantError, match="previous code is running again"):
        await reload_code(hass)

    assert waiting in repairs(hass)  # the first entry's setup did not clear it


@pytest.mark.parametrize("text", ["{", "[]"])
async def test_an_unreadable_manifest_clears_nothing(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[..., None],
    text: str,
) -> None:
    edit_code("manifest.json", text, replace=True)
    assert current()._code_signature() is None
    assert current()._requirements() is None
    waiting = restart_repair(hass, "1.0.1")
    await hass.async_block_till_done()
    assert waiting in repairs(hass)


async def test_a_repair_raised_during_the_check_is_not_cleared(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    late: list[str] = []
    real = hass.async_add_executor_job

    async def job(func: Any, *args: Any) -> Any:
        result = await real(func, *args)
        late.append(restart_repair(hass, "9.9.9"))  # raised while the check ran
        return result

    first = restart_repair(hass, "1.0.1")
    with patch.object(hass, "async_add_executor_job", job):
        await current()._async_clear_if_same_code(hass)

    assert repairs(hass) == set(late)
    assert first not in repairs(hass)


async def test_changed_requirements_leave_the_restart_repair(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[..., None],
) -> None:
    edit_code(
        "manifest.json",
        manifest_text(requirements=["some-new-package==1.0"]),
        replace=True,
    )
    waiting = restart_repair(hass, "1.0.1")
    await hass.async_block_till_done()
    assert waiting in repairs(hass)


async def test_a_reload_with_new_requirements_leaves_the_restart_repair(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[..., None],
) -> None:
    edit_code(
        "manifest.json",
        manifest_text(version="2.0.0", requirements=["some-new-package==1.0"]),
        replace=True,
    )
    waiting = restart_repair(hass, "v2.0.0")
    await hass.async_block_till_done()

    await reload_code(hass)

    assert init_integration.state is ConfigEntryState.LOADED
    assert waiting in repairs(hass)  # the new package is installed only by a restart

    # A later entry setup (say, a retry) keeps the same rule
    await current()._async_setup_entry_done(hass)
    assert waiting in repairs(hass)


async def test_a_reload_sweeps_a_repair_raised_during_it(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[..., None],
) -> None:
    edit_code("const.py", "\n# changed\n")
    real_setup = hass.config_entries.async_setup

    async def setup(entry_id: str) -> bool:
        restart_repair(hass, "1.0.1")  # raised while the new code is being set up
        return await real_setup(entry_id)

    with patch.object(hass.config_entries, "async_setup", setup):
        await reload_code(hass)

    assert repairs(hass) == set()


async def test_a_check_started_before_a_reload_does_not_clear_during_it(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    running = f"{DOMAIN}_hot_reload_running"
    hass.data[running] = True  # keeps the listener from clearing it on creation
    waiting = restart_repair(hass, "1.0.1")
    await hass.async_block_till_done()
    hass.data.pop(running)
    real = hass.async_add_executor_job

    async def job(func: Any, *args: Any) -> Any:
        result = await real(func, *args)
        hass.data[running] = True  # a reload begins while the check runs
        return result

    with patch.object(hass, "async_add_executor_job", job):
        await current()._async_clear_if_same_code(hass)

    assert waiting in repairs(hass)
    hass.data.pop(running)


async def test_a_repair_raised_during_the_final_check_is_checked_again(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    edit_code: Callable[..., None],
) -> None:
    edit_code("const.py", "\n# changed\n")
    real = hass.async_add_executor_job
    late: list[str] = []

    async def job(func: Any, *args: Any) -> Any:
        result = await real(func, *args)
        if getattr(func, "__name__", "") == "read" and not late:
            late.append(restart_repair(hass, "1.0.1"))  # during the reload's own check
        return result

    with patch.object(hass, "async_add_executor_job", job):
        await reload_code(hass)
        await hass.async_block_till_done()

    assert repairs(hass) == set()


async def test_a_reload_with_no_entry_loaded_still_works(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    await hass.config_entries.async_remove(init_integration.entry_id)
    old = current()
    await reload_code(hass)  # nothing to set up, so nothing to check afterwards
    assert current() is not old


async def _set_up(hass, mock_nut_client):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "mock", CONF_PORT: 3493})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_reload_code_refreshes_the_integration_record(hass, mock_nut_client):
    from homeassistant.loader import DATA_INTEGRATIONS

    await _set_up(hass, mock_nut_client)
    old = hass.data[DATA_INTEGRATIONS][DOMAIN]
    with patch("aionut.AIONUTClient", mock_nut_client.factory):
        await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)
        await hass.async_block_till_done()
    assert hass.data[DATA_INTEGRATIONS][DOMAIN] is not old


async def test_reload_code_refuses_when_the_files_are_not_accepted(
    hass, mock_nut_client
):
    import pytest

    from homeassistant.exceptions import HomeAssistantError

    await _set_up(hass, mock_nut_client)
    with (
        patch("homeassistant.loader.async_get_custom_components", return_value={}),
        patch("custom_components.nut.async_get_custom_components", return_value={}),
        pytest.raises(HomeAssistantError, match="does not accept the files"),
    ):
        await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)
