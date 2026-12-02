import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from astrbot.core.agent.tool import FunctionTool, ToolSet

from ..src.decision import (
    DECISION_TOOL_NAMES,
    build_agent_config,
    restrict_decision_tools,
    run_ai_decision,
    run_trigger,
    run_trigger_agent,
)
from ..src.data_types import Trigger
from ..src.config import ConfigReader

from typing import AsyncGenerator


TEST_SESSION = "platform:FriendMessage:user123"


def _tool(name: str) -> FunctionTool:
    return FunctionTool(
        name=name,
        description=name,
        parameters={"type": "object", "properties": {}},
    )


def _mock_agent_result(runner: MagicMock) -> MagicMock:
    request = MagicMock()
    request.func_tool = ToolSet(
        tools=[
            _tool(name)
            for name in (*DECISION_TOOL_NAMES, "send_message_to_user", "run_shell")
        ]
    )
    result = MagicMock()
    result.agent_runner = runner
    result.provider_request = request
    return result


def test_build_agent_config(mock_context: MagicMock) -> None:
    config = build_agent_config(mock_context, TEST_SESSION)
    assert config is not None
    # 模拟get_config异常
    mock_context.get_config = MagicMock(side_effect=Exception("fail"))
    config = build_agent_config(mock_context, TEST_SESSION)
    assert config is None


def test_build_agent_config_inherits_model_settings(mock_context: MagicMock) -> None:
    mock_context.get_config.return_value["agent"] = {
        "config": {
            "model": {
                "fallback_provider_ids": ["fallback_a", "fallback_b"],
                "request_max_retries": 7,
            }
        }
    }

    config = build_agent_config(mock_context, TEST_SESSION)

    assert config is not None
    assert config.fallback_provider_ids == ["fallback_a", "fallback_b"]
    assert config.request_max_retries == 7


def test_build_agent_config_limits_decision_capabilities(
    mock_context: MagicMock,
) -> None:
    provider_settings = mock_context.get_config.return_value["provider_settings"]
    provider_settings["web_search"] = True
    provider_settings["computer_use_runtime"] = "local"

    trigger_config = build_agent_config(mock_context, TEST_SESSION)
    decision_config = build_agent_config(mock_context, TEST_SESSION, for_decision=True)

    assert trigger_config is not None
    assert trigger_config.computer_use_runtime == "local"
    assert trigger_config.provider_settings["web_search"] is True
    assert decision_config is not None
    assert decision_config.computer_use_runtime == "none"
    assert decision_config.provider_settings["web_search"] is False
    assert decision_config.add_cron_tools is True
    if "enable_message_delivery" in decision_config.__dataclass_fields__:
        assert decision_config.enable_message_delivery is False
    assert provider_settings["computer_use_runtime"] == "local"
    assert provider_settings["web_search"] is True


def test_restrict_decision_tools_keeps_exact_whitelist() -> None:
    result = _mock_agent_result(MagicMock())
    expected = (
        "list_triggers",
        "create_trigger",
        "update_trigger",
        "delete_trigger",
        "future_task",
    )

    assert DECISION_TOOL_NAMES == expected
    assert restrict_decision_tools(result) is True
    assert tuple(tool.name for tool in result.provider_request.func_tool.tools) == expected
    assert result.provider_request.func_tool.get_tool("send_message_to_user") is None


def test_restrict_decision_tools_fails_when_required_tool_missing() -> None:
    result = _mock_agent_result(MagicMock())
    result.provider_request.func_tool.remove_tool("future_task")

    assert restrict_decision_tools(result) is False
    assert result.provider_request.func_tool.get_tool("run_shell") is not None


def test_restrict_decision_tools_fails_without_tool_set() -> None:
    runner = MagicMock()
    runner.req = None
    result = MagicMock(provider_request=None, agent_runner=runner)

    assert restrict_decision_tools(result) is False


