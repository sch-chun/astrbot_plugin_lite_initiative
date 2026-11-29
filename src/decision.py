"""
LiteInitiative - AI 决策与执行模块
"""

from __future__ import annotations

import asyncio
import json

from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.api.star import Context
from astrbot.core.agent.tool import ToolSet
from astrbot.core.provider.provider import Provider

from .compat import MainAgentBuildConfig, build_main_agent, create_agent_event
from .config import ConfigReader
from .data_types import Trigger
from .time_utils import _get_now_tz

DECISION_TOOL_NAMES = (
    "list_triggers",
    "create_trigger",
    "update_trigger",
    "delete_trigger",
    "future_task",
)


def build_agent_config(
    context, umo: str, *, for_decision: bool = False
) -> MainAgentBuildConfig | None:
    """构建 MainAgentBuildConfig，返回 MainAgentBuildConfig 实例或 None"""
    try:
        astr_conf = context.get_config(umo=umo)
        provider_settings = dict(
            astr_conf.get("provider_settings", {}) if astr_conf else {}
        )
        if for_decision:
            provider_settings["web_search"] = False
            provider_settings["computer_use_runtime"] = "none"
        model_settings = (
            astr_conf.get("agent", {}).get("config", {}).get("model", {})
            if astr_conf
            else {}
        )
        fallback_provider_ids = model_settings.get("fallback_provider_ids", [])
        if not isinstance(fallback_provider_ids, list):
            fallback_provider_ids = []
        config_fields = getattr(MainAgentBuildConfig, "__dataclass_fields__", {})
        config_kwargs = {
            "tool_call_timeout": provider_settings.get("tool_call_timeout", 120),
            "tool_schema_mode": "full",
            "streaming_response": False,
            "sanitize_context_by_modalities": provider_settings.get(
                "sanitize_context_by_modalities", False
            ),
            "context_limit_reached_strategy": provider_settings.get(
                "context_limit_reached_strategy", "truncate_by_turns"
            ),
            "llm_compress_instruction": provider_settings.get(
                "llm_compress_instruction", ""
            ),
            "llm_compress_provider_id": provider_settings.get(
                "llm_compress_provider_id", ""
            ),
            "max_context_length": provider_settings.get("max_context_length", -1),
            "dequeue_context_length": provider_settings.get(
                "dequeue_context_length", 1
            ),
            "llm_safety_mode": False,
            "safety_mode_strategy": provider_settings.get(
                "safety_mode_strategy", "system_prompt"
            ),
            "computer_use_runtime": provider_settings.get(
                "computer_use_runtime", "local"
            ),
            "sandbox_cfg": provider_settings.get("sandbox", {}),
            "provider_settings": provider_settings,
            "fallback_provider_ids": list(fallback_provider_ids),
            "request_max_retries": model_settings.get("request_max_retries", 5),
            "timezone": astr_conf.get("timezone") if astr_conf else None,
            "max_quoted_fallback_images": provider_settings.get(
                "max_quoted_fallback_images", 20
            ),
        }
        if for_decision:
            config_kwargs.update(
                {
                    "computer_use_runtime": "none",
                    "add_cron_tools": True,
                }
            )
        if "llm_compress_keep_recent_ratio" in config_fields:
            config_kwargs["llm_compress_keep_recent_ratio"] = provider_settings.get(
                "llm_compress_keep_recent_ratio", 0.15
            )
        elif "llm_compress_keep_recent" in config_fields:
            config_kwargs["llm_compress_keep_recent"] = provider_settings.get(
                "llm_compress_keep_recent", 4
            )

        # 只传入 config_fields 中存在的键
        filtered_kwargs = {k: v for k, v in config_kwargs.items() if k in config_fields}
        return MainAgentBuildConfig(**filtered_kwargs)
    except Exception as e:
        logger.error(f"[LiteInitiative] 构建 AgentConfig 失败: {e}")
        return None


def restrict_decision_tools(result) -> bool:
    request = getattr(result, "provider_request", None)
    if request is None:
        runner = getattr(result, "agent_runner", None)
        request = getattr(runner, "req", None)
    tool_set = getattr(request, "func_tool", None)
    if not isinstance(tool_set, ToolSet):
        logger.error("[LiteInitiative] 决策 Agent 未返回有效工具集，停止决策")
        return False

    available = {
        tool.name: tool for tool in tool_set.tools if getattr(tool, "active", True)
    }
    missing = [name for name in DECISION_TOOL_NAMES if name not in available]
    if missing:
        logger.error(
            "[LiteInitiative] 决策 Agent 缺少必需工具，停止决策: %s",
            ", ".join(missing),
        )
        return False

    request.func_tool = ToolSet(tools=[available[name] for name in DECISION_TOOL_NAMES])
    return True


