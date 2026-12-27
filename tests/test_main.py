"""Offline integration tests for the AstrBot-facing plugin layer."""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import os
import sys
import tempfile
import types
import unittest
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TEST_PACKAGE = "cwa_alert_main_under_test"


class StubMessageType:
    """Provide the message types used by the plugin."""

    GROUP_MESSAGE = "group"
    FRIEND_MESSAGE = "private"


class StubMessageSession:
    """Parse the compact UMO representation used by these tests."""

    def __init__(self, platform_id: str, message_type: str, session_id: str) -> None:
        self.platform_id = platform_id
        self.message_type = message_type
        self.session_id = session_id

    @classmethod
    def from_str(cls, value: str) -> StubMessageSession:
        """Parse ``platform:group|private:session``.

        Args:
            value: Test UMO string.

        Returns:
            Parsed test session.

        Raises:
            ValueError: The UMO is malformed or uses an unknown scene type.
        """

        parts = str(value).split(":", 2)
        if len(parts) != 3 or not all(parts):
            raise ValueError("invalid UMO")
        platform_id, scene, session_id = parts
        if scene == "group":
            message_type = StubMessageType.GROUP_MESSAGE
        elif scene == "private":
            message_type = StubMessageType.FRIEND_MESSAGE
        else:
            raise ValueError("invalid UMO scene")
        return cls(platform_id, message_type, session_id)


class StubMessageChain:
    """Capture text and image operations without loading AstrBot components."""

    def __init__(self, chain: list[Any] | None = None) -> None:
        self.parts: list[tuple[str, str]] = []
        self.chain: list[Any] = list(chain or [])
        self.t2i_enabled: bool | None = None

    def message(self, text: str) -> StubMessageChain:
        """Append a text component and return this chain."""

        self.parts.append(("text", str(text)))
        return self

    def file_image(self, path: str) -> StubMessageChain:
        """Append an image component and return this chain."""

        self.parts.append(("image", str(path)))
        return self

    def use_t2i(self, enabled: bool) -> StubMessageChain:
        """Record the text-to-image choice and return this chain."""

        self.t2i_enabled = bool(enabled)
        return self


@dataclass(slots=True)
class StubWebResponse:
    """Represent the payload and status returned by a Plugin Page route."""

    body: dict[str, Any]
    status_code: int = 200


class StubRequest:
    """Provide mutable JSON input for Plugin Page route tests."""

    def __init__(self) -> None:
        self.payload: Any = {}

    async def json(self, default: Any = None) -> Any:
        """Return a deep copy of the configured request payload."""

        if self.payload is None:
            return copy.deepcopy(default)
        return copy.deepcopy(self.payload)


STUB_REQUEST = StubRequest()


def _json_response(payload: dict[str, Any], status_code: int = 200) -> StubWebResponse:
    """Create a successful stub Web response."""

    return StubWebResponse(dict(payload), status_code)


def _error_response(message: str, status_code: int = 400) -> StubWebResponse:
    """Create an error stub Web response."""

    return StubWebResponse({"ok": False, "message": str(message)}, status_code)


class StubFilter:
    """Return identity decorators for AstrBot command metadata."""

    PermissionType = SimpleNamespace(ADMIN="admin")

    @staticmethod
    def command(name: str):
        """Return an identity command decorator."""

        del name
        return lambda function: function

    @staticmethod
    def permission_type(permission: str):
        """Return an identity permission decorator."""

        del permission
        return lambda function: function


class StubStar:
    """Supply the small Star persistence surface used by the plugin."""

    def __init__(self, context: Any, config: dict[str, Any] | None = None) -> None:
        self.context = context
        self.config = config or {}
        self._kv: dict[str, Any] = {}

    async def get_kv_data(self, key: str, default: Any = None) -> Any:
        """Read one deep-copied in-memory KV value."""

        return copy.deepcopy(self._kv.get(key, default))

    async def put_kv_data(self, key: str, value: Any) -> None:
        """Persist one deep-copied in-memory KV value."""

        self._kv[key] = copy.deepcopy(value)


class StubPlatform:
    """Expose AstrBot platform metadata used for proactive-message checks."""

    def __init__(self, name: str, *, proactive: bool = True) -> None:
        self._metadata = SimpleNamespace(
            name=name,
            support_proactive_message=proactive,
        )

    def meta(self) -> Any:
        """Return immutable-like platform metadata."""

        return self._metadata


class StubContext:
    """Capture registered routes and proactive sends."""

    def __init__(self) -> None:
        self.platforms: dict[str, StubPlatform] = {}
        self.routes: list[tuple[Any, ...]] = []
        self.sent: list[tuple[str, StubMessageChain]] = []
        self.send_results: list[bool | BaseException] = []

    def register_web_api(self, *args: Any) -> None:
        """Record one Plugin Page route registration."""

        self.routes.append(args)

    def get_platform_inst(self, platform_id: str) -> StubPlatform | None:
        """Return one configured platform instance."""

        return self.platforms.get(platform_id)

    async def send_message(self, target_umo: str, chain: StubMessageChain) -> bool:
        """Record one proactive send and return its queued result."""

        self.sent.append((target_umo, chain))
        if self.send_results:
            result = self.send_results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        return True


class StubEvent:
    """Represent an AstrBot message event for command tests."""

    def __init__(
        self,
        umo: str,
        *,
        message_type: str = StubMessageType.GROUP_MESSAGE,
        group_name: str = "測試群組",
    ) -> None:
        self.unified_msg_origin = umo
        self._message_type = message_type
        self._group_id = umo.rsplit(":", 1)[-1]
        self.message_obj = SimpleNamespace(group=SimpleNamespace(group_name=group_name))
        self.sent: list[StubMessageChain] = []

    def get_message_type(self) -> str:
        """Return the configured message scene type."""

        return self._message_type

    def get_group_id(self) -> str:
        """Return the configured group identifier."""

        return self._group_id

    async def send(self, chain: StubMessageChain) -> None:
        """Capture one command reply."""

        self.sent.append(chain)

    def last_text(self) -> str:
        """Return the last text component sent by the command."""

        if not self.sent:
            return ""
        return "\n".join(value for kind, value in self.sent[-1].parts if kind == "text")


def _install_astrbot_stubs() -> dict[str, types.ModuleType]:
    """Build the module graph imported by ``main.py``.

    Returns:
        Mapping of fully qualified module names to stub modules.
    """

    modules: dict[str, types.ModuleType] = {}
    for name in (
        "astrbot",
        "astrbot.api",
        "astrbot.api.star",
        "astrbot.api.event",
        "astrbot.api.platform",
        "astrbot.api.web",
        "astrbot.core",
        "astrbot.core.message",
        "astrbot.core.message.components",
        "astrbot.core.message.message_event_result",
        "astrbot.core.platform",
        "astrbot.core.platform.message_session",
        "astrbot.core.utils",
        "astrbot.core.utils.astrbot_path",
    ):
        module = types.ModuleType(name)
        if name in {
            "astrbot",
            "astrbot.api",
            "astrbot.core",
            "astrbot.core.message",
            "astrbot.core.platform",
            "astrbot.core.utils",
        }:
            module.__path__ = []  # type: ignore[attr-defined]
        modules[name] = module

    modules["astrbot.api.star"].Star = StubStar
    modules["astrbot.api.star"].Context = StubContext
    modules["astrbot.api"].star = modules["astrbot.api.star"]
    modules["astrbot.api"].logger = Mock(spec=["warning", "error"])
    modules["astrbot.api.event"].AstrMessageEvent = StubEvent
    modules["astrbot.api.event"].filter = StubFilter()
    modules["astrbot.api.platform"].MessageType = StubMessageType
    modules["astrbot.api.web"].json_response = _json_response
    modules["astrbot.api.web"].error_response = _error_response
    modules["astrbot.api.web"].request = STUB_REQUEST
    modules["astrbot.core.message.components"].File = SimpleNamespace
    modules["astrbot.core.message.message_event_result"].MessageChain = StubMessageChain
    modules["astrbot.core.platform.message_session"].MessageSession = StubMessageSession
    modules[
        "astrbot.core.utils.astrbot_path"
    ].get_astrbot_temp_path = tempfile.gettempdir
    return modules


def _load_main_module() -> types.ModuleType:
    """Load the plugin under a private package while AstrBot is stubbed."""

    package = types.ModuleType(TEST_PACKAGE)
    package.__path__ = [str(PLUGIN_ROOT)]  # type: ignore[attr-defined]
    module_name = f"{TEST_PACKAGE}.main"
    main_spec = importlib.util.spec_from_file_location(
        module_name, PLUGIN_ROOT / "main.py"
    )
    assert main_spec is not None and main_spec.loader is not None
    main_module = importlib.util.module_from_spec(main_spec)

    stubs = _install_astrbot_stubs()
    touched_names = (*stubs, TEST_PACKAGE, module_name)
    previous = {name: sys.modules.get(name) for name in touched_names}
    try:
        sys.modules.update(stubs)
        sys.modules[TEST_PACKAGE] = package
        sys.modules[module_name] = main_module
        main_spec.loader.exec_module(main_module)
    finally:
        for name, prior in previous.items():
            if prior is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prior
    return main_module


main = _load_main_module()
service = main.service


def _subscription(target_umo: str, *alert_types: str) -> dict[str, Any]:
    """Create one normalized enabled test subscription."""

    return service.normalize_subscription(
        {
            "target_umo": target_umo,
            "cities": ["臺北市"],
            "forecast_enabled": False,
            "alert_types": list(alert_types or ("typhoon",)),
        }
    )


def _enable_alerts(plugin: Any) -> None:
    """Activate the configured rules and register their test targets."""
    plugin._settings["enabled"] = True
    plugin._groups = [
        {"target_umo": rule["target_umo"]} for rule in plugin._settings["subscriptions"]
    ]


def _alert(
    *,
    category: str = "typhoon",
    title: str = "海上颱風警報",
    source: str = "api",
    official_id: str = "alert-1",
) -> Any:
    """Create one current normalized alert event."""

    timestamp = datetime.now(timezone.utc).isoformat()
    return main.AlertEvent(
        source=source,
        category=category,
        title=title,
        description="官方測試警報內容。",
        published_at=timestamp,
        effective_at=timestamp,
        expires_at="",
        areas=("臺北市",),
        link="https://www.cwa.gov.tw/",
        official_id=official_id,
        bulletin_no="1",
        is_cancellation=False,
    )


def _forecast(city: str, *, source: str = "rss") -> Any:
    """Create one minimal normalized weather forecast."""

    return main.WeatherForecast(
        source=source,
        city=city,
        published_at=datetime.now(timezone.utc).isoformat(),
        periods=(),
        link="https://www.cwa.gov.tw/",
        official_id=f"forecast-{city}",
    )


class LifecycleClient:
    """Track client lifecycle without opening a network session."""

    instances: list[LifecycleClient] = []

    def __init__(self, api_key: str = "") -> None:
        self.api_key = api_key
        self.closed = False
        self.__class__.instances.append(self)

    async def close(self) -> None:
        """Record client closure."""

        self.closed = True


