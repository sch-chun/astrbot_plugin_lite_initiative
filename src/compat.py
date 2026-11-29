from __future__ import annotations

from typing import Any

from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.provider.provider import Provider

# AstrBot 4.30 moved the main-agent builder and replaced CronMessageEvent.
try:
    from astrbot.core.astr_agent_runtime.main_agent.builder import (
        build_main_agent as _build_main_agent,
    )
    from astrbot.core.astr_agent_runtime.main_agent.config import MainAgentBuildConfig
    from astrbot.core.platform.agent_wakeup_event import (
        AgentWakeupEvent as _AgentWakeupEvent,
    )
except ImportError:
    from astrbot.core.astr_main_agent import (
        MainAgentBuildConfig,
    )
    from astrbot.core.astr_main_agent import (
        build_main_agent as _build_main_agent,
    )
    from astrbot.core.cron.events import CronMessageEvent as _CronMessageEvent

    _NATIVE_AGENT = False
else:
    _NATIVE_AGENT = True

# AstrBot 4.30 persists runner messages through ConversationEventWriter.
HAS_NATIVE_CONVERSATION_PERSISTENCE = _NATIVE_AGENT


def create_agent_event(
    context: Context,
    umo: str,
    prompt: str,
    *,
    role: str = "member",
    extras: dict[str, Any] | None = None,
) -> AstrMessageEvent:
    """Create a session-bound agent event for the installed AstrBot version."""
    session = MessageSession.from_str(umo)
    if _NATIVE_AGENT:
        platform = context.get_platform_inst(session.platform_id)
        if platform is None:
            raise ValueError(
                f"Platform adapter {session.platform_id!r} not found for wakeup UMO {umo!r}."
            )
        event = _AgentWakeupEvent(
            context=context,
            session=session,
            platform_meta=platform.meta(),
            prompt=prompt,
            source="plugin",
            source_id="astrbot_plugin_lite_initiative",
            role=role,
        )
        for key, value in (extras or {}).items():
            event.set_extra(key, value)
        return event

    event = _CronMessageEvent(
        context=context,
        session=session,
        message=prompt,
        sender_id=session.session_id,
        sender_name=session.session_id,
        extras=extras,
    )
    event.role = role
    return event


async def build_main_agent(
    *,
    event: AstrMessageEvent,
    plugin_context: Context,
    config: MainAgentBuildConfig,
    provider: Provider | None = None,
):
    """Build and initialize a main agent with version-compatible arguments."""
    kwargs = {
        "event": event,
        "plugin_context": plugin_context,
        "config": config,
        "provider": provider,
        "req": None,
    }
    if not _NATIVE_AGENT:
        kwargs["apply_reset"] = True
    return await _build_main_agent(**kwargs)