@pytest.mark.asyncio
async def test_run_ai_decision_does_not_start_without_required_tool(
    mock_context: MagicMock, sample_config_dict: dict
) -> None:
    runner = AsyncMock()
    result = _mock_agent_result(runner)
    result.provider_request.func_tool.remove_tool("future_task")

    with patch(
        "astrbot_plugin_lite_initiative.src.decision.build_main_agent",
        return_value=result,
    ):
        completed = await run_ai_decision(
            context=mock_context,
            config_reader=ConfigReader(sample_config_dict),
            umo=TEST_SESSION,
            trigger_list=[],
            decision_prompt="prompt",
        )

    assert completed is False
    runner.step_until_done.assert_not_called()


@pytest.mark.asyncio
async def test_run_ai_decision(mock_context: MagicMock, sample_config_dict: dict) -> None:

    # 模拟 step_until_done 为异步生成器
    async def mock_step_until_done(timeout: int) -> AsyncGenerator:
        yield

    with patch('astrbot_plugin_lite_initiative.src.decision.build_main_agent') as mock_build:
        mock_runner = AsyncMock()
        mock_runner.step_until_done = mock_step_until_done
        mock_runner.get_final_llm_resp = MagicMock(return_value=MagicMock(completion_text="决策完成"))
        mock_build.return_value = _mock_agent_result(mock_runner)

        config_reader = ConfigReader(sample_config_dict)
        result = await run_ai_decision(
            context=mock_context,
            config_reader=config_reader,
            umo=TEST_SESSION,
            trigger_list=[],
            decision_prompt="prompt"
        )
        assert result is True

    # 测试 decision_provider 生效
    with patch('astrbot_plugin_lite_initiative.src.decision.build_main_agent') as mock_build:

        async def mock_step_until_done(timeout: int) -> AsyncGenerator:
            yield

        mock_runner = AsyncMock()
        mock_runner.step_until_done = mock_step_until_done
        mock_runner.get_final_llm_resp = MagicMock(return_value=MagicMock(completion_text="ok"))

        mock_build.return_value = _mock_agent_result(mock_runner)

        config_reader = ConfigReader({**sample_config_dict, "decision_provider": "test_provider"})

        from astrbot.core.provider.provider import Provider

        mock_provider = MagicMock(spec=Provider)
        mock_provider.provider_config = {"id": "test_provider"}
        mock_context.provider_manager.get_provider_by_id.return_value = mock_provider

        result = await run_ai_decision(
            context=mock_context,
            config_reader=config_reader,
            umo=TEST_SESSION,
            trigger_list=[],
            decision_prompt="prompt"
        )

        # provider 应该被传入 build_main_agent
        args, kwargs = mock_build.call_args
        assert kwargs.get("provider") is mock_provider


