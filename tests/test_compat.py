import builtins
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock

import pytest

from ..src import compat

TEST_SESSION = "platform:FriendMessage:user123"


def test_import_falls_back_to_legacy_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    legacy_config = type("LegacyConfig", (), {})

    async def legacy_builder(**kwargs):
        return kwargs

    legacy_agent = ModuleType("astrbot.core.astr_main_agent")
    legacy_agent.MainAgentBuildConfig = legacy_config
    legacy_agent.build_main_agent = legacy_builder
    legacy_events = ModuleType("astrbot.core.cron.events")
    legacy_events.CronMessageEvent = type("LegacyCronEvent", (), {})
    real_import = builtins.__import__

    def import_without_native(name, globals=None, locals=None, fromlist=(), level=0):
        if name.startswith("astrbot.core.astr_agent_runtime.main_agent") or name == (
            "astrbot.core.platform.agent_wakeup_event"
        ):
            raise ModuleNotFoundError(name)
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setitem(sys.modules, legacy_agent.__name__, legacy_agent)
    monkeypatch.setitem(sys.modules, legacy_events.__name__, legacy_events)
    monkeypatch.setattr(builtins, "__import__", import_without_native)
    source = Path(compat.__file__)
    spec = importlib.util.spec_from_file_location(
        "_lite_initiative_compat_legacy", source
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)

    spec.loader.exec_module(module)

    assert module._NATIVE_AGENT is False
    assert module.HAS_NATIVE_CONVERSATION_PERSISTENCE is False
    assert module.MainAgentBuildConfig is legacy_config
    assert module._build_main_agent is legacy_builder
    assert module._CronMessageEvent is legacy_events.CronMessageEvent


@pytest.mark.asyncio
async def test_build_main_agent_legacy_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = object()
    builder = AsyncMock(return_value=expected)
    monkeypatch.setattr(compat, "_NATIVE_AGENT", False)
    monkeypatch.setattr(compat, "_build_main_agent", builder)
    event = MagicMock()
    context = MagicMock()
    config = MagicMock()
    provider = MagicMock()

    result = await compat.build_main_agent(
        event=event,
        plugin_context=context,
        config=config,
        provider=provider,
    )

    assert result is expected
    builder.assert_awaited_once_with(
        event=event,
        plugin_context=context,
        config=config,
        provider=provider,
        req=None,
        apply_reset=True,
    )


@pytest.mark.asyncio
async def test_build_main_agent_native_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = object()
    builder = AsyncMock(return_value=expected)
    monkeypatch.setattr(compat, "_NATIVE_AGENT", True)
    monkeypatch.setattr(compat, "_build_main_agent", builder)
    event = MagicMock()
    context = MagicMock()
    config = MagicMock()

    result = await compat.build_main_agent(
        event=event,
        plugin_context=context,
        config=config,
    )

    assert result is expected
    builder.assert_awaited_once_with(
        event=event,
        plugin_context=context,
        config=config,
        provider=None,
        req=None,
    )


def test_create_agent_event_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = MagicMock()
    event_factory = MagicMock(return_value=expected)
    monkeypatch.setattr(compat, "_NATIVE_AGENT", False)
    monkeypatch.setattr(compat, "_CronMessageEvent", event_factory, raising=False)
    context = MagicMock()
    extras = {"lite_initiative_decision": True}

    event = compat.create_agent_event(
        context,
        TEST_SESSION,
        "decision prompt",
        role="admin",
        extras=extras,
    )

    assert event is expected
    event_factory.assert_called_once_with(
        context=context,
        session=compat.MessageSession.from_str(TEST_SESSION),
        message="decision prompt",
        sender_id="user123",
        sender_name="user123",
        extras=extras,
    )
    assert event.role == "admin"


@pytest.mark.skipif(not compat._NATIVE_AGENT, reason="Requires AstrBot 4.30+")
def test_create_agent_event_native(mock_context: MagicMock) -> None:
    event = compat.create_agent_event(
        mock_context,
        TEST_SESSION,
        "decision prompt",
        extras={"lite_initiative_decision": True},
    )

    assert event.unified_msg_origin == TEST_SESSION
    assert event.message_str == "decision prompt"
    assert event.get_extra("lite_initiative_decision") is True
    assert event.source == "plugin"
    assert event.source_id == "astrbot_plugin_lite_initiative"


@pytest.mark.skipif(not compat._NATIVE_AGENT, reason="Requires AstrBot 4.30+")
def test_create_agent_event_missing_platform(mock_context: MagicMock) -> None:
    mock_context.get_platform_inst.return_value = None

    with pytest.raises(ValueError, match="Platform adapter"):
        compat.create_agent_event(mock_context, TEST_SESSION, "decision prompt")