class SourceClient:
    """Provide deterministic API failures and queued RSS results."""

    def __init__(self) -> None:
        self.api_calls = 0
        self.rss_calls = 0
        self.rss_results: list[Sequence[Any] | BaseException] = []

    async def fetch_api_alerts(self) -> Sequence[Any]:
        """Always fail the API request."""

        self.api_calls += 1
        raise main.CWAClientError("API 測試失敗")

    async def fetch_rss_alerts(self) -> Sequence[Any]:
        """Return or raise the next queued RSS result."""

        self.rss_calls += 1
        value = self.rss_results.pop(0) if self.rss_results else []
        if isinstance(value, BaseException):
            raise value
        return value


class LifecycleAndRegistrationTests(unittest.IsolatedAsyncioTestCase):
    """Validate task lifetime and explicit group registration rules."""

    async def test_initialize_keeps_one_poll_task_and_terminate_cancels_it(
        self,
    ) -> None:
        context = StubContext()
        LifecycleClient.instances = []
        with patch.object(main, "CWAClient", LifecycleClient):
            plugin = main.CWAAlertPlugin(context)
            await plugin.initialize()
            first_task = plugin._poll_task
            await plugin.initialize()
            second_task = plugin._poll_task

            self.assertIs(first_task, second_task)
            self.assertIsNotNone(first_task)
            active_pollers = [
                task
                for task in asyncio.all_tasks()
                if task is not asyncio.current_task()
                and task.get_name() == "astrbot_plugin_cwa_alert:poller"
                and not task.done()
            ]
            self.assertEqual(len(active_pollers), 1)

            await plugin.terminate()
            self.assertTrue(first_task.done())
            self.assertIsNone(plugin._poll_task)
            self.assertTrue(LifecycleClient.instances[-1].closed)

    async def test_umo_validation_rejects_invalid_private_missing_and_passive(
        self,
    ) -> None:
        context = StubContext()
        context.platforms["ok"] = StubPlatform("aiocqhttp", proactive=True)
        context.platforms["passive"] = StubPlatform("weixin", proactive=False)
        plugin = main.CWAAlertPlugin(context)

        self.assertIsNone(plugin._validate_target_umo("ok:group:100"))
        self.assertIn("格式無效", plugin._validate_target_umo("broken") or "")
        self.assertIn("只支援群組", plugin._validate_target_umo("ok:private:100") or "")
        self.assertIn(
            "目前未載入", plugin._validate_target_umo("missing:group:100") or ""
        )
        self.assertIn(
            "不支援主動訊息", plugin._validate_target_umo("passive:group:100") or ""
        )

    async def test_register_rejects_private_and_second_wecom_webhook_target(
        self,
    ) -> None:
        context = StubContext()
        context.platforms["wecom"] = StubPlatform("wecom_ai_bot", proactive=True)
        plugin = main.CWAAlertPlugin(context)

        private_event = StubEvent(
            "wecom:private:user",
            message_type=StubMessageType.FRIEND_MESSAGE,
        )
        await plugin.cwa_register(private_event)
        self.assertIn("只能在群組", private_event.last_text())

        first = StubEvent("wecom:group:one", group_name="第一群")
        second = StubEvent("wecom:group:two", group_name="第二群")
        await plugin.cwa_register(first)
        await plugin.cwa_register(second)

        self.assertEqual(len(plugin._groups), 1)
        self.assertEqual(plugin._groups[0]["display_name"], "第一群")
        self.assertIn("只能登記一個目標", second.last_text())

    async def test_unregister_preserves_and_disables_subscription(self) -> None:
        context = StubContext()
        context.platforms["qq"] = StubPlatform("aiocqhttp", proactive=True)
        plugin = main.CWAAlertPlugin(context)
        event = StubEvent("qq:group:weather", group_name="氣象群組")
        await plugin.cwa_register(event)
        rule = plugin._settings["subscriptions"][0]
        self.assertEqual(rule["target_umo"], event.unified_msg_origin)
        self.assertFalse(rule["enabled"])
        self.assertEqual(rule["cities"], [])
        self.assertEqual(rule["media_types"], [])
        await plugin.cwa_register(event)
        self.assertEqual(len(plugin._settings["subscriptions"]), 1)
        plugin._settings["subscriptions"] = [
            _subscription(event.unified_msg_origin, "rain")
        ]

        await plugin.cwa_unregister(event)

        self.assertEqual(plugin._groups, [])
        self.assertEqual(len(plugin._settings["subscriptions"]), 1)
        self.assertFalse(plugin._settings["subscriptions"][0]["enabled"])
        self.assertEqual(plugin._settings["revision"], 2)
        self.assertIn("規則已停用", event.last_text())

    async def test_status_reports_mode_and_both_source_health_states(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        plugin._settings.update({"source_mode": "auto", "api_key": "test-key"})
        plugin._source_state.update(
            {
                "api_available": False,
                "rss_available": True,
                "api_consecutive_failures": 2,
            }
        )
        event = StubEvent("qq:group:100")

        await plugin.cwa_status(event)

        text = event.last_text()
        self.assertIn("資料模式：自動", text)
        self.assertIn("API 健康：異常（連續失敗 2 次）", text)
        self.assertIn("RSS 健康：正常", text)


class SourceHealthAndBaselineTests(unittest.IsolatedAsyncioTestCase):
    """Validate health transitions and source-specific baselines."""

    async def test_alert_poll_failure_still_attempts_scheduled_weather(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings["enabled"] = True
        plugin._poll_alerts = AsyncMock(side_effect=main.CWAClientError("警報測試失敗"))
        plugin._retry_pending_alerts = AsyncMock()
        plugin._send_due_forecasts = AsyncMock()
        with patch.object(main.asyncio, "sleep", side_effect=asyncio.CancelledError):
            await plugin._poll_loop()

        plugin._poll_alerts.assert_awaited_once()
        plugin._retry_pending_alerts.assert_awaited_once()
        plugin._send_due_forecasts.assert_awaited_once()
        self.assertIn("警報輪詢：警報測試失敗", plugin._last_loop_error)

    async def test_slow_scheduler_does_not_block_other_worker_or_survive_shutdown(self):
        for blocked in ("_poll_alerts", "_send_due_forecasts"):
            with self.subTest(blocked=blocked):
                plugin = main.CWAAlertPlugin(StubContext())
                plugin._settings["enabled"] = True
                entered = asyncio.Event()
                other_started = asyncio.Event()
                cleaned_up = asyncio.Event()

                async def slow() -> None:
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        cleaned_up.set()

                async def other() -> None:
                    await entered.wait()
                    other_started.set()

                plugin._poll_alerts = slow if blocked == "_poll_alerts" else other
                plugin._send_due_forecasts = (
                    slow if blocked == "_send_due_forecasts" else other
                )
                plugin._retry_pending_alerts = AsyncMock()
                supervisor = asyncio.create_task(plugin._poll_loop())
                try:
                    await asyncio.wait_for(other_started.wait(), timeout=1)
                finally:
                    supervisor.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await supervisor
                self.assertTrue(cleaned_up.is_set())

    async def test_weather_and_manual_saves_wait_for_latest_runtime_state(self):
        plugin = main.CWAAlertPlugin(StubContext())
        plugin.put_kv_data = AsyncMock()
        async with plugin._runtime_state_lock:
            source = asyncio.create_task(plugin._persist_source_state())
            delivery = asyncio.create_task(plugin._persist_delivery_state())
            await asyncio.sleep(0)
            plugin.put_kv_data.assert_not_awaited()
            plugin._source_state = {"last_weather_api_error": "暫時失敗"}
            plugin._delivery_status = {"test": {"status": "success"}}
        await asyncio.wait_for(asyncio.gather(source, delivery), timeout=1)
        plugin.put_kv_data.assert_any_await(main.SOURCE_STATE_KEY, plugin._source_state)
        plugin.put_kv_data.assert_any_await(
            main.DELIVERY_STATUS_KEY, plugin._delivery_status
        )

    async def test_three_api_failures_degrade_to_rss(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        plugin._settings.update({"source_mode": "auto", "api_key": "test-key"})
        client = SourceClient()
        client.rss_results = [[]]
        plugin._client = client

        for _ in range(2):
            with self.assertRaises(main.CWAClientError):
                await plugin._poll_alerts()
        await plugin._poll_alerts()

        self.assertEqual(client.api_calls, 3)
        self.assertEqual(client.rss_calls, 1)
        self.assertEqual(plugin._source_state["api_consecutive_failures"], 3)
        self.assertEqual(plugin._source_state["active_source"], "rss")
        self.assertTrue(plugin._source_state["is_fallback"])
        self.assertTrue(plugin._source_state["rss_available"])

    async def test_rss_failure_updates_health_state(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        plugin._settings["source_mode"] = "rss"
        client = SourceClient()
        client.rss_results = [main.CWAClientError("RSS 測試失敗")]
        plugin._client = client

        with self.assertRaises(main.CWAClientError):
            await plugin._poll_alerts()

        self.assertFalse(plugin._source_state["rss_available"])
        self.assertEqual(plugin._source_state["last_rss_error"], "RSS 測試失敗")
        self.assertIn(main.SOURCE_STATE_KEY, plugin._kv)

    async def test_rss_failure_during_auto_fallback_updates_health_state(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        plugin._settings.update({"source_mode": "auto", "api_key": "test-key"})
        plugin._source_state.update(
            {
                "active_source": "rss",
                "is_fallback": True,
                "api_consecutive_failures": 3,
                "rss_available": True,
            }
        )
        client = SourceClient()
        client.rss_results = [main.CWAClientError("降級 RSS 失敗")]
        plugin._client = client

        with self.assertRaises(main.CWAClientError):
            await plugin._poll_alerts()

        self.assertFalse(plugin._source_state["rss_available"])
        self.assertEqual(plugin._source_state["last_rss_error"], "降級 RSS 失敗")
        self.assertIn(main.SOURCE_STATE_KEY, plugin._kv)

    async def test_switch_to_rss_baselines_existing_then_sends_only_new_item(
        self,
    ) -> None:
        target = "qq:group:100"
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        plugin._settings.update(
            {
                "source_mode": "rss",
                "subscriptions": [_subscription(target, "rain")],
            }
        )
        _enable_alerts(plugin)
        plugin._source_state["active_source"] = "api"
        existing = _alert(
            category="rain",
            title="大雨特報",
            source="rss",
            official_id="rain-existing",
        )
        new_item = _alert(
            category="rain",
            title="豪雨特報",
            source="rss",
            official_id="rain-new",
        )
        client = SourceClient()
        client.rss_results = [[existing], [existing, new_item]]
        plugin._client = client
        plugin._send_text = AsyncMock(return_value=(True, None))

        await plugin._poll_alerts()
        self.assertEqual(plugin._send_text.await_count, 0)
        self.assertTrue(plugin._source_state["rss_alerts_baselined"])

        await plugin._poll_alerts()
        self.assertEqual(plugin._send_text.await_count, 1)
        sent_text = plugin._send_text.await_args.args[1]
        self.assertIn("豪雨特報", sent_text)
        self.assertNotIn("大雨特報", sent_text)

    async def test_automatic_rss_switch_sends_only_fresh_comparable_alerts(
        self,
    ) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings.update(
            {
                "source_mode": "auto",
                "api_key": "test-key",
                "subscriptions": [
                    _subscription(
                        "qq:group:100", "rain", "other", "significant_earthquake"
                    )
                ],
            }
        )
        _enable_alerts(plugin)
        now = datetime.now(timezone.utc)
        checkpoint = now - timedelta(minutes=10)
        already_sent = replace(
            _alert(category="rain", title="已播報大雨特報"),
            published_at=(checkpoint + timedelta(seconds=1)).isoformat(),
        )
        rss_alerts = (
            replace(already_sent, source="rss", official_id="rss-duplicate"),
            _alert(category="rain", title="降級期間豪雨特報", source="rss"),
            replace(
                _alert(category="rain", title="既有大雨特報", source="rss"),
                published_at=(checkpoint - timedelta(seconds=1)).isoformat(),
            ),
            _alert(category="other", title="類型不明的特報", source="rss"),
            replace(
                _alert(category="rain", title="時間不明的特報", source="rss"),
                published_at="",
            ),
            replace(
                _alert(
                    category="significant_earthquake", title="較早的地震", source="rss"
                ),
                published_at=(checkpoint + timedelta(seconds=1)).isoformat(),
            ),
            replace(
                _alert(category="rain", title="已到期大雨特報", source="rss"),
                expires_at=(now - timedelta(seconds=1)).isoformat(),
            ),
        )
        plugin._client = SimpleNamespace(
            api_key="",
            fetch_api_alerts=AsyncMock(
                side_effect=[
                    (already_sent,),
                    *[main.CWAClientError("API 測試失敗")] * 4,
                ]
            ),
            fetch_rss_alerts=AsyncMock(return_value=rss_alerts),
        )
        plugin._send_text = AsyncMock(return_value=(True, None))
        with patch.object(main, "datetime", wraps=datetime) as clock:
            clock.now.return_value = checkpoint
            await plugin._poll_alerts()
        plugin._send_text.assert_awaited_once()
        self.assertEqual(
            plugin._source_state[main.COMPLETE_API_ALERT_POLL_KEY],
            checkpoint.isoformat(),
        )
        plugin._send_text.reset_mock()

        for _ in range(2):
            with self.assertRaises(main.CWAClientError):
                await plugin._poll_alerts()
        await plugin._poll_alerts()
        await plugin._poll_alerts()

        self.assertEqual(plugin._send_text.await_count, 2)
        messages = [call.args[1] for call in plugin._send_text.await_args_list]
        self.assertTrue(any("降級期間豪雨特報" in message for message in messages))
        self.assertTrue(any("較早的地震" in message for message in messages))
        self.assertEqual(
            plugin._source_state[main.COMPLETE_API_ALERT_POLL_KEY],
            checkpoint.isoformat(),
        )

    async def test_manual_baseline_discards_an_old_api_poll_checkpoint(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings.update(
            {
                "source_mode": "auto",
                "api_key": "test-key",
                "subscriptions": [_subscription("qq:group:100", "rain")],
            }
        )
        _enable_alerts(plugin)
        plugin._source_state.update(
            {
                "api_consecutive_failures": 2,
                "last_alert_source": "api",
                "force_alert_baseline": True,
                main.COMPLETE_API_ALERT_POLL_KEY: (
                    datetime.now(timezone.utc) - timedelta(minutes=3)
                ).isoformat(),
            }
        )
        client = SourceClient()
        client.rss_results = [[_alert(category="rain", title="豪雨特報", source="rss")]]
        plugin._client = client
        plugin._send_text = AsyncMock(return_value=(True, None))

        await plugin._poll_alerts()

        plugin._send_text.assert_not_awaited()
        self.assertTrue(plugin._source_state["rss_alerts_baselined"])
        self.assertNotIn(main.COMPLETE_API_ALERT_POLL_KEY, plugin._source_state)

    async def test_partial_api_batch_delivers_successes_and_keeps_failure_state(
        self,
    ) -> None:
        target = "qq:group:100"
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        plugin._settings.update(
            {
                "source_mode": "auto",
                "api_key": "test-key",
                "subscriptions": [_subscription(target, "rain")],
            }
        )
        _enable_alerts(plugin)
        available = _alert(
            category="rain",
            title="豪雨特報",
            source="api",
            official_id="rain-partial",
        )
        batch_error = main.CWAAlertBatchError(
            (available,),
            (("W-C0033-004", main.CWAClientError("低溫資料集失敗")),),
        )
        plugin._client = SimpleNamespace(
            api_key="",
            fetch_api_alerts=AsyncMock(side_effect=batch_error),
        )
        plugin._send_text = AsyncMock(return_value=(True, None))

        await plugin._poll_alerts()

        plugin._send_text.assert_awaited_once()
        self.assertEqual(plugin._source_state["api_consecutive_failures"], 1)
        self.assertFalse(plugin._source_state["api_available"])
        self.assertEqual(plugin._source_state["last_alert_source"], "api")

    async def test_third_partial_api_failure_delivers_partial_before_rss_baseline(
        self,
    ) -> None:
        target = "qq:group:100"
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        plugin._settings.update(
            {
                "source_mode": "auto",
                "api_key": "test-key",
                "subscriptions": [_subscription(target, "rain")],
            }
        )
        _enable_alerts(plugin)
        plugin._source_state.update(
            {
                "api_consecutive_failures": 2,
                "active_source": "api",
                "last_alert_source": "api",
            }
        )
        partial = _alert(
            category="rain",
            title="API 新豪雨特報",
            source="api",
            official_id="api-partial",
        )
        current_rss = _alert(
            category="rain",
            title="RSS 既有大雨特報",
            source="rss",
            official_id="rss-existing",
        )
        batch_error = main.CWAAlertBatchError(
            (partial,),
            (("W-C0033-004", main.CWAClientError("低溫資料集失敗")),),
        )
        plugin._client = SimpleNamespace(
            api_key="",
            fetch_api_alerts=AsyncMock(side_effect=batch_error),
            fetch_rss_alerts=AsyncMock(return_value=(current_rss,)),
        )
        plugin._send_text = AsyncMock(return_value=(True, None))

        await plugin._poll_alerts()

        plugin._send_text.assert_awaited_once()
        self.assertIn("API 新豪雨特報", plugin._send_text.await_args.args[1])
        self.assertEqual(plugin._source_state["api_consecutive_failures"], 3)
        self.assertEqual(plugin._source_state["active_source"], "rss")
        self.assertTrue(plugin._source_state["rss_alerts_baselined"])

    async def test_new_dataset_failure_keeps_original_alerts_and_api_available(
        self,
    ) -> None:
        target = "qq:group:100"
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        plugin._settings.update(
            {
                "source_mode": "auto",
                "api_key": "test-key",
                "subscriptions": [_subscription(target, "rain")],
            }
        )
        _enable_alerts(plugin)
        plugin._source_state["api_consecutive_failures"] = 2
        checkpoint = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat()
        plugin._source_state[main.COMPLETE_API_ALERT_POLL_KEY] = checkpoint
        available = _alert(category="rain", title="豪雨特報", source="api")
        batch_error = main.CWAAlertBatchError(
            (available,),
            (("W-C0033-007", main.CWAClientError("大雷雨檔案逾時")),),
        )
        plugin._client = SimpleNamespace(
            api_key="",
            fetch_api_alerts=AsyncMock(side_effect=batch_error),
            fetch_rss_alerts=AsyncMock(),
        )
        plugin._send_text = AsyncMock(return_value=(True, None))

        await plugin._poll_alerts()

        plugin._send_text.assert_awaited_once()
        plugin._client.fetch_rss_alerts.assert_not_awaited()
        self.assertTrue(plugin._source_state["api_available"])
        self.assertEqual(plugin._source_state["api_consecutive_failures"], 0)
        self.assertIn("W-C0033-007", plugin._source_state["last_api_error"])
        self.assertEqual(
            plugin._source_state[main.COMPLETE_API_ALERT_POLL_KEY], checkpoint
        )

    async def test_rss_weather_fetches_cities_concurrently_and_keeps_successes(
        self,
    ) -> None:
        class ConcurrentWeatherClient:
            def __init__(self) -> None:
                self.api_key = ""
                self.started: set[str] = set()
                self.all_started = asyncio.Event()
                self.release = asyncio.Event()

            async def fetch_rss_weather(self, city: str) -> Any:
                self.started.add(city)
                if len(self.started) == 2:
                    self.all_started.set()
                await self.release.wait()
                if city == "臺北市":
                    raise main.CWAClientError("臺北市 RSS 暫時失敗")
                return _forecast(city)

        plugin = main.CWAAlertPlugin(StubContext())
        client = ConcurrentWeatherClient()
        plugin._client = client

        task = asyncio.create_task(
            plugin._fetch_weather_source("rss", ["臺北市", "新北市"])
        )
        await asyncio.wait_for(client.all_started.wait(), timeout=1)
        client.release.set()
        forecasts = await task

        self.assertEqual([forecast.city for forecast in forecasts], ["新北市"])
        self.assertEqual(
            plugin._source_state["last_weather_rss_city_errors"],
            {"臺北市": "臺北市 RSS 暫時失敗"},
        )

    async def test_weather_success_does_not_reset_alert_api_failures(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        plugin._settings.update({"source_mode": "auto", "api_key": "test-key"})
        plugin._source_state["api_consecutive_failures"] = 2
        plugin._source_state["api_available"] = False
        plugin._client = SimpleNamespace(
            api_key="",
            fetch_api_weather=AsyncMock(
                return_value=(_forecast("臺北市", source="api"),)
            ),
        )

        source, forecasts = await plugin._fetch_weather_with_fallback(["臺北市"])

        self.assertEqual(source, "api")
        self.assertEqual(len(forecasts), 1)
        self.assertEqual(plugin._source_state["api_consecutive_failures"], 2)
        self.assertFalse(plugin._source_state["api_available"])

    async def test_missing_api_city_uses_rss_for_the_missing_city_only(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        plugin._settings.update({"source_mode": "auto", "api_key": "test-key"})

        async def fetch_rss_weather(city: str) -> Any:
            return _forecast(city)

        plugin._client = SimpleNamespace(
            api_key="",
            fetch_api_weather=AsyncMock(
                return_value=(_forecast("臺北市", source="api"),)
            ),
            fetch_rss_weather=AsyncMock(side_effect=fetch_rss_weather),
        )

        source, forecasts = await plugin._fetch_weather_with_fallback(
            ["臺北市", "新北市"]
        )

        self.assertEqual(source, "mixed")
        plugin._client.fetch_rss_weather.assert_awaited_once_with("新北市")
        self.assertEqual(
            [forecast.city for forecast in forecasts], ["臺北市", "新北市"]
        )
        self.assertIn("新北市", plugin._source_state["last_weather_api_error"])

    async def test_api_partial_results_survive_missing_rss_or_api_only_mode(self):
        for mode in ("auto", "api"):
            with self.subTest(mode=mode):
                plugin = main.CWAAlertPlugin(StubContext())
                plugin._settings.update({"source_mode": mode, "api_key": "test-key"})
                north = _forecast("臺北市", source="api")
                plugin._client = SimpleNamespace(
                    api_key="",
                    fetch_api_weather=AsyncMock(return_value=(north,)),
                    fetch_rss_weather=AsyncMock(side_effect=TimeoutError()),
                )
                source, forecasts = await plugin._fetch_weather_with_fallback(
                    ["花蓮縣", "臺北市"]
                )
                self.assertEqual((source, forecasts), ("api", (north,)))
                if mode == "auto":
                    plugin._client.fetch_rss_weather.assert_awaited_once_with("花蓮縣")
                else:
                    plugin._client.fetch_rss_weather.assert_not_awaited()
                self.assertIn("花蓮縣", plugin._source_state["last_weather_api_error"])

    async def test_missing_city_announced_once_and_unconfirmed_slot_closed(self):
        target = "qq:group:100"
        rule = dict(
            _subscription(target),
            cities=["臺北市", "高雄市"],
            forecast_enabled=True,
            forecast_times=["07:30"],
        )
        slot = service.ForecastSlot("2026-12-20", "07:30", "slot:group")
        for status in ("success", "unconfirmed"):
            with self.subTest(status=status):
                plugin = main.CWAAlertPlugin(StubContext())
                plugin._groups = [{"target_umo": target}]
                plugin._settings.update({"enabled": True, "subscriptions": [rule]})
                plugin._fetch_weather_with_fallback = AsyncMock(
                    return_value=("api", (_forecast("臺北市", source="api"),))
                )
                plugin._deliver_text = AsyncMock(
                    return_value=(status == "success", None)
                )
                key = service.delivery_key(slot.key, target, "text")
                plugin._delivery_status[key] = {"status": status}
                with patch.object(service, "due_forecast_slots", return_value=[slot]):
                    await plugin._send_due_forecasts()
                plugin._deliver_text.assert_awaited_once()
                message = plugin._deliver_text.await_args.args[2]
                self.assertIn("臺北市", message)
                self.assertIn("暫未取得預報：高雄市", message)
                closed = plugin._source_state["forecast_slots"][slot.key]
                self.assertEqual("sent_at" in closed, status == "success")
                self.assertEqual("closed_at" in closed, status == "unconfirmed")
                callback = plugin._deliver_text.await_args.kwargs["still_subscribed"]
                with patch.object(service, "due_forecast_slots", return_value=[slot]):
                    self.assertTrue(callback())
                plugin._settings["enabled"] = False
                self.assertFalse(callback())

    async def test_auto_forecast_rechecks_rule_after_weather_fetch(self):
        target = "qq:group:100"
        rule = dict(_subscription(target), forecast_enabled=True)
        slot = service.ForecastSlot("2026-12-20", "07:30", "slot:group")
        for change in ("disabled", "removed", "edited"):
            with self.subTest(change=change):
                plugin = main.CWAAlertPlugin(StubContext())
                plugin._groups = [{"target_umo": target}]
                plugin._settings.update({"enabled": True, "subscriptions": [rule]})

                async def fetch(cities):
                    if change == "removed":
                        plugin._groups = []
                    elif change == "disabled":
                        plugin._settings["enabled"] = False
                    else:
                        plugin._settings["subscriptions"] = [
                            dict(rule, cities=["高雄市"])
                        ]
                    return "rss", (_forecast(cities[0]),)

                plugin._fetch_weather_with_fallback = fetch
                plugin._deliver_text = AsyncMock()
                with patch.object(service, "due_forecast_slots", return_value=[slot]):
                    await plugin._send_due_forecasts()
                plugin._deliver_text.assert_not_awaited()
                self.assertEqual(plugin._source_state["forecast_slots"], {})

    async def test_failed_city_does_not_block_other_scheduled_group(self) -> None:
        successful_target = "qq:group:success"
        waiting_target = "qq:group:waiting"
        successful_rule = service.normalize_subscription(
            {
                "target_umo": successful_target,
                "cities": ["新北市"],
                "forecast_enabled": True,
                "forecast_times": ["07:30"],
                "alert_types": ["rain"],
            }
        )
        waiting_rule = service.normalize_subscription(
            {
                "target_umo": waiting_target,
                "cities": ["臺北市"],
                "forecast_enabled": True,
                "forecast_times": ["07:30"],
                "alert_types": ["rain"],
            }
        )
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        plugin._settings["enabled"] = True
        plugin._groups = [
            {"target_umo": successful_target},
            {"target_umo": waiting_target},
        ]
        plugin._settings["subscriptions"] = [successful_rule, waiting_rule]
        plugin._fetch_weather_with_fallback = AsyncMock(
            return_value=("rss", (_forecast("新北市"),))
        )
        plugin._send_text = AsyncMock(return_value=(True, None))

        def due_slots(subscription: dict[str, Any], sent: Any) -> list[Any]:
            del sent
            target = subscription["target_umo"]
            return [service.ForecastSlot("2026-07-12", "07:30", f"slot:{target}")]

        with patch.object(service, "due_forecast_slots", side_effect=due_slots):
            await plugin._send_due_forecasts()

        plugin._send_text.assert_awaited_once()
        self.assertEqual(plugin._send_text.await_args.args[0], successful_target)
        slots = plugin._source_state["forecast_slots"]
        self.assertIn(f"slot:{successful_target}", slots)
        self.assertNotIn(f"slot:{waiting_target}", slots)

    async def test_old_earthquake_is_not_replayed_to_new_subscription(self) -> None:
        target = "qq:group:100"
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        plugin._settings["subscriptions"] = [
            _subscription(target, "significant_earthquake")
        ]
        _enable_alerts(plugin)
        old_timestamp = (
            datetime.now(timezone.utc) - main.timedelta(minutes=20)
        ).isoformat()
        event = main.AlertEvent(
            source="api",
            category="significant_earthquake",
            title="顯著有感地震報告",
            description="官方地震報告內容。",
            published_at=old_timestamp,
            effective_at=old_timestamp,
            expires_at="",
            areas=("臺北市",),
            link="https://www.cwa.gov.tw/",
            official_id="old-earthquake",
            bulletin_no="",
            is_cancellation=False,
        )
        plugin._send_text = AsyncMock(return_value=(True, None))

        await plugin._dispatch_alert_events([event], baseline_only=False)

        plugin._send_text.assert_not_awaited()


class ManualMediaTests(unittest.IsolatedAsyncioTestCase):
    """Verify on-demand delivery independently of automatic alerts."""

    async def test_no_active_typhoon_sends_maps_and_pdf_to_requesting_group(
        self,
    ) -> None:
        context = StubContext()
        context.platforms["qq"] = StubPlatform("aiocqhttp")
        plugin = main.CWAAlertPlugin(context)
        plugin._settings.update({"enabled": False, "source_mode": "rss"})
        target = "qq:group:100"
        plugin._groups = [{"target_umo": target}, {"target_umo": "qq:group:200"}]
        event = StubEvent(target)

        async def download(url: str, directory: Path, name: str, **kwargs: Any) -> Path:
            self.assertIsNone(kwargs["modified_since"])
            path = directory / (name + Path(url).suffix)
            path.write_bytes(b"fixture")
            return path

        plugin._client = SimpleNamespace(
            active_typhoon_issued_at=AsyncMock(return_value=None),
            latest_tsunami_report=AsyncMock(
                side_effect=main.CWAClientError("查詢失敗。")
            ),
            fetch_api_alerts=AsyncMock(),
            download_official_media=AsyncMock(side_effect=download),
        )
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(plugin, "_temp_directory", return_value=Path(temp_dir)),
        ):
            await plugin.cwa_media(event)
            self.assertEqual(list(Path(temp_dir).iterdir()), [])

        plugin._client.fetch_api_alerts.assert_not_awaited()
        self.assertEqual(
            {
                call.args[0]
                for call in plugin._client.download_official_media.await_args_list
            },
            {
                main.STATIC_MEDIA[key]
                for key in ("rain_warning_map", "rain_forecast", "typhoon_pdf")
            },
        )
        self.assertEqual([umo for umo, _ in context.sent], [target] * 2)
        self.assertIn("不作現行警報使用", context.sent[0][1].chain[0].name)
        parts = context.sent[1][1].parts
        self.assertEqual([kind for kind, _ in parts], ["text", "image", "image"])
        self.assertIn("略過警報單與動態圖", parts[0][1])
        self.assertIn("無法查詢海嘯圖資", parts[0][1])
        self.assertEqual(event.sent, [])
        self.assertEqual(len(plugin._delivery_status), 4)
        self.assertFalse(plugin._seen_events)

    async def test_latest_earthquake_and_active_typhoon_continue_after_failure(
        self,
    ) -> None:
        context = StubContext()
        context.platforms["work"] = StubPlatform("wecom_ai_bot")
        plugin = main.CWAAlertPlugin(context)
        plugin._settings["api_key"] = "test-key"
        target = "work:group:100"
        plugin._groups = [{"target_umo": target}]
        event = StubEvent(target)
        local = datetime.now(service.TAIPEI_TIMEZONE).replace(tzinfo=None)
        older = replace(
            _alert(category="significant_earthquake"),
            published_at=(local - timedelta(days=4)).isoformat(),
            report_image="https://scweb.cwa.gov.tw/older.png",
        )
        latest = replace(
            _alert(category="local_earthquake"),
            published_at=(local - timedelta(days=2)).isoformat(),
            report_image="https://scweb.cwa.gov.tw/latest.png",
            shakemap_image="https://scweb.cwa.gov.tw/shakemap.png",
        )

        async def download(url: str, directory: Path, name: str, **kwargs: Any) -> Path:
            if url == main.STATIC_MEDIA["rain_warning_map"]:
                raise main.CWAClientError("圖資目前無法下載。")
            if "typhoon" in url:
                self.assertEqual(
                    kwargs["modified_since"],
                    local.replace(tzinfo=service.TAIPEI_TIMEZONE)
                    - timedelta(minutes=5),
                )
            path = directory / (name + Path(url).suffix)
            path.write_bytes(b"fixture")
            return path

        plugin._client = SimpleNamespace(
            active_typhoon_issued_at=AsyncMock(return_value=local),
            latest_tsunami_report=AsyncMock(return_value="11500802"),
            fetch_api_alerts=AsyncMock(return_value=(latest, older)),
            download_official_media=AsyncMock(side_effect=download),
        )
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(plugin, "_temp_directory", return_value=Path(temp_dir)),
            patch.object(main.logger, "warning", new_callable=Mock) as warning,
        ):
            await plugin.cwa_media(event)
            self.assertEqual(list(Path(temp_dir).iterdir()), [])

        warning.assert_called()
        plugin._client.fetch_api_alerts.assert_awaited_once_with(
            ("E-A0015-001", "E-A0016-001")
        )
        downloaded = [
            call.args[0]
            for call in plugin._client.download_official_media.await_args_list
        ]
        self.assertNotIn(older.report_image, downloaded)
        self.assertIn(latest.report_image, downloaded)
        self.assertIn(latest.shakemap_image, downloaded)
        self.assertIn(main.TYPHOON_BULLETIN_URL, downloaded)
        self.assertIn(main.STATIC_MEDIA["typhoon_track"], downloaded)
        self.assertTrue(
            set(main.tsunami_media_urls("11500802").values()) <= set(downloaded)
        )
        self.assertEqual(len(context.sent), 1)
        parts = context.sent[0][1].parts
        self.assertGreater(len(parts), 1)
        self.assertIn(main.STATIC_MEDIA["typhoon_pdf"], parts[0][1])
        self.assertIn("圖資目前無法下載", parts[0][1])
        self.assertEqual(event.sent, [])

    async def test_manual_sections_send_only_requested_images_in_one_message(
        self,
    ) -> None:
        context = StubContext()
        context.platforms["qq"] = StubPlatform("aiocqhttp")
        plugin = main.CWAAlertPlugin(context)
        target = "qq:group:100"
        plugin._groups = [{"target_umo": target}]
        satellite_url = (
            "https://www.cwa.gov.tw/Data/satellite/LCC_IR1_CR_1000/"
            "LCC_IR1_CR_1000-2026-11-30-12-20.jpg"
        )

        async def download(url: str, directory: Path, name: str, **kwargs: Any) -> Path:
            path = directory / (name + Path(url).suffix)
            path.write_bytes(b"fixture")
            return path

        plugin._client = SimpleNamespace(
            active_typhoon_issued_at=AsyncMock(),
            latest_tsunami_report=AsyncMock(return_value="11500802"),
            latest_satellite_image=AsyncMock(
                return_value=(satellite_url, datetime(2026, 11, 30, 12, 20))
            ),
            fetch_api_alerts=AsyncMock(),
            download_official_media=AsyncMock(side_effect=download),
        )
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(plugin, "_temp_directory", return_value=Path(temp_dir)),
        ):
            await plugin.cwa_media(StubEvent(target), "海嘯")
            await plugin.cwa_media(StubEvent(target), "觀測")
            self.assertFalse(list(Path(temp_dir).iterdir()))

        plugin._client.fetch_api_alerts.assert_not_awaited()
        plugin._client.active_typhoon_issued_at.assert_not_awaited()
        self.assertEqual([umo for umo, _ in context.sent], [target, target])
        self.assertEqual(
            [
                call.args[0]
                for call in plugin._client.download_official_media.await_args_list
            ],
            [
                *main.tsunami_media_urls("11500802").values(),
                main.STATIC_MEDIA["radar_composite"],
                satellite_url,
            ],
        )
        for _, message in context.sent:
            self.assertEqual(
                [kind for kind, _ in message.parts], ["text", "image", "image"]
            )
        self.assertIn("海嘯歷史報文：115008 第 2 報", context.sent[0][1].parts[0][1])
        self.assertIn("2026/11/30 12:20", context.sent[1][1].parts[0][1])

    async def test_rejects_private_and_unregistered_groups(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        with patch.object(plugin, "_send_latest_media", new_callable=AsyncMock) as send:
            for scene, expected in (
                (StubMessageType.FRIEND_MESSAGE, "只能在群組中使用"),
                (StubMessageType.GROUP_MESSAGE, "尚未登記"),
            ):
                event = StubEvent("qq:group:100", message_type=scene)
                await plugin.cwa_media(event)
                self.assertIn(expected, event.last_text())
            send.assert_not_awaited()


class CombinedAlertTests(unittest.IsolatedAsyncioTestCase):
    """Verify per-group opt-in and text-first fallbacks."""

    async def test_tsunami_attaches_only_selected_same_report_image(self) -> None:
        context = StubContext()
        context.platforms["qq"] = StubPlatform("aiocqhttp")
        plugin = main.CWAAlertPlugin(context)
        selected, text_only = "qq:group:100", "qq:group:200"
        plugin._settings["subscriptions"] = [
            {
                **_subscription(selected, "tsunami"),
                "media_types": ["tsunami_bulletin"],
            },
            _subscription(text_only, "tsunami"),
        ]

        _enable_alerts(plugin)

        async def download(url: str, directory: Path, name: str, **kwargs: Any) -> Path:
            self.assertIsNone(kwargs["modified_since"])
            path = directory / (name + Path(url).suffix)
            path.write_bytes(b"fixture")
            return path

        media = AsyncMock(side_effect=download)
        plugin._client = SimpleNamespace(download_official_media=media)
        event = replace(
            _alert(category="tsunami", title="海嘯消息"),
            tsunami_report="11500802",
        )
        unmatched = replace(event, title="另一份海嘯消息", tsunami_report="")
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(plugin, "_temp_directory", return_value=Path(temp_dir)),
        ):
            await plugin._dispatch_alert_events([event, unmatched], baseline_only=False)
            self.assertFalse(list(Path(temp_dir).iterdir()))

        media.assert_awaited_once()
        self.assertEqual(
            media.await_args.args[0],
            main.tsunami_media_urls("11500802")["tsunami_bulletin"],
        )
        self.assertEqual(len(context.sent), 4)
        for target in (text_only, selected):
            messages = [chain for umo, chain in context.sent if umo == target]
            self.assertEqual(len(messages), 2)
            for report in (event, unmatched):
                (message,) = [
                    chain
                    for chain in messages
                    if chain.parts[0] == ("text", service.format_alert_event(report))
                ]
                expected = (
                    ["text", "image"]
                    if target == selected and report is event
                    else ["text"]
                )
                self.assertEqual([part for part, _ in message.parts], expected)

    async def test_rain_images_share_one_message_and_are_never_backfilled(self) -> None:
        context = StubContext()
        context.platforms["qq"] = StubPlatform("aiocqhttp")
        plugin = main.CWAAlertPlugin(context)
        selected, text_only = "qq:group:100", "qq:group:200"
        plugin._settings["subscriptions"] = [
            {
                **_subscription(selected, "rain"),
                "media_types": ["rain_warning_map", "rain_forecast"],
            },
            {**_subscription(text_only, "rain"), "media_types": []},
        ]
        _enable_alerts(plugin)
        event = _alert(category="rain", title="大雨特報")

        async def download(url: str, directory: Path, name: str, **kwargs: Any) -> Path:
            self.assertIsNotNone(kwargs["modified_since"])
            self.assertEqual([target for target, _ in context.sent], [text_only])
            path = directory / (name + Path(url).suffix)
            path.write_bytes(b"fixture")
            return path

        media = AsyncMock(side_effect=download)
        plugin._client = SimpleNamespace(download_official_media=media)
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(plugin, "_temp_directory", return_value=Path(temp_dir)),
        ):
            await plugin._dispatch_alert_events([event, event], baseline_only=False)
            await plugin._dispatch_alert_events([event], baseline_only=False)
            self.assertEqual(list(Path(temp_dir).iterdir()), [])

        self.assertEqual([target for target, _ in context.sent], [text_only, selected])
        self.assertEqual([kind for kind, _ in context.sent[0][1].parts], ["text"])
        self.assertEqual(
            [kind for kind, _ in context.sent[1][1].parts], ["text", "image", "image"]
        )
        self.assertEqual(media.await_count, 2)

    async def test_typhoon_pdf_sends_separately_or_uses_inline_link(self) -> None:
        context = StubContext()
        context.platforms["qq"] = StubPlatform("aiocqhttp")
        context.platforms["work"] = StubPlatform("wecom_ai_bot")
        plugin = main.CWAAlertPlugin(context)
        target = "qq:group:100"
        link_only = "work:group:200"
        image_only = "qq:group:300"
        plugin._settings["subscriptions"] = [
            {
                **_subscription(target, "typhoon"),
                "media_types": ["typhoon_bulletin", "typhoon_pdf"],
            },
            {
                **_subscription(link_only, "typhoon"),
                "media_types": ["typhoon_bulletin", "typhoon_pdf"],
            },
            {
                **_subscription(image_only, "typhoon"),
                "media_types": ["typhoon_bulletin"],
            },
        ]
        _enable_alerts(plugin)
        event = _alert(title="颱風")
        site_time = datetime.fromisoformat(event.published_at).astimezone(
            service.TAIPEI_TIMEZONE
        )

        async def download(url: str, directory: Path, name: str, **kwargs: Any) -> Path:
            self.assertIsNotNone(kwargs["modified_since"])
            path = directory / (name + Path(url).suffix)
            path.write_bytes(b"fixture")
            return path

        plugin._client = SimpleNamespace(
            active_typhoon_issued_at=AsyncMock(
                return_value=site_time.replace(tzinfo=None)
            ),
            download_official_media=AsyncMock(side_effect=download),
        )
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(plugin, "_temp_directory", return_value=Path(temp_dir)),
        ):
            await plugin._dispatch_alert_events([event], baseline_only=False)
            await plugin._dispatch_alert_events([event], baseline_only=False)
            await plugin._dispatch_alert_events(
                [replace(event, title="解除颱風警報", is_cancellation=True)],
                baseline_only=False,
            )
        self.assertEqual(plugin._client.download_official_media.await_count, 2)
        self.assertEqual(len(context.sent), 7)
        pdf = main.STATIC_MEDIA["typhoon_pdf"]
        for group in (target, link_only, image_only):
            messages = [chain for umo, chain in context.sent if umo == group]
            self.assertEqual(len(messages), 3 if group == target else 2)
            parts = messages[0].parts
            self.assertEqual([kind for kind, _ in parts], ["text", "image"])
            self.assertEqual(pdf in parts[0][1], group == link_only)
            if group == target:
                self.assertTrue(messages[1].chain[0].name.endswith(".pdf"))
                self.assertEqual(messages[1].parts, [])
            chain = messages[-1]
            self.assertIn("解除", chain.parts[0][1])
            self.assertEqual([kind for kind, _ in chain.parts], ["text"])
            self.assertNotIn(pdf, chain.parts[0][1])

    async def test_download_failure_sends_text_without_later_image(self) -> None:
        context = StubContext()
        context.platforms["qq"] = StubPlatform("aiocqhttp")
        plugin = main.CWAAlertPlugin(context)
        target = "qq:group:100"
        plugin._settings["subscriptions"] = [
            {**_subscription(target, "rain"), "media_types": ["rain_forecast"]},
        ]
        _enable_alerts(plugin)
        event = _alert(category="rain")
        media = AsyncMock(side_effect=main.CWAClientError("圖片下載失敗"))
        plugin._client = SimpleNamespace(download_official_media=media)

        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(plugin, "_temp_directory", return_value=Path(temp_dir)),
            patch.object(main.logger, "warning", new_callable=Mock) as warning,
        ):
            await plugin._dispatch_alert_events([event], baseline_only=False)
            await plugin._dispatch_alert_events([event], baseline_only=False)

        warning.assert_called()
        media.assert_awaited_once()
        self.assertEqual(len(context.sent), 1)
        self.assertEqual([kind for kind, _ in context.sent[0][1].parts], ["text"])
        fingerprint = service.event_fingerprint(event)
        key = service.delivery_key(fingerprint, target, "rain_forecast")
        self.assertEqual(plugin._delivery_status[key]["error"], "圖片下載失敗")

    async def test_rejected_mixed_send_falls_back_to_text(self) -> None:
        context = StubContext()
        context.platforms["qq"] = StubPlatform("aiocqhttp")
        context.send_results = [RuntimeError("平台拒絕圖片"), True]
        plugin = main.CWAAlertPlugin(context)
        mixed = []
        with patch.object(main.logger, "warning", new_callable=Mock) as warning:
            succeeded, error = await plugin._deliver_text(
                "event",
                "qq:group:100",
                "測試訊息",
                "測試",
                kind="rain",
                images=[Path("test.png")],
                mixed=mixed,
            )
        warning.assert_called()
        self.assertTrue(succeeded)
        self.assertIsNone(error)
        self.assertEqual(mixed, [(False, "平台拒絕圖片")])
        self.assertEqual(
            [[kind for kind, _ in chain.parts] for _, chain in context.sent],
            [["text", "image"], ["text"]],
        )

    async def test_timed_out_image_does_not_discard_a_ready_image(self) -> None:
        context = StubContext()
        context.platforms["qq"] = StubPlatform("aiocqhttp")
        plugin = main.CWAAlertPlugin(context)
        target = "qq:group:100"
        plugin._settings["subscriptions"] = [
            {
                **_subscription(target, "rain"),
                "media_types": ["rain_warning_map", "rain_forecast"],
            },
        ]
        _enable_alerts(plugin)
        event = _alert(category="rain")

        async def download(url: str, directory: Path, name: str, **kwargs: Any) -> Path:
            if url == main.STATIC_MEDIA["rain_warning_map"]:
                await asyncio.Event().wait()
            return directory / f"{name}.png"

        plugin._client = SimpleNamespace(download_official_media=download)
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(plugin, "_temp_directory", return_value=Path(temp_dir)),
            patch.object(main, "ALERT_MEDIA_TIMEOUT_SECONDS", 0.01),
            patch.object(main.logger, "warning", new_callable=Mock) as warning,
        ):
            await plugin._dispatch_alert_events([event], baseline_only=False)
        warning.assert_called()
        self.assertEqual(len(context.sent), 1)
        self.assertEqual(
            [kind for kind, _ in context.sent[0][1].parts], ["text", "image"]
        )
        key = service.delivery_key(
            service.event_fingerprint(event), target, "rain_warning_map"
        )
        self.assertIn("逾時", plugin._delivery_status[key]["error"])

    async def test_partial_text_retry_does_not_repeat_images_or_pdf(self) -> None:
        context = StubContext()
        context.platforms["qq"] = StubPlatform("aiocqhttp")
        context.send_results = [True, False, True]
        plugin = main.CWAAlertPlugin(context)
        target = "qq:group:100"
        text = "甲" * 1500 + "\n\n" + "乙" * 600
        pdf = main.STATIC_MEDIA["typhoon_pdf"]
        with patch.object(main.asyncio, "sleep", new_callable=AsyncMock):
            ok, _ = await plugin._deliver_text(
                "event",
                target,
                text,
                "測試",
                kind="typhoon",
                images=[Path("test.png")],
                pdf_url=pdf,
                refresh=True,
            )
            self.assertFalse(ok)
            ok, _ = await plugin._deliver_text(
                "event",
                target,
                text,
                "測試",
                kind="typhoon",
                refresh=True,
            )
        self.assertTrue(ok)
        self.assertIn(pdf, context.sent[0][1].parts[0][1])
        self.assertEqual(context.sent[-1][1].parts, [("text", "乙" * 600)])


class AlertReliabilityTests(unittest.IsolatedAsyncioTestCase):
    """Exercise routing and delivery decisions using the real scheduler helpers."""

    def setUp(self) -> None:
        self.context = StubContext()
        self.context.platforms["qq"] = StubPlatform("aiocqhttp")
        self.plugin = main.CWAAlertPlugin(self.context)
        self.target = "qq:group:101"
        self.rule = _subscription(self.target, "rain", "tsunami", "typhoon")
        self.plugin._settings["subscriptions"] = [self.rule]
        _enable_alerts(self.plugin)
        self.event = _alert(category="rain", title="豪雨特報")
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.object(self.plugin, "_temp_directory", return_value=Path(directory))
        )

    async def dispatch(self, *events: Any) -> None:
        await self.plugin._dispatch_alert_events(
            events or (self.event,), baseline_only=False
        )

    def record(self, part: str = "text") -> dict[str, Any]:
        key = service.delivery_key(
            service.event_fingerprint(self.event), self.target, part
        )
        return self.plugin._delivery_status[key]

    def make_due(self) -> None:
        self.record()["last_attempt_at"] = (
            datetime.now(timezone.utc) - timedelta(seconds=65)
        ).isoformat()

    async def test_delivery_detail_records_alert_source(self) -> None:
        self.event = replace(self.event, dataset_id="W-C0033-002")
        self.context.send_results = [False, True]
        await self.dispatch()
        self.assertEqual(self.record()["dataset_id"], "W-C0033-002")
        self.make_due()
        await self.plugin._retry_pending_alerts()

        record = self.record()
        self.assertEqual(record["status"], "success")
        self.assertEqual(record["source"], "api")
        summary = (await self.plugin.page_state()).body["delivery_status"][0]
        STUB_REQUEST.payload = {"id": summary["id"]}
        detail = (await self.plugin.page_delivery_detail()).body["record"]
        self.assertEqual(detail["source"], "api")
        self.assertEqual(detail["dataset_id"], "W-C0033-002")

    async def test_cold_warning_same_message_with_different_hidden_fields_sends_once(
        self,
    ) -> None:
        self.plugin._settings["subscriptions"] = [_subscription(self.target, "cold")]
        cold = replace(
            _alert(category="cold", title="低溫特報"),
            description="未來幾日寒流影響，天氣非常寒冷。",
            dataset_id="W-C0033-004",
            published_at="2026-12-26T04:34:38+08:00",
            issue_at="2026-12-26T04:34:38+08:00",
            areas=("臺北市",),
            display_areas=("臺北市",),
        )
        duplicate = replace(
            cold,
            official_id="different-record",
            bulletin_no="1",
            areas=("臺北市", "新北市"),
            display_areas=("臺北市",),
        )
        self.assertEqual(
            service.format_alert_event(cold), service.format_alert_event(duplicate)
        )

        await self.dispatch(cold, duplicate)

        self.assertEqual(len(self.context.sent), 1)

    async def test_cold_warning_republish_is_suppressed_but_content_update_sends(
        self,
    ) -> None:
        self.plugin._settings["subscriptions"] = [_subscription(self.target, "cold")]
        cold = replace(
            _alert(category="cold", title="低溫特報"),
            description="26日、27日寒流影響，中部以北天氣非常寒冷。",
            dataset_id="W-C0033-004",
            published_at="2026-12-26T04:34:38+08:00",
            issue_at="2026-12-26T04:34:38+08:00",
        )
        # Two independently identified records in a single batch can render the
        # same warning. This duplicate has a different CAP message type and ID.
        await self.dispatch(cold, replace(cold, official_id="dup", msg_type="update"))
        self.assertEqual(len(self.context.sent), 1)
        await self.dispatch(
            replace(
                cold,
                published_at="2026-12-26T06:53:36+08:00",
                issue_at="2026-12-26T06:53:36+08:00",
            )
        )
        self.assertEqual(len(self.context.sent), 1)
        updated = replace(
            cold,
            published_at="2026-12-26T10:53:31+08:00",
            issue_at="2026-12-26T10:53:31+08:00",
            description="26日、27日寒流影響，中部以北、東部天氣非常寒冷。",
        )
        await self.dispatch(updated)
        self.assertEqual(len(self.context.sent), 2)

        await self.dispatch(
            replace(
                updated,
                published_at="2026-12-26T11:00:00+08:00",
                issue_at="2026-12-26T11:00:00+08:00",
                is_cancellation=True,
            )
        )
        await self.dispatch(
            replace(
                updated,
                published_at="2026-12-26T12:00:00+08:00",
                issue_at="2026-12-26T12:00:00+08:00",
            )
        )
        self.assertEqual(len(self.context.sent), 4)

    async def test_disabled_during_fetch_does_not_send(self):
        async def fetch():
            self.plugin._settings["enabled"] = False
            return [self.event]

        self.plugin._settings.update(source_mode="api", api_key="test-key")
        self.plugin._client = SimpleNamespace(fetch_api_alerts=fetch)
        await self.plugin._poll_alerts()
        self.assertEqual(self.context.sent, [])
        self.assertEqual(self.plugin._delivery_status, {})

    async def test_rules_rechecked_after_media_download(self):
        self.rule["media_types"] = ["rain_forecast"]
        other = "qq:group:202"
        self.plugin._settings["subscriptions"].append(dict(self.rule, target_umo=other))
        _enable_alerts(self.plugin)

        async def fetch(*args):
            self.plugin._groups = [{"target_umo": other}]
            self.plugin._settings["subscriptions"] = [
                self.rule,
                _subscription(other, "rain"),
            ]
            return {"rain_forecast": (Path("test.png"), None)}

        self.plugin._collect_alert_media = fetch
        await self.dispatch()
        self.assertEqual([target for target, _ in self.context.sent], [other])
        self.assertEqual([name for name, _ in self.context.sent[0][1].parts], ["text"])

    async def test_qq_wrapped_timeout_does_not_fall_back_or_repeat(self):
        self.context.send_results = [
            RuntimeError("ActionFailed: Timeout: NTEvent sendMsg")
        ]
        self.rule["media_types"] = ["rain_forecast"]
        self.plugin._collect_alert_media = AsyncMock(
            return_value={"rain_forecast": (Path("test.png"), None)}
        )
        await self.dispatch()
        self.make_due()
        await self.dispatch()
        await self.plugin._retry_pending_alerts()
        self.assertEqual(len(self.context.sent), 1)
        self.assertEqual(
            [name for name, _ in self.context.sent[0][1].parts], ["text", "image"]
        )
        for part in ("text", "rain_forecast"):
            self.assertEqual(self.record(part)["status"], "unconfirmed")
            self.assertNotIn("retry_alert", self.record(part))
        self.plugin._collect_alert_media.assert_awaited_once()

    async def test_unconfirmed_pdf_does_not_trigger_link_fallback(self):
        self.event = _alert()
        self.context.send_results = [True, TimeoutError()]
        self.rule["media_types"] = ["typhoon_pdf"]
        self.plugin._collect_alert_media = AsyncMock(
            return_value={"typhoon_pdf": (Path("test.pdf"), None)}
        )
        await self.dispatch()
        await self.dispatch()
        self.assertEqual(len(self.context.sent), 2)
        self.assertEqual(self.record()["status"], "success")
        self.assertEqual(self.record("typhoon_pdf")["status"], "unconfirmed")

    async def test_retry_resumes_snapshot_after_rss_item_disappears(self):
        self.event = replace(
            self.event, source="rss", description="甲" * 1400 + "\n\n" + "乙" * 650
        )
        self.context.send_results = [True, False, True]
        with patch.object(main.asyncio, "sleep", new_callable=AsyncMock):
            await self.dispatch()
            self.assertEqual(self.record()["content"]["accepted"], 1)
            self.assertEqual(self.record()["status"], "failed")
            await self.plugin._retry_pending_alerts()
            self.assertEqual(len(self.context.sent), 2)
            self.make_due()
            await self.plugin._dispatch_alert_events((), baseline_only=False)
            await self.plugin._retry_pending_alerts()
        self.assertEqual(len(self.context.sent), 3)
        self.assertEqual(self.context.sent[1][1].parts, self.context.sent[2][1].parts)
        self.assertNotIn("甲", self.context.sent[2][1].parts[0][1])
        self.assertEqual(self.record()["status"], "success")
        self.assertNotIn("retry_alert", self.record())

    async def test_stop_after_three_attempts_including_initial_send(self):
        self.context.send_results = [False] * 4
        await self.dispatch()
        for _ in range(4):
            self.make_due()
            await self.dispatch()
            await self.plugin._retry_pending_alerts()
        self.assertEqual(len(self.context.sent), 3)
        self.assertEqual(self.record()["attempts"], 3)
        self.assertNotIn("retry_alert", self.record())

    async def test_retry_window_applies_without_official_expiry(self):
        self.context.send_results = [False]
        await self.dispatch()
        self.make_due()
        self.record()["first_attempt_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=1)
        ).isoformat()
        await self.plugin._retry_pending_alerts()
        await self.dispatch()
        self.assertEqual(len(self.context.sent), 1)
        self.assertNotIn("retry_alert", self.record())

    async def test_expired_or_unsubscribed_reports_do_not_retry(self):
        for expired in (True, False):
            with self.subTest(expired=expired):
                self.event = _alert(
                    category="rain",
                    title=f"豪雨特報{int(expired)}",
                    official_id=f"rain-{expired}",
                )
                self.context.send_results = [False]
                await self.dispatch()
                self.make_due()
                if expired:
                    self.record()["retry_alert"]["expires_at"] = (
                        datetime.now(timezone.utc) - timedelta(seconds=1)
                    ).isoformat()
                else:
                    self.rule["enabled"] = False
                await self.plugin._retry_pending_alerts()
                self.assertEqual(self.record()["attempts"], 1)
                self.assertNotIn("retry_alert", self.record())

    async def test_cap_cancel_stops_original_but_not_neighboring_report(self):
        self.event = replace(
            self.event,
            official_id_kind="cap",
            cap_sender="test@example.com",
            issue_at=self.event.published_at,
            display_areas=("臺北市中正區",),
        )
        neighbor = replace(
            self.event, official_id="id-2", display_areas=("臺北市大同區",)
        )
        cancellation = replace(
            self.event,
            official_id="id-3",
            is_cancellation=True,
            msg_type="cancel",
            references=(
                (self.event.cap_sender, self.event.official_id, self.event.issue_at),
            ),
        )
        self.context.send_results = [False, True, True]
        await self.dispatch(self.event, neighbor)
        self.make_due()
        await self.dispatch(cancellation, self.event, neighbor)
        await self.plugin._retry_pending_alerts()
        self.assertEqual(len(self.context.sent), 3)
        self.assertEqual(
            self.context.sent[1][1].parts[0][1],
            service.format_alert_event(neighbor),
        )
        self.assertIn("解除", self.context.sent[2][1].parts[0][1])
        self.assertNotIn("retry_alert", self.record())
        self.assertEqual(len(self.plugin._seen_events), 3)

    async def test_preview_and_dispatch_share_identity_rules(self):
        report = replace(
            _alert(category="tsunami", title="海嘯消息"), tsunami_report="11500802"
        )
        rss = replace(
            report, source="rss", official_id="rss-id", description="同一報的精簡摘要"
        )
        second = replace(report, tsunami_report="11500803", description="另一報")
        events = (report, rss, second)
        self.plugin._fetch_alert_source = AsyncMock(return_value=events)
        STUB_REQUEST.payload = {"kind": "alerts", "source": "api", "rule": self.rule}
        preview = (await self.plugin.page_preview()).body
        self.assertEqual(self.plugin._seen_events, {})
        await self.dispatch(report)
        await self.dispatch(rss, second)
        self.assertEqual(len(self.context.sent), 2)
        self.assertEqual(
            preview["messages"],
            [message.parts[0][1] for _, message in self.context.sent],
        )

    async def test_slow_platform_does_not_hold_other_groups_or_duplicate(self):
        other = "qq:group:202"
        self.plugin._settings["subscriptions"].append(_subscription(other, "rain"))
        _enable_alerts(self.plugin)
        self.plugin._settings["subscriptions"][1]["media_types"] = ["rain_forecast"]
        slow_started = asyncio.Event()
        fast_received = asyncio.Event()
        slow_cancelled = asyncio.Event()
        self.plugin._collect_alert_media = AsyncMock(
            return_value={"rain_forecast": (Path("test.png"), None)}
        )

        async def send(target, chain):
            if target == self.target:
                slow_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    slow_cancelled.set()
            else:
                self.assertEqual([name for name, _ in chain.parts], ["text", "image"])
                await slow_started.wait()
                self.assertFalse(slow_cancelled.is_set())
                fast_received.set()
            return True

        self.context.send_message = AsyncMock(side_effect=send)
        with patch.object(main, "PLATFORM_SEND_TIMEOUT_SECONDS", 0.2):
            await self.dispatch()
        self.assertTrue(fast_received.is_set())
        self.assertTrue(slow_cancelled.is_set())
        self.assertEqual(self.record()["status"], "unconfirmed")
        self.assertEqual(self.context.send_message.await_count, 2)

    async def test_reference_only_cancel_does_not_publish_generic_warning(self):
        now = self.event.published_at
        self.event = replace(
            self.event,
            official_id_kind="cap",
            cap_sender="test@example.com",
            issue_at=now,
        )
        cancellation = replace(
            self.event,
            category="other",
            official_id="id-3",
            is_cancellation=True,
            msg_type="cancel",
            reference_only=True,
            references=((self.event.cap_sender, self.event.official_id, now),),
        )
        self.rule["alert_types"].append("other")
        self.context.send_results = [False]
        await self.dispatch()
        self.make_due()
        await self.dispatch(cancellation)
        await self.plugin._retry_pending_alerts()
        self.assertEqual(len(self.context.sent), 1)
        self.assertNotIn("retry_alert", self.record())

    async def test_same_group_receives_older_typhoon_before_newer_cancellation(self):
        old = replace(
            _alert(),
            published_at=(
                datetime.now(timezone.utc) - timedelta(minutes=2)
            ).isoformat(),
        )
        current = replace(_alert(title="海上颱風警報解除"), is_cancellation=True)
        other = "qq:group:202"
        self.rule["media_types"] = ["typhoon_bulletin"]
        self.plugin._settings["subscriptions"].append(_subscription(other, "typhoon"))
        _enable_alerts(self.plugin)

        async def collect(event, fingerprint, selected, path, latest):
            self.assertEqual(latest, datetime.fromisoformat(current.published_at))
            self.assertLess(datetime.fromisoformat(event.published_at), latest)
            await asyncio.sleep(0)
            return {}

        self.plugin._collect_alert_media = collect
        await self.dispatch(current, old)
        for group in (self.target, other):
            messages = [
                chain.parts[0][1]
                for target, chain in self.context.sent
                if target == group
            ]
            self.assertEqual(
                messages,
                [service.format_alert_event(old), service.format_alert_event(current)],
            )

    async def test_forecast_slots_do_not_interleave_in_one_group(self):
        subscription = dict(self.rule, forecast_enabled=True)
        self.plugin._settings["subscriptions"] = [subscription]
        first = service.ForecastSlot("2026-12-20", "07:30", "slot:first")
        second = service.ForecastSlot("2026-12-20", "07:40", "slot:second")
        self.plugin._fetch_weather_with_fallback = AsyncMock(
            return_value=("rss", (_forecast("臺北市"),))
        )
        began, finish = asyncio.Event(), asyncio.Event()
        sequence = []

        async def deliver(key, *args, **kwargs):
            sequence.append(f"{key}:1")
            if key == first.key:
                began.set()
                await finish.wait()
            sequence.append(f"{key}:2")
            return True, None

        self.plugin._deliver_text = deliver
        with patch.object(service, "due_forecast_slots", return_value=[second, first]):
            worker = asyncio.create_task(self.plugin._send_due_forecasts())
            try:
                await asyncio.wait_for(began.wait(), 1)
                await asyncio.sleep(0)
                self.assertEqual(sequence, [f"{first.key}:1"])
            finally:
                finish.set()
                await worker
        self.assertEqual(
            sequence, ["slot:first:1", "slot:first:2", "slot:second:1", "slot:second:2"]
        )