@pytest.mark.asyncio
async def test_run_ai_decision_propagates_cancellation(
    mock_context: MagicMock, sample_config_dict: dict
) -> None:
    async def cancelled_step_until_done(timeout: int) -> AsyncGenerator:
        yield
        raise asyncio.CancelledError

    runner = AsyncMock()
    runner.step_until_done = cancelled_step_until_done
    with patch(
        "astrbot_plugin_lite_initiative.src.decision.build_main_agent",
        return_value=_mock_agent_result(runner),
    ):
        with pytest.raises(asyncio.CancelledError):
            await run_ai_decision(
                context=mock_context,
                config_reader=ConfigReader(sample_config_dict),
                umo=TEST_SESSION,
                trigger_list=[],
                decision_prompt="prompt",
            )

    runner.get_final_llm_resp.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision_provider_id", "main_provider_id", "global_fallbacks", "expected"),
    [
        ("decision", "main", ["global", "main", "decision"], ["main", "global"]),
        (None, "main", ["global", "main"], ["global", "main"]),
        ("main", "main", ["global", "main"], ["global"]),
    ],
)
async def test_run_ai_decision_fallback_chain(
    mock_context: MagicMock,
    sample_config_dict: dict,
    decision_provider_id: str | None,
    main_provider_id: str,
    global_fallbacks: list[str],
    expected: list[str],
) -> None:
    from astrbot.core.provider.provider import Provider

    mock_context.get_config.return_value["agent"] = {
        "config": {
            "model": {
                "fallback_provider_ids": global_fallbacks,
                "request_max_retries": 7,
            }
        }
    }
    main_provider = MagicMock(spec=Provider)
    main_provider.provider_config = {"id": main_provider_id}
    mock_context.get_using_provider_async = AsyncMock(return_value=main_provider)
    decision_provider = None
    if decision_provider_id:
        decision_provider = MagicMock(spec=Provider)
        decision_provider.provider_config = {"id": decision_provider_id}
    mock_context.provider_manager.get_provider_by_id.return_value = decision_provider

    async def mock_step_until_done(timeout: int) -> AsyncGenerator:
        yield

    runner = AsyncMock()
    runner.step_until_done = mock_step_until_done
    runner.get_final_llm_resp = MagicMock(
        return_value=MagicMock(completion_text="decision complete")
    )
    config_reader = ConfigReader(
        {**sample_config_dict, "decision_provider": decision_provider_id or ""}
    )

    with patch(
        "astrbot_plugin_lite_initiative.src.decision.build_main_agent",
        return_value=_mock_agent_result(runner),
    ) as mock_build:
        result = await run_ai_decision(
            context=mock_context,
            config_reader=config_reader,
            umo=TEST_SESSION,
            trigger_list=[],
            decision_prompt="prompt",
        )

    assert result is True
    passed_config = mock_build.call_args.kwargs["config"]
    assert passed_config.fallback_provider_ids == expected
    assert passed_config.request_max_retries == 7
    if decision_provider_id:
        mock_context.get_using_provider_async.assert_awaited_once_with(umo=TEST_SESSION)
    else:
        mock_context.get_using_provider_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_trigger_agent(mock_context: MagicMock) -> None:
    mock_context.get_config.return_value["provider_settings"]["web_search"] = True

    async def mock_step_until_done(timeout: int) -> AsyncGenerator:
        yield

    trigger = Trigger(
        trigger_id="t1",
        session=TEST_SESSION,
        extra_prompt="hello",
    )
    with patch('astrbot_plugin_lite_initiative.src.decision.build_main_agent') as mock_build:
        mock_runner = AsyncMock()
        mock_runner.step_until_done = mock_step_until_done
        mock_runner.get_final_llm_resp = MagicMock(return_value=MagicMock(completion_text="agent reply"))
        mock_build.return_value = _mock_agent_result(mock_runner)
        text, sent = await run_trigger_agent(mock_context, trigger)
        assert text == "agent reply"
        passed_config = mock_build.call_args.kwargs["config"]
        assert passed_config.computer_use_runtime == "local"
        assert passed_config.provider_settings["web_search"] is True
        assert mock_build.return_value.provider_request.func_tool.get_tool("run_shell")

        # sent 取决于 context.send_message 是否被调用，但这里模拟 send_message 未执行，所以 sent=False
        # 但实际 run_trigger_agent 中会调用 context.send_message
        # 我们模拟 send_message 成功
        mock_context.send_message = AsyncMock()
        text, sent = await run_trigger_agent(mock_context, trigger)
        assert sent is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sender_id", "expected_role"),
    [("admin-user", "admin"), ("normal-user", "member")],
)
async def test_run_trigger_agent_resolves_role_before_event_creation(
    mock_context: MagicMock, sender_id: str, expected_role: str
) -> None:
    mock_context.get_config.return_value["admin_id"] = ["admin-user"]

    async def mock_step_until_done(timeout: int) -> AsyncGenerator:
        yield

    runner = MagicMock()
    runner.step_until_done = mock_step_until_done
    runner.get_final_llm_resp = MagicMock(
        return_value=MagicMock(completion_text="agent reply")
    )
    trigger = Trigger(
        trigger_id="t-role",
        session=TEST_SESSION,
        extra_prompt="hello",
        sender_id=sender_id,
    )
    with (
        patch(
            "astrbot_plugin_lite_initiative.src.decision.create_agent_event",
            return_value=MagicMock(),
        ) as mock_event,
        patch(
            "astrbot_plugin_lite_initiative.src.decision.build_main_agent",
            return_value=_mock_agent_result(runner),
        ),
    ):
        text, sent = await run_trigger_agent(mock_context, trigger)

    assert text == "agent reply"
    assert sent is True
    kwargs = mock_event.call_args.kwargs
    assert kwargs["role"] == expected_role
    assert kwargs["extras"] == {
        "lite_initiative_proactive": True,
        "trigger_id": "t-role",
    }


