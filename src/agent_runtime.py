"""AstrBot 4.30 主 Agent 运行时适配。

主动消息通过 ``AgentWakeupEvent`` 进入主 Agent，构建时统一补齐 ``req=None``。
仅支持 AstrBot >= 4.30。
"""

from __future__ import annotations

from typing import Any

from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context
from astrbot.core.astr_agent_runtime.main_agent.builder import (
    build_main_agent as _build_main_agent,
)
from astrbot.core.astr_agent_runtime.main_agent.config import MainAgentBuildConfig
from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.provider.provider import Provider

__all__ = ["MainAgentBuildConfig", "build_main_agent", "create_agent_event"]


def create_agent_event(
    context: Context,
    umo: str,
    prompt: str,
    *,
    role: str = "member",
    extras: dict[str, Any] | None = None,
) -> AstrMessageEvent:
    """Create a session-bound wakeup event for a proactive message."""
    session = MessageSession.from_str(umo)
    platform = context.get_platform_inst(session.platform_id)
    if platform is None:
        raise ValueError(
            f"Platform adapter {session.platform_id!r} not found for wakeup UMO {umo!r}."
        )
    event = AgentWakeupEvent(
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


async def build_main_agent(
    *,
    event: AstrMessageEvent,
    plugin_context: Context,
    config: MainAgentBuildConfig,
    provider: Provider | None = None,
):
    """Build and initialize a main agent for the given wakeup event."""
    return await _build_main_agent(
        event=event,
        plugin_context=plugin_context,
        config=config,
        provider=provider,
        req=None,
    )