class PluginPageTests(unittest.IsolatedAsyncioTestCase):
    """Validate group previews, diagnostics and settings changes."""

    async def test_admin_service_notices_are_throttled_and_report_recovery(self) -> None:
        context = StubContext()
        context.platforms["qq"] = StubPlatform("aiocqhttp")
        plugin = main.CWAAlertPlugin(context)
        target = "qq:group:ops"
        plugin._groups = [{"target_umo": target}]
        plugin._settings.update(
            {
                "admin_notifications_enabled": True,
                "admin_notify_target_umo": target,
            }
        )

        await plugin._notify_admin_notice("警報輪詢", error="連線逾時")
        await plugin._notify_admin_notice("警報輪詢", error="連線仍逾時")
        await plugin._notify_admin_notice("警報輪詢", resolved=True)

        self.assertEqual(len(context.sent), 2)
        self.assertIn("氣象播報服務異常", context.sent[0][1].parts[0][1])
        self.assertIn("氣象播報服務恢復", context.sent[1][1].parts[0][1])

    async def test_subscription_template_can_be_saved_applied_and_deleted(self) -> None:
        context = StubContext()
        context.platforms["qq"] = StubPlatform("aiocqhttp")
        plugin = main.CWAAlertPlugin(context)
        targets = [
            {"id": "one", "target_umo": "qq:group:one"},
            {"id": "two", "target_umo": "qq:group:two"},
        ]
        plugin._groups = targets
        template = {
            "id": "template-1",
            "name": "北部天氣",
            "enabled": True,
            "cities": ["臺北市"],
            "forecast_enabled": True,
            "forecast_times": ["07:30"],
            "alert_types": ["rain"],
            "media_types": [],
            "weather_card_enabled": True,
        }
        STUB_REQUEST.payload = {"revision": 0, "template": template}
        saved = (await plugin.page_save_template()).body
        self.assertTrue(saved["ok"])
        self.assertEqual(plugin._settings["revision"], 1)
        STUB_REQUEST.payload = {
            "revision": 1,
            "template_id": "template-1",
            "target_ids": ["one", "two"],
        }
        applied = (await plugin.page_apply_template()).body
        self.assertEqual(applied["applied_count"], 2)
        self.assertEqual(
            [rule["target_umo"] for rule in plugin._settings["subscriptions"]],
            ["qq:group:one", "qq:group:two"],
        )
        self.assertTrue(plugin._settings["subscriptions"][1]["weather_card_enabled"])
        STUB_REQUEST.payload = {"revision": 2, "template_id": "template-1"}
        deleted = (await plugin.page_delete_template()).body
        self.assertEqual(deleted["templates"], [])

    async def test_diagnose_does_not_fetch_when_global_broadcast_is_disabled(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        target = {"id": "one", "target_umo": "qq:group:one"}
        plugin._groups = [target]
        plugin._settings["subscriptions"] = [_subscription(target["target_umo"], "rain")]
        plugin._fetch_alert_source = AsyncMock()
        STUB_REQUEST.payload = {"target_id": "one"}

        response = (await plugin.page_diagnose()).body

        self.assertTrue(response["ok"])
        self.assertEqual(response["events"], [])
        self.assertIn("全域播報未啟用", response["checks"][0])
        plugin._fetch_alert_source.assert_not_awaited()

    async def test_rule_preview_uses_draft_filters_without_sending_or_saving(
        self,
    ) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        target = "qq:group:100"
        plugin._groups = [{"target_umo": target}]
        plugin._settings["subscriptions"] = [_subscription(target, "heat")]
        original = copy.deepcopy(plugin._settings)
        rain = _alert(category="rain", title="臺北市豪雨特報")
        local = replace(rain, areas=("花蓮縣",), title="花蓮縣豪雨特報")
        national = _alert(category="typhoon", title="海上颱風警報")
        expired = replace(
            local,
            title="過期特報",
            expires_at=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        )
        plugin._fetch_alert_source = AsyncMock(
            return_value=(
                rain,
                _alert(category="heat", title="高溫資訊"),
                expired,
                local,
                replace(local, official_id="duplicate", source="rss"),
                national,
            )
        )
        STUB_REQUEST.payload = {
            "kind": "alerts",
            "source": "api",
            "rule": {
                "target_umo": target,
                "cities": ["花蓮縣"],
                "alert_types": ["rain", "typhoon"],
            },
        }

        response = (await plugin.page_preview()).body

        self.assertTrue(response["ok"])
        self.assertEqual(
            response["messages"],
            [service.format_alert_event(local), service.format_alert_event(national)],
        )
        self.assertEqual(plugin._settings, original)
        self.assertEqual(plugin._seen_events, {})
        self.assertEqual(plugin._delivery_status, {})
        self.assertEqual(plugin._kv, {})
        self.assertEqual(plugin.context.sent, [])

    async def test_weather_preview_keeps_selection_order_and_names_missing_cities(
        self,
    ) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        north, south = _forecast("臺北市"), _forecast("高雄市")
        plugin._fetch_weather_source = AsyncMock(side_effect=[(north, south), (north,)])
        STUB_REQUEST.payload = {
            "kind": "weather",
            "source": "rss",
            "rule": {"target_umo": "qq:group:100", "cities": ["高雄市", "台北市"]},
        }

        response = (await plugin.page_preview()).body

        plugin._fetch_weather_source.assert_awaited_once_with(
            "rss", ["高雄市", "臺北市"], record_city_errors=False
        )
        self.assertTrue(response["ok"])
        self.assertEqual(
            response["messages"],
            [
                "\n\n".join(
                    service.format_weather_forecast(forecast)
                    for forecast in (south, north)
                )
            ],
        )
        incomplete = (await plugin.page_preview()).body
        self.assertTrue(incomplete["ok"])
        self.assertIn("臺北市", incomplete["messages"][0])
        self.assertIn("暫未取得預報：高雄市", incomplete["messages"][0])

    async def test_rss_preview_preserves_scheduled_weather_city_errors(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._source_state["last_weather_rss_city_errors"] = {"花蓮縣": "先前逾時"}
        before = copy.deepcopy(plugin._source_state)
        plugin._client = SimpleNamespace(
            api_key="",
            fetch_rss_weather=AsyncMock(
                side_effect=[_forecast("臺北市"), main.CWAClientError("預覽逾時")]
            ),
        )
        STUB_REQUEST.payload = {"kind": "weather", "source": "rss", "city": "臺北市"}
        self.assertTrue((await plugin.page_preview()).body["ok"])
        self.assertEqual(plugin._source_state, before)
        STUB_REQUEST.payload = {
            "kind": "weather",
            "source": "rss",
            "rule": {"target_umo": "qq:group:100", "cities": ["高雄市"]},
        }
        self.assertFalse((await plugin.page_preview()).body["ok"])
        self.assertEqual(plugin._source_state, before)

    async def test_current_preview_can_mix_sources_without_changing_health(self):
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings.update({"source_mode": "auto", "api_key": "test-key"})
        before = copy.deepcopy(plugin._source_state)
        north = _forecast("臺北市", source="api")
        south = _forecast("高雄市")
        plugin._client = SimpleNamespace(
            api_key="",
            fetch_api_weather=AsyncMock(return_value=(north,)),
            fetch_rss_weather=AsyncMock(return_value=south),
        )
        STUB_REQUEST.payload = {
            "kind": "weather",
            "source": "current",
            "rule": {"target_umo": "qq:group:100", "cities": ["高雄市", "臺北市"]},
        }
        preview = (await plugin.page_preview()).body
        self.assertEqual(preview["source"], "mixed")
        plugin._client.fetch_rss_weather.assert_awaited_once_with("高雄市")
        self.assertEqual(
            preview["messages"], [plugin._format_group_forecast((south, north))]
        )
        self.assertEqual(plugin._source_state, before)

    async def test_legacy_preview_payloads_still_accept_one_city_and_all_alerts(
        self,
    ) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        north = _forecast("臺北市")
        rain = _alert(category="rain", title="大雨特報")
        plugin._fetch_weather_source = AsyncMock(return_value=(north,))
        plugin._fetch_alert_source = AsyncMock(return_value=(rain,))
        STUB_REQUEST.payload = {"kind": "weather", "source": "rss", "city": "台北市"}
        weather = (await plugin.page_preview()).body
        self.assertEqual(weather["messages"], [service.format_weather_forecast(north)])
        STUB_REQUEST.payload = {"kind": "alerts", "source": "api"}
        alerts = (await plugin.page_preview()).body
        self.assertEqual(alerts["messages"], [service.format_alert_event(rain)])

    async def test_save_and_preview_guard_local_only_rules_without_cities(self) -> None:
        context = StubContext()
        context.platforms["qq"] = StubPlatform("aiocqhttp")
        plugin = main.CWAAlertPlugin(context)
        target = "qq:group:100"
        plugin._groups = [{"target_umo": target}]
        disabled = dict(_subscription(target, "rain"), cities=[], enabled=False)
        plugin._settings["subscriptions"] = [disabled]
        rule = dict(disabled, enabled=True)
        STUB_REQUEST.payload = {"revision": 0, "subscriptions": [rule]}
        response = await plugin.page_save_settings()
        self.assertEqual(response.status_code, 400)
        self.assertIn("縣市", response.body["message"])
        self.assertEqual(plugin._settings["subscriptions"], [disabled])
        self.assertEqual(plugin._kv, {})
        plugin._fetch_alert_source = AsyncMock(return_value=(_alert(),))
        STUB_REQUEST.payload = {"kind": "alerts", "rule": rule}
        preview = (await plugin.page_preview()).body
        self.assertFalse(preview["ok"])
        self.assertIn("縣市", preview["message"])
        plugin._fetch_alert_source.assert_not_awaited()

        rule["alert_types"] = ["rain", "typhoon"]
        STUB_REQUEST.payload = {"revision": 0, "subscriptions": [rule]}
        self.assertEqual((await plugin.page_save_settings()).status_code, 200)
        saved = plugin._kv[main.SETTINGS_KEY]["subscriptions"][0]
        self.assertEqual(saved["alert_types"], ["rain", "typhoon"])
        self.assertEqual(saved["cities"], [])

    async def test_unrelated_save_preserves_legacy_enabled_rule_without_cities(
        self,
    ) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        target = "qq:group:100"
        plugin._groups = [{"target_umo": target}]
        legacy = dict(_subscription(target, "rain"), cities=[])
        plugin._settings = plugin._load_settings({"subscriptions": [legacy]})
        self.assertEqual(plugin._settings["subscriptions"], [legacy])
        STUB_REQUEST.payload = dict(plugin._settings, poll_interval_seconds=180)
        self.assertEqual((await plugin.page_save_settings()).status_code, 200)
        saved = plugin._kv[main.SETTINGS_KEY]
        self.assertEqual(saved["subscriptions"], [legacy])
        self.assertEqual(saved["poll_interval_seconds"], 180)

    async def test_api_source_route_preserves_dataset_diagnostics(self) -> None:
        context = StubContext()
        plugin = main.CWAAlertPlugin(context)
        datasets = [
            {"id": "F-C0032-001", "status": "ok", "count": 22},
            {"id": "W-C0033-008", "status": "missing", "count": None},
            {"id": "W-C0033-010", "status": "error", "error": "連線逾時。"},
        ]
        result = {
            "ok": True,
            "source": "api",
            "count": 22,
            "partial": True,
            "datasets": datasets,
        }
        plugin._client = SimpleNamespace(
            api_key="", test_api=AsyncMock(return_value=result)
        )
        route = next(
            handler
            for path, handler, methods, _ in context.routes
            if path == f"/{main.PLUGIN_NAME}/source/test" and methods == ["POST"]
        )
        STUB_REQUEST.payload = {"source": "api"}
        response = (await route()).body
        self.assertEqual(response["datasets"], datasets)
        self.assertTrue(response["partial"])
        self.assertEqual(response["item_count"], 22)
        self.assertGreaterEqual(response["latency_ms"], 0)

    async def test_history_previews_delivered_chunks_and_retries_only_remaining(
        self,
    ) -> None:
        context = StubContext()
        context.platforms["qq"] = StubPlatform("aiocqhttp", proactive=True)
        context.send_results = [True, False, True]
        plugin = main.CWAAlertPlugin(context)
        target = "qq:group:history"
        text = "甲" * 1700 + "\n\n" + "乙" * 600
        result, _ = await plugin._deliver_text(
            "event", target, text, "測試", kind="weather"
        )
        self.assertFalse(result)
        summary = (await plugin.page_state()).body["delivery_status"][0]
        self.assertNotIn("content", summary)

        STUB_REQUEST.payload = {"id": summary["id"]}
        detail = (await plugin.page_delivery_detail()).body["record"]
        self.assertEqual(detail["content"]["accepted"], 1)
        self.assertEqual(detail["content"]["chunks"], service.split_message(text))

        result, _ = await plugin._deliver_text(
            "event", target, "下一輪更新", "測試", kind="weather"
        )
        self.assertTrue(result)
        expected_second_chunk = service.split_message(text)[1]
        self.assertEqual(context.sent[-1][1].parts, [("text", expected_second_chunk)])

    async def test_page_state_masks_api_key_and_returns_only_suffix(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        plugin._settings["api_key"] = "CWA-VERY-SECRET-1234"

        with patch.dict(os.environ, {}, clear=True):
            response = await plugin.page_state()

        public = response.body["settings"]
        self.assertNotIn("api_key", public)
        self.assertTrue(public["api_key_configured"])
        self.assertEqual(public["api_key_suffix"], "1234")
        self.assertNotIn("CWA-VERY-SECRET-1234", repr(response.body))

    async def test_save_rejects_stale_revision_without_mutating_settings(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        plugin._settings["revision"] = 7
        original = copy.deepcopy(plugin._settings)
        STUB_REQUEST.payload = {"revision": 6, "enabled": True}

        response = await plugin.page_save_settings()

        self.assertEqual(response.status_code, 409)
        self.assertIn("重新整理", response.body["message"])
        self.assertEqual(plugin._settings, original)

    async def test_concurrent_saves_allow_only_one_revision_winner(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        STUB_REQUEST.payload = {
            "revision": 0,
            "enabled": True,
            "source_mode": "rss",
            "poll_interval_seconds": 120,
            "subscriptions": [],
        }

        first, second = await asyncio.gather(
            plugin.page_save_settings(),
            plugin.page_save_settings(),
        )

        self.assertEqual(sorted((first.status_code, second.status_code)), [200, 409])
        self.assertEqual(plugin._settings["revision"], 1)

    async def test_save_preserves_disabled_rule_for_unregistered_group(self) -> None:
        plugin = main.CWAAlertPlugin(StubContext())
        plugin._settings = service.default_settings()
        STUB_REQUEST.payload = {
            "revision": 0,
            "enabled": False,
            "source_mode": "rss",
            "poll_interval_seconds": 120,
            "subscriptions": [
                {
                    "target_umo": "offline:group:retained",
                    "enabled": False,
                    "cities": ["臺北市"],
                    "forecast_enabled": True,
                    "forecast_times": ["07:30"],
                    "alert_types": ["rain"],
                }
            ],
        }

        response = await plugin.page_save_settings()

        self.assertEqual(response.status_code, 200)
        self.assertFalse(plugin._settings["subscriptions"][0]["enabled"])
        self.assertEqual(
            plugin._settings["subscriptions"][0]["target_umo"],
            "offline:group:retained",
        )


if __name__ == "__main__":
    unittest.main()
