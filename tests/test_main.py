import asyncio
import time
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from ..main import LiteInitiativePlugin
from ..src.data_types import Trigger


TEST_SESSION = "platform:FriendMessage:user123"


@pytest.fixture
def plugin(mock_context: MagicMock, sample_config_dict: dict) -> LiteInitiativePlugin:
    with patch('astrbot_plugin_lite_initiative.main.Storage') as mock_storage:
        mock_storage_instance = MagicMock()
        mock_storage.return_value = mock_storage_instance
        mock_storage_instance.load_triggers.return_value = {}
        mock_storage_instance.load_states.return_value = ({}, {})
        plugin = LiteInitiativePlugin(mock_context, sample_config_dict)

        # 手动设置 _last_user_msg 以避免空
        plugin._last_user_msg = {}
        return plugin
    

def test_whitelist(plugin: LiteInitiativePlugin) -> None:

    # 无白名单，全部允许
    assert plugin._is_user_whitelisted("any") is True

    # 有白名单
    plugin._config.cfg["whitelist"] = ["123"]
    assert plugin._is_user_whitelisted("platform:FriendMessage:123") is True
    assert plugin._is_user_whitelisted("platform:FriendMessage:456") is False


def test_enforce_max_triggers(plugin: LiteInitiativePlugin) -> None:
    for i in range(10):
        t = Trigger(
            trigger_id=f"id{i}",
            session="sess1",
            created_at=time.time() - i * 10
        )
        plugin._triggers[f"id{i}"] = t
    plugin._config.cfg["max_triggers"] = 5
    plugin._enforce_max_triggers()
    assert len(plugin._triggers) == 5

    # 最早创建的5个应该被删除（id9~id5）
    remaining = list(plugin._triggers.keys())
    assert "id9" not in remaining
    assert "id5" not in remaining
    assert "id4" in remaining


def test_get_or_create_session(plugin: LiteInitiativePlugin) -> None:
    s = plugin._get_or_create_session("sess1")
    assert s is not None
    assert "sess1" in plugin._sessions


@pytest.mark.asyncio
async def test_on_user_message_clears_triggers(plugin: LiteInitiativePlugin, mock_event: MagicMock) -> None:

    # 设置超时窗口，构建一个即将触发和一个远期触发
    now = time.time()
    timeout = plugin._config.get_decision_timeout()
    t1 = Trigger(trigger_id="t1", session=mock_event.unified_msg_origin, fire_at_unix=now + 10)  # 即将触发
    t2 = Trigger(trigger_id="t2", session=mock_event.unified_msg_origin, fire_at_unix=now + timeout + 100)  # 远期
    plugin._triggers["t1"] = t1
    plugin._triggers["t2"] = t2

    await plugin._on_user_message(mock_event)

    # 应只清除 t1，保留 t2
    assert "t1" not in plugin._triggers
    assert "t2" in plugin._triggers


@pytest.mark.asyncio
async def test_on_user_message_cancels_timeout(plugin: LiteInitiativePlugin, mock_event: MagicMock) -> None:

    # 模拟超时任务
    s = plugin._get_or_create_session(mock_event.unified_msg_origin)
    mock_task = MagicMock()
    s.timeout_task = mock_task

    await plugin._on_user_message(mock_event)

    # 验证取消被调用
    mock_task.cancel.assert_called_once()

    # 验证 timeout_task 被清空
    assert s.timeout_task is None


@pytest.mark.asyncio
async def test_on_user_message_cancels_only_decision_task(
    plugin: LiteInitiativePlugin, mock_event: MagicMock
) -> None:
    started = asyncio.Event()
    other_started = asyncio.Event()
    cleaned_up = asyncio.Event()

    async def blocking_decision(umo: str, **kwargs) -> bool:
        (other_started if umo == "platform:FriendMessage:other" else started).set()
        try:
            await asyncio.Event().wait()
        finally:
            if umo == mock_event.unified_msg_origin:
                cleaned_up.set()

    umo = mock_event.unified_msg_origin
    with patch("astrbot_plugin_lite_initiative.main.run_ai_decision", side_effect=blocking_decision):
        decision_task = await plugin._start_decision(umo)
        await started.wait()
        other_task = await plugin._start_decision("platform:FriendMessage:other")
        await other_started.wait()
        assert decision_task is not None and other_task is not None
        timeout_task = asyncio.create_task(asyncio.Event().wait())
        state = plugin._get_or_create_session(umo)
        state.timeout_task = timeout_task
        caller_task = asyncio.current_task()

        await plugin._on_user_message(mock_event)
        await asyncio.gather(decision_task, return_exceptions=True)

    assert decision_task.cancelled()
    assert not other_task.done()
    other_task.cancel()
    await asyncio.gather(other_task, return_exceptions=True)
    assert timeout_task.cancelled()
    assert cleaned_up.is_set()
    assert caller_task is not None and not caller_task.cancelled()
    assert state.decision_task is None
    assert state.decision_in_progress is False


