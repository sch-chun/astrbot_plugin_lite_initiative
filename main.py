"""
Lite Initiative - AI 驱动的智能主动闲聊插件
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Optional, AsyncGenerator

from astrbot.api import logger
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star
from astrbot.api.provider import LLMResponse

from .src.time_utils import (
    _get_datetime_from_timestamp,
    _get_now_tz,
    _is_in_sleep_hours,
    _format_time_delta,
)
from .src.data_types import Trigger, SessionState
from .src.config import ConfigReader
from .src.storage import Storage
from .src.compat import HAS_NATIVE_CONVERSATION_PERSISTENCE
from .src.decision import run_ai_decision, run_trigger, save_proactive_history


class LiteInitiativePlugin(Star):
    def __init__(self, context: Context, config: Any) -> None:
        super().__init__(context)
        self._config = ConfigReader(config)
        self._lock = asyncio.Lock()
        self._triggers: dict[str, Trigger] = {}
        self._sessions: dict[str, SessionState] = {}
        self._last_user_msg: dict[str, float] = {}
        self._scheduler_task: Optional[asyncio.Task] = None
        self._firing_ids: set = set()
        self._stopped: bool = False
        self._last_daily_minute: str = ""

        # 初始化存储
        self._storage = self._init_storage()
        self._load_all()

    def _init_storage(self) -> Storage:
        try:
            from astrbot.api.star import StarTools
            base = StarTools.get_data_dir() / "astrbot_plugin_lite_initiative"
        except Exception:
            import os
            base = os.path.join(os.getcwd(), "data", "plugin_data", "astrbot_plugin_lite_initiative")
        return Storage(str(base))

    def _load_all(self) -> None:
        self._triggers = self._storage.load_triggers()
        self._sessions, self._last_user_msg = self._storage.load_states()

        # 启动时按会话分别修剪
        self._enforce_max_triggers()

    async def initialize(self) -> None:

        # 注册 LLM 工具（类方式）
        from .src import tools

        # 设置模块级插件引用（便于辅助函数使用）
        tools._plugin = self
        
        # 创建工具实例，传入 self 以便工具内调用插件方法
        list_tool = tools.ListTriggersTool(plugin=self)
        create_tool = tools.CreateTriggerTool(plugin=self)
        delete_tool = tools.DeleteTriggerTool(plugin=self)
        update_tool = tools.UpdateTriggerTool(plugin=self)
        
        # 注册到 AstrBot
        self.context.add_llm_tools(list_tool, create_tool, delete_tool, update_tool)
        
        logger.info("[LiteInitiative] LLM 工具注册成功（类方式）")
        
        # 启动调度器
        self._scheduler_task = asyncio.create_task(self._scheduler_loop())
        logger.info("[LiteInitiative] 插件已激活，调度器已启动")

    async def terminate(self) -> None:
        self._stopped = True
        if self._scheduler_task:
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
        decision_tasks = []
        for s in self._sessions.values():
            if s.timeout_task:
                s.timeout_task.cancel()
                s.timeout_task = None
            if s.decision_task:
                if not s.decision_task.done():
                    s.decision_task.cancel()
                    decision_tasks.append(s.decision_task)
                s.decision_task = None
                s.decision_in_progress = False
        if decision_tasks:
            await asyncio.gather(*decision_tasks, return_exceptions=True)
        self._storage.save_triggers(self._triggers)
        self._storage.save_states(self._sessions, self._last_user_msg)
        logger.info("[LiteInitiative] 插件已停用")

    # ─────────────────────── 触发器管理 ───────────────────────

    def _enforce_max_triggers(self) -> None:
        """按每个会话分别限制触发器数量，超出时删除最早创建的。"""
        max_n = self._config.get_max_triggers()
        
        # 按 session 分组
        sessions = {}
        for t in self._triggers.values():
            sessions.setdefault(t.session, []).append(t)
        
        to_delete = []
        for session, triggers in sessions.items():
            if len(triggers) <= max_n:
                continue
            
            # 按创建时间排序，保留最新的 max_n 个
            sorted_t = sorted(triggers, key=lambda t: t.created_at)
            for t in sorted_t[:len(triggers) - max_n]:
                to_delete.append(t.trigger_id)
        
        for tid in to_delete:
            del self._triggers[tid]
    
        if to_delete:
            self._storage.save_triggers(self._triggers)

    def _get_or_create_session(self, umo: str) -> SessionState:
        if umo not in self._sessions:
            self._sessions[umo] = SessionState()
        return self._sessions[umo]

    # ─────────────────────── 消息事件 ───────────────────────

    @filter.on_llm_response()
    async def _on_llm_response(self, event: AstrMessageEvent, _response: Optional[LLMResponse] = None) -> None:
        """AI 回复后启动超时计时"""
        if event.get_extra("lite_initiative_proactive") or event.get_extra("lite_initiative_decision"):
            return
        umo = event.unified_msg_origin
        if not self._is_user_whitelisted(umo):
            return
        
        async with self._lock:
            s = self._get_or_create_session(umo)
            s.last_ai_reply_unix = time.time()
            if s.timeout_task:
                s.timeout_task.cancel()
                s.timeout_task = None
            timeout_sec = self._config.get_decision_timeout()
            s.timeout_task = asyncio.create_task(self._timeout_decision(umo, timeout_sec))
            logger.debug(f"[LiteInitiative] 超时计时启动: {umo}, {timeout_sec}s")

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def _on_user_message(self, event: AstrMessageEvent) -> None:
        """用户发消息：更新活跃时间，清空超时时间内所有触发器"""
        if not event.message_obj.message and not event.message_str:
            logger.debug(f"[LiteInitiative] 忽略空消息事件：{event.unified_msg_origin}")
            return

        umo = event.unified_msg_origin

        # 白名单检查
        if not self._is_user_whitelisted(umo):
            return
        
        async with self._lock:
            self._last_user_msg[umo] = time.time()
            s = self._get_or_create_session(umo)
            s.last_user_msg_unix = time.time()

            # 取消超时计时
            if s.timeout_task:
                s.timeout_task.cancel()
                s.timeout_task = None
                logger.debug(f"[LiteInitiative] 用户发消息，取消超时: {umo}")

            # 用户发消息时只中断本会话的决策任务，不影响调度器或其他 Agent
            decision_task = s.decision_task
            if decision_task is not None:
                if not decision_task.done() and decision_task is not asyncio.current_task():
                    decision_task.cancel()
                    logger.debug(f"[LiteInitiative] 用户发消息，中断决策: {umo}")
                s.decision_task = None
                s.decision_in_progress = False
            elif s.decision_in_progress:
                s.decision_in_progress = False

            # 只清空本会话中即将触发（在超时时间内）的触发器
            timeout_sec = self._config.get_decision_timeout()
            now_ts = time.time()
            cutoff = now_ts + timeout_sec
            to_remove = [
                tid for tid, t in self._triggers.items()
                if t.session == umo and t.fire_at_unix <= cutoff
            ]
            for tid in to_remove:
                del self._triggers[tid]
                logger.debug(f"[LiteInitiative] 清空即将触发的触发器: {tid}")
                
            if to_remove:
                self._storage.save_triggers(self._triggers)

    # ——————————————————————— 决策方法 ———————————————————————

    async def _start_decision(
        self, umo: str, is_daily: bool = False
    ) -> asyncio.Task[None] | None:
        """启动独立决策任务，避免中断决策时影响调度器。"""
        if not self._is_user_whitelisted(umo):
            return None

        async with self._lock:
            s = self._get_or_create_session(umo)
            if s.decision_task is not None and not s.decision_task.done():
                return s.decision_task
            s.decision_in_progress = True
            s.decision_task = asyncio.create_task(
                self._perform_decision(umo, is_daily=is_daily)
            )
            return s.decision_task

    async def _perform_decision(self, umo: str, is_daily: bool = False) -> None:
        """在独立任务中执行决策核心逻辑。"""
        current_task = asyncio.current_task()
        async with self._lock:
            s = self._get_or_create_session(umo)
            if s.decision_task is not current_task:
                return

        try:
            now_ts = time.time()

            # 计算沉默时间
            last_active = max(s.last_user_msg_unix or 0, s.last_ai_reply_unix or 0)
            silence_sec = now_ts - last_active

            # 对于每日分析，额外检查用户活跃阈值（仅当 is_daily=True 时）
            if is_daily:
                inactive_h = self._config.get_inactive_threshold_hours()
                if inactive_h > 0 and silence_sec >= inactive_h * 3600:
                    return

            logger.info(f"[LiteInitiative] 执行决策({umo}), 沉默 {_format_time_delta(silence_sec)}, 类型={'每日' if is_daily else '超时'}")

            trigger_list = self._list_for_session(umo)
            prompt = self._config.get_daily_analysis_prompt() if is_daily else self._config.get_decision_prompt()

            await run_ai_decision(
                context=self.context,
                config_reader=self._config,
                umo=umo,
                trigger_list=trigger_list,
                decision_prompt=prompt
            )
        except asyncio.CancelledError:
            logger.info(f"[LiteInitiative] 决策已中断({umo})")
            raise
        except Exception as e:
            logger.error(f"[LiteInitiative] 决策失败({umo}): {e}", exc_info=True)
        finally:
            async with self._lock:
                if s.decision_task is current_task:
                    s.decision_task = None
                    s.decision_in_progress = False

    # ─────────────────────── 超时决策 ───────────────────────

    async def _timeout_decision(self, umo: str, timeout_sec: int) -> None:
        """超时后执行决策"""
        if not self._is_user_whitelisted(umo):
            return
        
        try:
            await asyncio.sleep(timeout_sec)
        except asyncio.CancelledError:
            return
        
        prob = self._config.get_decision_trigger_probability()
        if prob < 100:
            import random
            roll = random.uniform(0, 100)
            if roll > prob:
                logger.info(f"[LiteInitiative] 超时决策跳过({umo}), 概率={prob}%, 会话={umo}")
                return

        async with self._lock:
            s = self._sessions.get(umo)
            if not s:
                return
            
            # 检查用户是否在超时期间发过消息
            if s.last_user_msg_unix > s.last_ai_reply_unix:
                return
            if s.decision_in_progress:
                return
            
        # 调用核心方法（is_daily=False）
        await self._start_decision(umo, is_daily=False)

    # ─────────────────────── 每日分析 ───────────────────────

    async def _daily_analysis_check(self) -> None:
        now = _get_now_tz(self._config.get_tz())
        times = self._config.get_daily_analysis_times()
        if not times or (now.hour, now.minute) not in times:
            return

        minute_key = now.strftime("%Y%m%d%H%M")
        if self._last_daily_minute == minute_key:
            return
        self._last_daily_minute = minute_key

        # 获取所有活跃会话（已过滤白名单）
        now_ts = time.time()
        inactive_h = self._config.get_inactive_threshold_hours()
        targets = [
            umo for umo, last in self._last_user_msg.items()
            if inactive_h <= 0 or (now_ts - last) < inactive_h * 3600
        ]
        targets = [umo for umo in targets if self._is_user_whitelisted(umo)]
        if not targets:
            return

        logger.info(f"[LiteInitiative] 每日分析: {len(targets)} 个会话")
        for umo in targets:
            task = await self._start_decision(umo, is_daily=True)
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)

    def _list_for_session(self, session: str = "") -> list:
        tlist = []
        for t in self._triggers.values():
            if not session or t.session == session:
                tlist.append(t.to_dict())
        tlist.sort(key=lambda x: x.get("fire_at_unix", 0))
        return tlist

    # ─────────────────────── 调度器 ───────────────────────

    async def _scheduler_loop(self) -> None:
        try:
            while not self._stopped:
                await asyncio.sleep(30)
                if self._stopped:
                    break
                await self._tick()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[LiteInitiative] Scheduler error: {e}")
        finally:
            logger.info("[LiteInitiative] Scheduler stopped.")

    async def _tick(self) -> None:
        now_ts = time.time()
        try:
            await self._daily_analysis_check()
        except Exception as e:
            logger.error(f"[LiteInitiative] 每日分析检查失败: {e}")

        async with self._lock:
            for t in list(self._triggers.values()):
                if now_ts >= t.fire_at_unix and t.trigger_id not in self._firing_ids:
                    logger.info(f"[LiteInitiative] 触发器到期: {t.trigger_id}")
                    asyncio.create_task(self._execute_trigger(t))

            # 清理过期超过 24h 的触发器
            expired = [tid for tid, t in self._triggers.items() if t.fire_at_unix < now_ts - 86400]
            for tid in expired:
                del self._triggers[tid]
            if expired:
                self._storage.save_triggers(self._triggers)

    async def _execute_trigger(self, trigger: Trigger) -> None:
        if trigger.trigger_id in self._firing_ids:
            return
        self._firing_ids.add(trigger.trigger_id)
        try:
            umo = trigger.session or ""
            tz = self._config.get_tz()
            sleep_hours = self._config.get_sleep_hours()
            scheduled_dt = _get_datetime_from_timestamp(trigger.fire_at_unix, tz)
            now = _get_now_tz(tz)
            if _is_in_sleep_hours(now, sleep_hours) or _is_in_sleep_hours(
                scheduled_dt, sleep_hours
            ):
                logger.info(
                    f"[LiteInitiative] 触发器处于睡眠时段，取消执行: {trigger.trigger_id}"
                )
                return
            if not self._is_user_whitelisted(umo):

                # 非白名单用户，直接删除触发器并返回
                async with self._lock:
                    if trigger.trigger_id in self._triggers:
                        del self._triggers[trigger.trigger_id]
                        self._storage.save_triggers(self._triggers)
                return
            response_text, sent = await run_trigger(self.context, self._config, trigger)
            if sent and response_text:
                if not HAS_NATIVE_CONVERSATION_PERSISTENCE:
                    await save_proactive_history(self.context, umo, response_text)
                logger.info(f"[LiteInitiative] 触发器回复已发送: {trigger.trigger_id}")
        except Exception as e:
            logger.error(f"[LiteInitiative] 触发器执行失败({trigger.trigger_id}): {e}", exc_info=True)
        finally:
            self._firing_ids.discard(trigger.trigger_id)
            async with self._lock:
                if trigger.trigger_id in self._triggers:
                    del self._triggers[trigger.trigger_id]
                    self._storage.save_triggers(self._triggers)

    # ─────────────────────── 用户指令 ───────────────────────

    @filter.command("li_help")
    async def _cmd_help(self, event: AstrMessageEvent) -> AsyncGenerator:
        """查看 LiteInitiative 插件帮助"""
        yield event.plain_result(
            "LiteInitiative 插件使用指南：\n\n"
            "核心功能：\n"
            "• 超时决策：AI 回复后等待，用户不回复则 AI 判断是否主动聊天\n"
            "• 每日分析：定时分析历史对话，决定是否主动发起\n"
            "• 触发器队列：AI 用函数工具增删改查\n"
            "• 睡眠保护：触发器不会在睡眠时段触发\n"
            "• 用户消息清空：用户发消息会清空所有触发器\n\n"
            "命令：/li_help /li_list /li_status /li_clear\n\n"
            "注意：非闲聊的定时任务请用平台的 future_task 工具！"
        )

    @filter.command("li_list")
    async def _cmd_list(self, event: AstrMessageEvent) -> AsyncGenerator:
        """列出当前所有触发器"""
        tlist = self._list_for_session(event.unified_msg_origin)
        if not tlist:
            yield event.plain_result("当前没有触发器。")
            return
        tz = self._config.get_tz()
        lines = [f"当前共有 {len(tlist)} 个触发器："]
        for i, t in enumerate(tlist, 1):
            fire_dt = _get_datetime_from_timestamp(t["fire_at_unix"], tz)
            fire_str = fire_dt.strftime("%Y-%m-%d %H:%M:%S")
            extra_preview = (t.get("extra_prompt") or "无")[:40]
            lines.append(f"{i}. [{t['trigger_id']}] 触发={fire_str} | {extra_preview}……")
        yield event.plain_result("\n".join(lines))

    @filter.command("li_clear")
    async def _cmd_clear(self, event: AstrMessageEvent) -> AsyncGenerator:
        """清空所有触发器（需管理员）"""
        if event.role != "admin":
            yield event.plain_result("❌ 只有管理员可以使用此命令。")
            return
        async with self._lock:
            count = len(self._triggers)
            self._triggers.clear()
            self._storage.save_triggers(self._triggers)
        yield event.plain_result(f"✅ 已清空 {count} 个触发器。")

    @filter.command("li_status")
    async def _cmd_status(self, event: AstrMessageEvent) -> AsyncGenerator:
        """查看插件状态"""
        umo = event.unified_msg_origin
        last_user = self._last_user_msg.get(umo, 0)
        yield event.plain_result(
            f"LiteInitiative 状态：\n"
            f"总触发器：{len(self._triggers)}\n"
            f"本会话触发器：{len(self._list_for_session(umo))}\n"
            f"最后用户消息：{_get_datetime_from_timestamp(last_user, self._config.get_tz()).strftime('%Y-%m-%d %H:%M:%S') if last_user else '无'}\n"
            f"睡眠时段：{self._config.get_sleep_hours()}\n"
            f"时区：{self._config.get_tz()}\n"
            f"最大触发器：{self._config.get_max_triggers()}\n"
            f"超时等待：{self._config.get_decision_timeout()}s\n"
            f"每日分析：{', '.join(f'{h}:{m:02d}' for h, m in self._config.get_daily_analysis_times())}\n"
        )

    def _is_user_whitelisted(self, umo: str) -> bool:
        """检查 unified_msg_origin 是否在白名单内"""
        whitelist = self._config.get_whitelist()
        if not whitelist:
            return True
        try:

            # unified_msg_origin 格式: platform_id:message_type:session_id
            parts = umo.split(":", 2)
            if len(parts) == 3:
                user_id = parts[2]  # 对于私聊，即 QQ 号
                return user_id in whitelist
        except Exception:
            pass
        return False
    
    @filter.command("li_debug_timeout")
    async def _cmd_debug_timeout(self, event: AstrMessageEvent) -> AsyncGenerator:
        """手动触发超时决策（调试用）"""
        umo = event.unified_msg_origin
        if not self._is_user_whitelisted(umo):
            yield event.plain_result("❌ 您不在白名单中。")
            return
        
        # 直接调用核心方法（不等待）
        await self._start_decision(umo, is_daily=False)
        yield event.plain_result("✅ 已手动触发超时决策，请查看日志。")

    @filter.command("li_debug_daily")
    async def _cmd_debug_daily(self, event: AstrMessageEvent) -> AsyncGenerator:
        """手动触发每日分析（调试用）"""
        umo = event.unified_msg_origin
        if not self._is_user_whitelisted(umo):
            yield event.plain_result("❌ 您不在白名单中。")
            return
        
        # 直接调用核心方法（强制每日分析）
        await self._start_decision(umo, is_daily=True)
        yield event.plain_result("✅ 已手动触发每日分析，请查看日志。")
        