async def run_ai_decision(
    context: Context,
    config_reader: ConfigReader,
    umo: str,
    trigger_list: list,
    decision_prompt: str,
) -> bool:
    """运行 AI 决策，返回是否成功"""
    if umo.count(":") < 2:
        logger.error(f"[LiteInitiative] 无效的 UMO：{umo}，跳过决策")
        return False

    # 构建动态提示
    tz = config_reader.get_tz()
    now = _get_now_tz(tz)
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")

    # 构建日期和节假日信息
    date_tip = ""
    tz = config_reader.get_tz()
    now = _get_now_tz(tz)
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    date_tip = f"当前时间: {now_str}\n时区: {tz or '系统默认'}\n会话 ID: {umo}\n"

    holiday_tip = ""
    if config_reader.get_inject_date_tip():
        # 尝试注入节假日信息
        try:
            import chinese_calendar as cc

            date = now.date()
            if cc.is_holiday(date):
                holiday_name = cc.get_holiday_detail(date)[0]
                holiday_tip = f"📅 今日是 {holiday_name}。\n"
            elif cc.is_workday(date):
                holiday_tip = "📅 今日是工作日。\n"
            else:
                holiday_tip = "📅 今日是非工作日。\n"
        except ImportError:
            logger.warning(
                "[LiteInitiative] 未安装 chinese_calendar，无法注入节假日信息"
            )
            pass

    # 最小延迟提示（强制限制）
    min_delay = config_reader.get_min_trigger_delay()
    delay_tip = ""
    if min_delay > 0:
        delay_tip = (
            f"⚠️ 硬性限制：触发器必须至少延迟 {min_delay} 秒才能创建，"
            f"短时触发器将被拒绝。\n"
        )

    full_prompt = (
        f"{date_tip}\n"
        f"{holiday_tip}\n"
        f"当前触发器队列：\n"
        f"{json.dumps(trigger_list, ensure_ascii=False, indent=2) if trigger_list else '(无)'}\n\n"
        f"{decision_prompt}\n\n"
        f"要求：\n"
        f"1. 如果需要主动说话，请使用 create_trigger 创建触发器。\n"
        f"   fire_at_str 使用自然语言时间，例如：'21:30:00'（今天21:30，若已过则次日）、'After 1 hour 30 minutes'（1小时30分钟后）、'After 01:30:00'（1小时30分钟后）。\n"
        f"   extra_prompt 请写明说什么内容、怎么称呼用户、语气风格、有没有需要完成的任务，会不会需要使用以及使用哪些 Agent 能力等。\n"
        f"2. 如果认为不需要主动说话，或者觉得触发器过多/时间冲突，请使用 delete_trigger 或 update_trigger 管理。\n"
        f"3. 睡眠时段 {config_reader.get_sleep_hours()} 内禁止创建触发器，create_trigger 将拒绝创建。\n"
        f"4. 对于非闲聊性质的定时任务（如闹钟、提醒、定时报告），请使用 future_task 函数工具（平台内置），不要用本插件的触发器。"
        f"future_task 创建的定时任务不会被用户消息清空。\n"
        f"5. 本次运行只用于决策和安排，不直接执行其他任务；只能使用未来任务和触发器管理工具。\n"
        f"{delay_tip}"
    )

    try:
        agent_event = create_agent_event(
            context,
            umo,
            full_prompt,
            extras={"lite_initiative_decision": True},
        )

        config = build_agent_config(context, umo, for_decision=True)
        if not config:
            return False

        # 获取决策专用 provider（如有）
        decision_provider_id = config_reader.get_decision_provider()
        provider = None
        if decision_provider_id:
            try:
                p = await context.provider_manager.get_provider_by_id(
                    decision_provider_id
                )
                if isinstance(p, Provider):
                    provider = p
                else:
                    logger.info(
                        f"[LiteInitiative] 提供商 '{decision_provider_id}' 不是聊天提供商，将使用默认模型。"
                    )
            except Exception as e:
                logger.warning(f"[LiteInitiative] 获取提供商失败: {e}，使用默认模型。")

        if provider is not None:
            try:
                main_provider = await context.get_using_provider_async(umo=umo)
            except Exception as e:
                logger.warning(f"[LiteInitiative] 获取主聊天模型失败: {e}")
                main_provider = None

            main_provider_id = (
                str(main_provider.provider_config.get("id", ""))
                if isinstance(main_provider, Provider)
                else ""
            )
            decision_provider_id = str(provider.provider_config.get("id", ""))
            fallback_ids = [main_provider_id] if main_provider_id else []
            fallback_ids.extend(config.fallback_provider_ids)
            config.fallback_provider_ids = list(
                dict.fromkeys(
                    provider_id
                    for provider_id in fallback_ids
                    if provider_id and provider_id != decision_provider_id
                )
            )

        result = await build_main_agent(
            event=agent_event,
            plugin_context=context,
            config=config,
            provider=provider,
        )

        if not result or not result.agent_runner:
            return False
        if not restrict_decision_tools(result):
            return False

        runner = result.agent_runner
        async for _ in runner.step_until_done(30):
            pass

        llm_resp = runner.get_final_llm_resp()
        if llm_resp and llm_resp.completion_text:
            logger.info(
                f"[LiteInitiative] AI 决策完成({umo}): {llm_resp.completion_text[:80]}..."
            )
            return True
        return False
    except asyncio.CancelledError:
        logger.info(f"[LiteInitiative] AI 决策任务已取消({umo})")
        raise
    except Exception as e:
        logger.error(f"[LiteInitiative] AI 决策失败({umo}): {e}", exc_info=True)
        return False


