from unittest.mock import AsyncMock, MagicMock

import pytest

from ..src import agent_runtime

TEST_SESSION = "platform:FriendMessage:user123"


@pytest.mark.asyncio
async def test_build_main_agent_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = object()
    builder = AsyncMock(return_value=expected)
    monkeypatch.setattr(agent_runtime, "_build_main_agent", builder)
    event = MagicMock()
    context = MagicMock()
    config = MagicMock()

    result = await agent_runtime.build_main_agent(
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


def test_create_agent_event(mock_context: MagicMock) -> None:
    event = agent_runtime.create_agent_event(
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


def test_create_agent_event_admin_role(mock_context: MagicMock) -> None:
    event = agent_runtime.create_agent_event(
        mock_context,
        TEST_SESSION,
        "decision prompt",
        role="admin",
    )

    assert event.role == "admin"


def test_create_agent_event_missing_platform(mock_context: MagicMock) -> None:
    mock_context.get_platform_inst.return_value = None

    with pytest.raises(ValueError, match="Platform adapter"):
        agent_runtime.create_agent_event(mock_context, TEST_SESSION, "decision prompt")