@pytest.mark.asyncio
async def test_start_decision_deduplicates_running_task(
    plugin: LiteInitiativePlugin,
) -> None:
    started = asyncio.Event()

    async def blocking_decision(**kwargs) -> bool:
        started.set()
        await asyncio.Event().wait()

    with patch("astrbot_plugin_lite_initiative.main.run_ai_decision", side_effect=blocking_decision):
        first_task = await plugin._start_decision(TEST_SESSION)
        await started.wait()
        second_task = await plugin._start_decision(TEST_SESSION, is_daily=True)
        assert second_task is first_task
        first_task.cancel()
        await asyncio.gather(first_task, return_exceptions=True)

    state = plugin._get_or_create_session(TEST_SESSION)
    assert state.decision_task is None
    assert state.decision_in_progress is False


@pytest.mark.asyncio
async def test_cancelled_decision_does_not_clear_replacement_task(
    plugin: LiteInitiativePlugin, mock_event: MagicMock
) -> None:
    old_started = asyncio.Event()
    new_started = asyncio.Event()
    calls = 0

    async def blocking_decision(**kwargs) -> bool:
        nonlocal calls
        calls += 1
        started = old_started if calls == 1 else new_started
        started.set()
        await asyncio.Event().wait()

    umo = mock_event.unified_msg_origin
    with patch("astrbot_plugin_lite_initiative.main.run_ai_decision", side_effect=blocking_decision):
        old_task = await plugin._start_decision(umo)
        await old_started.wait()
        await plugin._on_user_message(mock_event)
        new_task = await plugin._start_decision(umo)
        await new_started.wait()
        await asyncio.gather(old_task, return_exceptions=True)

        state = plugin._get_or_create_session(umo)
        assert state.decision_task is new_task
        assert state.decision_in_progress is True
        new_task.cancel()
        await asyncio.gather(new_task, return_exceptions=True)

    assert state.decision_task is None
    assert state.decision_in_progress is False


@pytest.mark.asyncio
async def test_terminate_cancels_and_waits_for_decision(
    plugin: LiteInitiativePlugin,
) -> None:
    started = asyncio.Event()
    cleaned_up = asyncio.Event()

    async def blocking_decision(**kwargs) -> bool:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned_up.set()

    with patch("astrbot_plugin_lite_initiative.main.run_ai_decision", side_effect=blocking_decision):
        decision_task = await plugin._start_decision(TEST_SESSION)
        await started.wait()
        timeout_task = asyncio.create_task(asyncio.Event().wait())
        scheduler_task = asyncio.create_task(asyncio.Event().wait())
        state = plugin._get_or_create_session(TEST_SESSION)
        state.timeout_task = timeout_task
        plugin._scheduler_task = scheduler_task

        await plugin.terminate()

    assert decision_task.cancelled()
    assert timeout_task.cancelled()
    assert scheduler_task.cancelled()
    assert cleaned_up.is_set()
    assert state.decision_task is None
    assert state.decision_in_progress is False
    plugin._storage.save_triggers.assert_called_once_with(plugin._triggers)
    plugin._storage.save_states.assert_called_once_with(
        plugin._sessions, plugin._last_user_msg
    )


@pytest.mark.asyncio
async def test_on_llm_response_starts_timeout(plugin: LiteInitiativePlugin, mock_event: MagicMock) -> None:
    def discard_task(coro):
        coro.close()
        return MagicMock()

    with patch('astrbot_plugin_lite_initiative.main.asyncio.create_task') as mock_create:
        mock_create.side_effect = discard_task
        await plugin._on_llm_response(mock_event, None)
        s = plugin._sessions[mock_event.unified_msg_origin]
        assert s.last_ai_reply_unix > 0
        mock_create.assert_called_once()