async def run_trigger(
    context, config_reader, trigger: Trigger
) -> tuple[str | None, bool]:
    """执行触发器，返回 (回复文本, 是否发送成功)"""
    return await run_trigger_agent(context, trigger)


async def run_trigger_agent(context, trigger: Trigger) -> tuple[str | None, bool]:
    """使用 Agent 能力执行触发器"""
    try:
        umo = trigger.session or ""
        prompt = trigger.extra_prompt or "你决定主动和用户聊聊天吧，自然一点。"
        agent_event = create_agent_event(
            context,
            umo,
            prompt,
            extras={
                "lite_initiative_proactive": True,
                "trigger_id": trigger.trigger_id,
            },
        )

        cfg = context.get_config(umo=umo)
        trigger_owner = trigger.sender_id
        admin_ids = cfg.get("admin_id", [])
        if trigger_owner in admin_ids:
            agent_event.role = "admin"

        config = build_agent_config(context, umo)
        if not config:
            return None, False

        result = await build_main_agent(
            event=agent_event,
            plugin_context=context,
            config=config,
            provider=None,
        )

        if not result or not result.agent_runner:
            return None, False

        runner = result.agent_runner
        async for _ in runner.step_until_done(30):
            pass

        llm_resp = runner.get_final_llm_resp()
        if llm_resp and llm_resp.completion_text:
            text = llm_resp.completion_text.strip()
            chain = MessageChain().message(text)
            logger.info(f"[LiteInitiative] 准备发送主动消息到{umo}")
            await context.send_message(umo, chain)
            return text, True
        return None, False
    except Exception as e:
        logger.error(f"[LiteInitiative] Agent 执行失败: {e}", exc_info=True)
        return None, False


async def save_proactive_history(context, umo: str, response_text: str) -> None:
    """保存主动发言的历史记录"""
    try:
        conv_mgr = context.conversation_manager
        if not conv_mgr:
            return
        curr_cid = await conv_mgr.get_curr_conversation_id(umo)
        if not curr_cid:
            return
        conversation = await conv_mgr.get_conversation(umo, curr_cid)
        if not conversation:
            return

        # conversation.history 是 JSON 字符串
        history_str = conversation.history
        if history_str:
            history = json.loads(history_str)
        else:
            history = []

        # 追加主动发言记录（使用纯 dict，与 DB 格式一致）
        history.append(
            {
                "role": "user",
                "content": [{"type": "text", "text": "[Lite Initiative 主动]"}],
            }
        )
        history.append(
            {"role": "assistant", "content": [{"type": "text", "text": response_text}]}
        )

        # 保存回数据库
        await conv_mgr.update_conversation(umo, curr_cid, history=history)
    except Exception as e:
        logger.warning(f"[LiteInitiative] 保存历史失败: {e}")