@pytest.mark.asyncio
async def test_run_trigger_always_uses_agent(mock_context: MagicMock) -> None:
    trigger = Trigger.from_dict(
        {
            "trigger_id": "legacy",
            "session": TEST_SESSION,
            "extra_prompt": "legacy prompt",
            "direct_send": True,
        }
    )
    with patch(
        "astrbot_plugin_lite_initiative.src.decision.run_trigger_agent",
        return_value=("agent reply", True),
    ) as mock_agent:
        text, sent = await run_trigger(mock_context, ConfigReader({}), trigger)

    assert text == "agent reply"
    assert sent is True
    mock_agent.assert_awaited_once_with(mock_context, trigger)
    assert not hasattr(trigger, "direct_send")


@pytest.mark.asyncio
async def test_run_ai_decision_holiday_injection(
    mock_context: MagicMock, sample_config_dict: dict
) -> None:
    """测试节假日信息正确注入"""

    # 模拟 chinese_calendar 模块
    with patch.dict('sys.modules', {'chinese_calendar': MagicMock()}) as mock_modules:
        mock_cc = mock_modules['chinese_calendar']
        mock_cc.is_holiday.return_value = True
        mock_cc.get_holiday_detail.return_value = ("春节",)
        mock_cc.is_workday.return_value = False

        # 配置开启注入
        config_dict = {**sample_config_dict, "inject_date_tip": True}
        config_reader = ConfigReader(config_dict)

        # 模拟 build_main_agent 直接返回
        with patch('astrbot_plugin_lite_initiative.src.decision.build_main_agent') as mock_build:
            mock_runner = AsyncMock()

            async def mock_step_until_done(timeout: int) -> AsyncGenerator:
                yield

            mock_runner.step_until_done = mock_step_until_done
            mock_runner.get_final_llm_resp = MagicMock(return_value=MagicMock(completion_text="ok"))
            mock_build.return_value = _mock_agent_result(mock_runner)

            # 捕获 full_prompt 构建过程
            # 因为 run_ai_decision 内部会构建 full_prompt，我们无法直接获取，但可以验证最终调用 build_main_agent 时的 event.message
            await run_ai_decision(
                context=mock_context,
                config_reader=config_reader,
                umo=TEST_SESSION,
                trigger_list=[],
                decision_prompt="prompt"
            )

            # 检查 build_main_agent 调用中的 event.message 是否包含节假日信息
            call_args = mock_build.call_args
            event = call_args[1]['event']
            assert "📅 今日是 春节。" in event.message_str
            assert "时区" in event.message_str
            assert "会话 ID" in event.message_str

    # 测试非工作日（周末）
    with patch.dict('sys.modules', {'chinese_calendar': MagicMock()}) as mock_modules:
        mock_cc = mock_modules['chinese_calendar']
        mock_cc.is_holiday.return_value = False
        mock_cc.is_workday.return_value = False  # 周末

        config_dict = {**sample_config_dict, "inject_date_tip": True}
        config_reader = ConfigReader(config_dict)

        with patch('astrbot_plugin_lite_initiative.src.decision.build_main_agent') as mock_build:
            mock_runner = AsyncMock()

            async def mock_step_until_done(timeout: int) -> AsyncGenerator:
                yield

            mock_runner.step_until_done = mock_step_until_done
            mock_runner.get_final_llm_resp = MagicMock(return_value=MagicMock(completion_text="ok"))
            mock_build.return_value = _mock_agent_result(mock_runner)

            await run_ai_decision(
                context=mock_context,
                config_reader=config_reader,
                umo=TEST_SESSION,
                trigger_list=[],
                decision_prompt="prompt"
            )
            event = mock_build.call_args[1]['event']
            assert "📅 今日是非工作日。" in event.message_str

    # 测试工作日
    with patch.dict('sys.modules', {'chinese_calendar': MagicMock()}) as mock_modules:
        mock_cc = mock_modules['chinese_calendar']
        mock_cc.is_holiday.return_value = False
        mock_cc.is_workday.return_value = True

        config_dict = {**sample_config_dict, "inject_date_tip": True}
        config_reader = ConfigReader(config_dict)

        with patch('astrbot_plugin_lite_initiative.src.decision.build_main_agent') as mock_build:
            mock_runner = AsyncMock()

            async def mock_step_until_done(timeout: int) -> AsyncGenerator:
                yield

            mock_runner.step_until_done = mock_step_until_done
            mock_runner.get_final_llm_resp = MagicMock(return_value=MagicMock(completion_text="ok"))
            mock_build.return_value = _mock_agent_result(mock_runner)

            await run_ai_decision(
                context=mock_context,
                config_reader=config_reader,
                umo=TEST_SESSION,
                trigger_list=[],
                decision_prompt="prompt"
            )
            event = mock_build.call_args[1]['event']
            assert "📅 今日是工作日。" in event.message_str