@pytest.mark.asyncio
async def test_timeout_decision_flow(plugin: LiteInitiativePlugin, mock_event: MagicMock) -> None:

    # 模拟超时到达，调用 _start_decision
    with patch.object(plugin, '_start_decision', new=AsyncMock()) as mock_start:
        s = plugin._get_or_create_session(mock_event.unified_msg_origin)
        s.last_ai_reply_unix = time.time()
        s.last_user_msg_unix = 0  # 确保用户未发言

        await plugin._timeout_decision(mock_event.unified_msg_origin, 0)
        mock_start.assert_awaited_once_with(mock_event.unified_msg_origin, is_daily=False)


@pytest.mark.asyncio
async def test_daily_analysis(plugin: LiteInitiativePlugin) -> None:
    with patch('astrbot_plugin_lite_initiative.main._get_now_tz') as mock_now:
        from datetime import datetime
        mock_now.return_value = datetime(2026, 1, 1, 7, 0, 0)
        plugin._last_user_msg["sess1"] = time.time()  # 活跃
        with patch.object(plugin, '_perform_decision', new=AsyncMock()) as mock_perform:
            await plugin._daily_analysis_check()
            mock_perform.assert_called_once_with("sess1", is_daily=True)


@pytest.mark.asyncio
async def test_scheduler_tick(plugin: LiteInitiativePlugin) -> None:

    # 简单测试调度循环，不实际运行
    plugin._stopped = True  # 避免循环

    # 测试 _tick 是否会触发触发器执行
    t = Trigger(trigger_id="t1", session="sess", fire_at_unix=time.time() - 10)
    plugin._triggers["t1"] = t
    with patch.object(plugin, '_execute_trigger', new=AsyncMock()) as mock_exec:
        await plugin._tick()
        mock_exec.assert_called_once_with(t)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("native_persistence", "should_save"),
    [(False, True), (True, False)],
)
async def test_execute_trigger_uses_version_appropriate_history_persistence(
    plugin: LiteInitiativePlugin,
    native_persistence: bool,
    should_save: bool,
) -> None:
    t = Trigger(trigger_id="t1", session="sess", extra_prompt="hello")
    plugin._firing_ids = set()
    with (
        patch(
            "astrbot_plugin_lite_initiative.main._get_now_tz",
            return_value=datetime(
                2026, 1, 1, 12, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")
            ),
        ),
        patch(
            "astrbot_plugin_lite_initiative.main.HAS_NATIVE_CONVERSATION_PERSISTENCE",
            native_persistence,
        ),
        patch(
            "astrbot_plugin_lite_initiative.main.run_trigger",
            return_value=("hello", True),
        ) as mock_run,
        patch(
            "astrbot_plugin_lite_initiative.main.save_proactive_history",
            new=AsyncMock(),
        ) as mock_save,
    ):
        await plugin._execute_trigger(t)

    mock_run.assert_called_once()
    if should_save:
        mock_save.assert_awaited_once_with(plugin.context, "sess", "hello")
    else:
        mock_save.assert_not_awaited()
    assert "t1" not in plugin._triggers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("now_value", "fire_value", "should_run"),
    [
        ("2026-01-01 08:00:00", "2026-01-01 02:00:00", False),
        ("2026-01-01 02:00:00", "2026-01-01 01:00:00", False),
        ("2026-01-01 07:00:00", "2026-01-01 07:00:00", True),
    ],
)
async def test_execute_trigger_respects_sleep_hours(
    plugin: LiteInitiativePlugin,
    now_value: str,
    fire_value: str,
    should_run: bool,
) -> None:
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime.strptime(now_value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
    fire_at = datetime.strptime(fire_value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
    trigger = Trigger(
        trigger_id="sleep_guard",
        session=TEST_SESSION,
        fire_at_unix=fire_at.timestamp(),
    )
    plugin._triggers[trigger.trigger_id] = trigger

    with (
        patch(
            "astrbot_plugin_lite_initiative.main._get_now_tz",
            return_value=now,
        ),
        patch(
            "astrbot_plugin_lite_initiative.main.run_trigger",
            return_value=("hello", True),
        ) as mock_run,
        patch(
            "astrbot_plugin_lite_initiative.main.save_proactive_history",
            new=AsyncMock(),
        ),
    ):
        await plugin._execute_trigger(trigger)

    if should_run:
        mock_run.assert_awaited_once_with(plugin.context, plugin._config, trigger)
    else:
        mock_run.assert_not_awaited()
    assert trigger.trigger_id not in plugin._triggers
    assert trigger.trigger_id not in plugin._firing_ids