@pytest.mark.asyncio
async def test_run_ai_decision_holiday_injection_disabled(
    mock_context: MagicMock, sample_config_dict: dict
) -> None:
    """配置关闭时，不注入节假日信息"""
    config_dict = {**sample_config_dict, "inject_date_tip": False}
    config_reader = ConfigReader(config_dict)

    with patch('astrbot_plugin_lite_initiative.src.decision.build_main_agent') as mock_build:
        mock_runner = AsyncMock()
        
        async def mock_step_until_done(timeout: int) -> AsyncGenerator:
            yield
        
        mock_runner.step_until_done = mock_step_until_done
        mock_runner.get_final_llm_resp = MagicMock(return_value=MagicMock(completion_text="ok"))
        mock_build.return_value = _mock_agent_result(mock_runner)

        await run_ai_decision(
            context=mock_context,
            config_reader=config_reader,
            umo=TEST_SESSION,
            trigger_list=[],
            decision_prompt="prompt"
        )
        event = mock_build.call_args[1]['event']
        assert "📅" not in event.message_str  # 没有节假日符号
        
        # 但日期基础信息应保留（因为 date_tip 独立于 holiday_tip）
        assert "当前时间:" in event.message_str
        assert "时区:" in event.message_str


@pytest.mark.asyncio
async def test_run_ai_decision_holiday_import_error(
    mock_context: MagicMock, sample_config_dict: dict
) -> None:
    """当 chinese_calendar 未安装时，应静默跳过，不报错"""

    # 确保模块不存在
    with patch.dict('sys.modules', {'chinese_calendar': None}):
        config_dict = {**sample_config_dict, "inject_date_tip": True}
        config_reader = ConfigReader(config_dict)

        with patch('astrbot_plugin_lite_initiative.src.decision.build_main_agent') as mock_build:
            mock_runner = AsyncMock()
            
            async def mock_step_until_done(timeout: int) -> AsyncGenerator:
                yield

            mock_runner.step_until_done = mock_step_until_done
            mock_runner.get_final_llm_resp = MagicMock(return_value=MagicMock(completion_text="ok"))
            mock_build.return_value = _mock_agent_result(mock_runner)

            # 不会抛出异常
            await run_ai_decision(
                context=mock_context,
                config_reader=config_reader,
                umo=TEST_SESSION,
                trigger_list=[],
                decision_prompt="prompt"
            )
            event = mock_build.call_args[1]['event']

            # 应没有节假日信息
            assert "📅" not in event.message_str

            # 但日期基础信息仍然存在
            assert "当前时间:" in event.message_str
