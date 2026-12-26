from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4
from weakref import WeakValueDictionary

from astrbot.api import logger, star
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.platform import MessageType
from astrbot.api.web import error_response, json_response, request
from astrbot.core.message.components import File
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

from . import service
from .cwa_client import (
    API_DATASETS,
    CATEGORY_LOCAL_EARTHQUAKE,
    CATEGORY_SIGNIFICANT_EARTHQUAKE,
    CATEGORY_TSUNAMI,
    FILE_ALERT_FORMATS,
    STATIC_MEDIA,
    SUPPLEMENTAL_ALERT_DATASET_IDS,
    TYPHOON_BULLETIN_URL,
    AlertEvent,
    CWAAlertBatchError,
    CWAClient,
    CWAClientError,
    WeatherForecast,
    tsunami_media_urls,
)

PLUGIN_NAME = "astrbot_plugin_cwa_alert"
SETTINGS_KEY = "settings_v1"
GROUPS_KEY = "known_groups_v1"
SOURCE_STATE_KEY = "source_state_v1"
SEEN_EVENTS_KEY = "seen_events_v1"
DELIVERY_STATUS_KEY = "delivery_status_v1"
ALERT_MEDIA_TIMEOUT_SECONDS = 6
PLATFORM_SEND_TIMEOUT_SECONDS = 12
PLATFORM_SEND_CONCURRENCY = 4
SEND_UNCONFIRMED = "傳送逾時，尚未確認平台是否收到。"
SEND_SKIPPED = "設定已變更或警報已失效，停止這次自動傳送。"
ALERT_RETRY_SECONDS = 60
ALERT_RETRY_ATTEMPTS = 3
ALERT_RETRY_WINDOW = timedelta(minutes=10)
EARTHQUAKE_LOOKBACK_MINUTES = 15
ADMIN_NOTICE_COOLDOWN = timedelta(minutes=30)
COMPLETE_API_ALERT_POLL_KEY = "last_complete_api_alert_poll_started_at"


class CWAAlertPlugin(star.Star):
    """Broadcast CWA forecasts and alerts to registered AstrBot groups."""

    def __init__(self, context: star.Context, config: dict | None = None) -> None:
        """Initialize the plugin and register dashboard APIs.

        Args:
            context: AstrBot plugin context.
            config: Optional legacy plugin configuration.
        """
        super().__init__(context, config)
        self._settings: dict[str, Any] = service.default_settings()
        self._groups: list[dict[str, Any]] = []
        self._source_state: dict[str, Any] = service.default_source_state()
        self._seen_events: dict[str, Any] = {}
        self._delivery_status: dict[str, Any] = {}
        self._client: CWAClient | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._state_lock = asyncio.Lock()
        self._send_slots = asyncio.Semaphore(PLATFORM_SEND_CONCURRENCY)
        self._target_locks: WeakValueDictionary[str, asyncio.Lock] = (
            WeakValueDictionary()
        )
        self._runtime_state_lock = asyncio.Lock()
        self._manual_media_targets: set[str] = set()
        self._next_alert_poll_at = 0.0
        self._next_weather_attempt_at = 0.0
        self._started_at = datetime.now(service.TAIPEI_TIMEZONE)
        self._last_loop_error: str | None = None
        self._loop_errors: dict[str, str] = {}
        self._last_alert_poll_at: str | None = None
        self._register_web_apis()

    def _register_web_apis(self) -> None:
        """Register authenticated Plugin Page endpoints."""
        routes = (
            ("state", self.page_state, ["GET"], "讀取氣象播報狀態"),
            ("settings", self.page_save_settings, ["POST", "PUT"], "儲存氣象播報設定"),
            ("source/test", self.page_test_source, ["POST"], "測試中央氣象署資料來源"),
            ("preview", self.page_preview, ["POST"], "預覽氣象播報內容"),
            ("diagnose", self.page_diagnose, ["POST"], "診斷群組未播報原因"),
            ("templates/save", self.page_save_template, ["POST"], "儲存群組訂閱範本"),
            ("templates/apply", self.page_apply_template, ["POST"], "批次套用群組訂閱範本"),
            ("templates/delete", self.page_delete_template, ["POST"], "刪除群組訂閱範本"),
            (
                "delivery/detail",
                self.page_delivery_detail,
                ["POST"],
                "讀取傳送紀錄詳情",
            ),
            ("test-send", self.page_test_send, ["POST"], "傳送群組測試訊息"),
            ("targets/delete", self.page_delete_target, ["POST"], "移除已登記群組"),
            (
                "targets/<target_id>",
                self.page_delete_target,
                ["DELETE"],
                "移除已登記群組",
            ),
        )
        for suffix, handler, methods, description in routes:
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/{suffix}", handler, methods, description
            )

    async def initialize(self) -> None:
        """Load persisted state and start the scheduler supervisor."""
        if self._poll_task and not self._poll_task.done():
            logger.warning("中央氣象署播報排程已在執行，略過重複啟動。")
            return
        self._settings = self._load_settings(
            await self.get_kv_data(SETTINGS_KEY, service.default_settings())
        )
        self._groups = self._load_groups(await self.get_kv_data(GROUPS_KEY, []))
        source_state = await self.get_kv_data(
            SOURCE_STATE_KEY, service.default_source_state()
        )
        self._source_state = service.default_source_state()
        if isinstance(source_state, Mapping):
            self._source_state.update(dict(source_state))
        self._source_state.pop("pending_typhoon_images", None)
        self._last_alert_poll_at = self._source_state.get("last_alert_poll_at")
        seen_events = await self.get_kv_data(SEEN_EVENTS_KEY, {})
        delivery_status = await self.get_kv_data(DELIVERY_STATUS_KEY, {})
        self._seen_events = service.prune_seen_events(
            seen_events if isinstance(seen_events, Mapping) else {}
        )
        self._delivery_status = service.prune_delivery_status(
            delivery_status if isinstance(delivery_status, Mapping) else {}
        )
        self._client = CWAClient(api_key=service.effective_api_key(self._settings))
        self._poll_task = asyncio.create_task(
            self._poll_loop(), name=f"{PLUGIN_NAME}:poller"
        )

    async def terminate(self) -> None:
        """Stop background work, persist state, and close network resources."""
        task = self._poll_task
        self._poll_task = None
        if task and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        try:
            await self._persist_runtime_state()
        except Exception as exc:
            logger.error("儲存中央氣象署播報執行狀態失敗：%s", self._safe_error(exc))
        client = self._client
        self._client = None
        if client is not None:
            try:
                await client.close()
            except Exception as exc:
                logger.error(
                    "關閉中央氣象署網路工作階段失敗：%s", self._safe_error(exc)
                )
        temp_dir = self._temp_directory()
        if temp_dir.exists():
            for pattern in ("typhoon_*.png", "typhoon_*.part"):
                for path in temp_dir.glob(pattern):
                    with suppress(OSError):
                        path.unlink()

    def _load_settings(self, value: Any) -> dict[str, Any]:
        try:
            return service.normalize_settings(
                value if isinstance(value, Mapping) else {}
            )
        except service.ValidationError as exc:
            logger.error("氣象播報設定無效，已改用停用的預設值：%s", exc)
            return service.default_settings()

    def _load_groups(self, value: Any) -> list[dict[str, Any]]:
        try:
            return service.normalize_group_registry(value)
        except service.ValidationError as exc:
            logger.error("已登記群組資料無效，已使用空清單：%s", exc)
            return []

    def _client_instance(self) -> CWAClient:
        if self._client is None:
            self._client = CWAClient(api_key=service.effective_api_key(self._settings))
        self._client.api_key = service.effective_api_key(self._settings)
        return self._client

    def _temp_directory(self) -> Path:
        return Path(get_astrbot_temp_path()) / PLUGIN_NAME

    async def _persist_runtime_state(self) -> None:
        async with self._runtime_state_lock:
            await self.put_kv_data(SOURCE_STATE_KEY, self._source_state)
            await self.put_kv_data(SEEN_EVENTS_KEY, self._seen_events)
            await self.put_kv_data(DELIVERY_STATUS_KEY, self._delivery_status)

    async def _persist_source_state(self) -> None:
        async with self._runtime_state_lock:
            await self.put_kv_data(SOURCE_STATE_KEY, self._source_state)

    async def _persist_delivery_state(self) -> None:
        async with self._runtime_state_lock:
            await self.put_kv_data(DELIVERY_STATUS_KEY, self._delivery_status)

    async def _notify_admin_notice(
        self, key: str, *, error: str | None = None, resolved: bool = False
    ) -> None:
        """Send one throttled service alert to the configured operator group."""
        if not self._settings.get("admin_notifications_enabled"):
            return
        target = str(self._settings.get("admin_notify_target_umo") or "")
        if not target or not self._is_registered(target):
            return
        if self._validate_target_umo(target):
            return
        notices = self._source_state.setdefault("admin_notices", {})
        if not isinstance(notices, dict):
            notices = {}
            self._source_state["admin_notices"] = notices
        state = notices.get(key, {})
        if resolved:
            if not isinstance(state, Mapping) or not state.get("active"):
                return
            text = f"【氣象播報服務恢復】{key} 已恢復正常。"
            next_state = {"active": False, "resolved_at": datetime.now(timezone.utc).isoformat()}
        else:
            timestamp = datetime.now(timezone.utc)
            last_sent = self._parse_datetime(
                state.get("last_sent_at") if isinstance(state, Mapping) else None
            )
            if last_sent and timestamp - last_sent < ADMIN_NOTICE_COOLDOWN:
                return
            text = f"【氣象播報服務異常】{key}：{str(error or '未知錯誤')[:300]}"
            next_state = {
                "active": True,
                "last_sent_at": timestamp.isoformat(timespec="seconds"),
            }
        try:
            succeeded, _ = await self._platform_send(
                target, MessageChain().message(text).use_t2i(False)
            )
            if succeeded:
                notices[key] = next_state
                await self._persist_source_state()
        except Exception as exc:
            logger.warning("管理員異常通知傳送失敗：%s", self._safe_error(exc))

    async def _poll_loop(self) -> None:
        """Supervise two schedulers without making either wait on the other."""
        async with asyncio.TaskGroup() as group:
            group.create_task(self._run_schedule("警報輪詢", alerts=True))
            group.create_task(self._run_schedule("定時天氣", alerts=False))

    async def _run_schedule(self, label: str, *, alerts: bool) -> None:
        while True:
            try:
                if not self._settings.get("enabled"):
                    self._loop_errors.pop(label, None)
                elif not alerts:
                    await self._send_due_forecasts()
                    self._loop_errors.pop(label, None)
                elif (monotonic_now := time.monotonic()) >= self._next_alert_poll_at:
                    interval = int(
                        self._settings.get(
                            "poll_interval_seconds",
                            service.DEFAULT_POLL_INTERVAL_SECONDS,
                        )
                    )
                    self._next_alert_poll_at = monotonic_now + interval
                    await self._poll_alerts()
                    self._loop_errors.pop(label, None)
                    await self._notify_admin_notice(label, resolved=True)
            except Exception as exc:
                error = self._safe_error(exc)
                self._loop_errors[label] = f"{label}：{error}"
                logger.error("中央氣象署%s排程失敗：%s", label, error)
                await self._notify_admin_notice(label, error=error)
            if alerts:
                try:
                    if self._settings.get("enabled"):
                        await self._retry_pending_alerts()
                    self._loop_errors.pop("警報重試", None)
                except Exception as exc:
                    error = self._safe_error(exc)
                    self._loop_errors["警報重試"] = f"警報重試：{error}"
                    logger.error("中央氣象署警報重試失敗：%s", error)
                    await self._notify_admin_notice("警報重試", error=error)
            self._last_loop_error = "\n".join(self._loop_errors.values()) or None
            await asyncio.sleep(15)

    async def _poll_alerts(self) -> None:
        decision = service.select_data_source(self._settings, self._source_state)
        source = decision.active_source
        if source == "unavailable":
            self._source_state["last_api_error"] = decision.reason
            await self._persist_source_state()
            raise CWAClientError(decision.reason)

        events: Sequence[AlertEvent] = ()
        partial_events: Sequence[AlertEvent] = ()
        api_error: BaseException | None = None
        complete_api_poll_started_at: datetime | None = None
        should_try_api = source == "api" or (
            decision.is_fallback and decision.api_key_configured
        )
        if should_try_api:
            api_poll_started_at = datetime.now(timezone.utc)
            try:
                events = await self._client_instance().fetch_api_alerts()
            except CWAAlertBatchError as exc:
                error = self._safe_error(exc)
                supplemental_only = SUPPLEMENTAL_ALERT_DATASET_IDS.issuperset(
                    exc.failed_dataset_ids
                )
                if supplemental_only:
                    if self._source_state.get("last_api_error") != error:
                        logger.warning(
                            "中央氣象署新增警報資料集部分無法取得：%s", error
                        )
                    events = exc.partial_events
                    source = "api"
                else:
                    partial_events = exc.partial_events
                    api_error = exc
                self._source_state = service.update_source_state(
                    self._settings,
                    self._source_state,
                    source="api",
                    succeeded=supplemental_only,
                    error=error,
                )
                if supplemental_only:
                    self._source_state["last_api_error"] = error
            except Exception as exc:
                api_error = exc
                self._source_state = service.update_source_state(
                    self._settings,
                    self._source_state,
                    source="api",
                    succeeded=False,
                    error=self._safe_error(exc),
                )
            else:
                complete_api_poll_started_at = api_poll_started_at
                self._source_state = service.update_source_state(
                    self._settings,
                    self._source_state,
                    source="api",
                    succeeded=True,
                )
                source = "api"

        if api_error is not None:
            next_decision = service.select_data_source(
                self._settings, self._source_state
            )
            use_rss = decision.is_fallback or next_decision.active_source == "rss"
            if use_rss:
                try:
                    events = await self._fetch_alert_source("rss")
                except Exception as rss_exc:
                    self._source_state = service.update_source_state(
                        self._settings,
                        self._source_state,
                        source="rss",
                        succeeded=False,
                        error=self._safe_error(rss_exc),
                    )
                    if partial_events:
                        await self._dispatch_alert_events(
                            partial_events,
                            baseline_only=bool(
                                self._source_state.get("force_alert_baseline")
                            ),
                        )
                        self._record_alert_poll_metadata("api", len(partial_events))
                        self._source_state["last_alert_source"] = "api"
                    await self._persist_runtime_state()
                    raise
                source = "rss"
                self._source_state = service.update_source_state(
                    self._settings,
                    self._source_state,
                    source="rss",
                    succeeded=True,
                )
            elif partial_events:
                events = partial_events
                partial_events = ()
                source = "api"
            else:
                await self._persist_source_state()
                raise api_error
        elif not should_try_api:
            try:
                events = await self._fetch_alert_source(source)
            except Exception as exc:
                self._source_state = service.update_source_state(
                    self._settings,
                    self._source_state,
                    source=source,
                    succeeded=False,
                    error=self._safe_error(exc),
                )
                await self._persist_source_state()
                raise
            self._source_state = service.update_source_state(
                self._settings,
                self._source_state,
                source=source,
                succeeded=True,
            )

        force_baseline = bool(self._source_state.get("force_alert_baseline"))
        if partial_events:
            await self._dispatch_alert_events(
                partial_events, baseline_only=force_baseline
            )
        self._record_alert_poll_metadata(source, len(events) + len(partial_events))
        previous_source = str(self._source_state.get("last_alert_source") or "")
        baseline_key = f"{source}_alerts_baselined"
        baseline_only = force_baseline or (
            source == "rss"
            and (
                previous_source not in {"", source}
                or not bool(self._source_state.get(baseline_key))
            )
        )
        baseline_after = None
        if (
            baseline_only
            and not force_baseline
            and source == "rss"
            and previous_source == "api"
            and decision.requested_mode == "auto"
            and api_error is not None
        ):
            baseline_after = self._parse_datetime(
                self._source_state.get(COMPLETE_API_ALERT_POLL_KEY)
            )
        await self._dispatch_alert_events(
            events, baseline_only=baseline_only, baseline_after=baseline_after
        )
        self._source_state[baseline_key] = True
        self._source_state["last_alert_source"] = source
        if self._settings.get("source_mode") == decision.requested_mode:
            if force_baseline:
                self._source_state.pop("force_alert_baseline", None)
                self._source_state.pop(COMPLETE_API_ALERT_POLL_KEY, None)
            if complete_api_poll_started_at is not None:
                # A report can be published while the API batch is in flight.
                self._source_state[COMPLETE_API_ALERT_POLL_KEY] = (
                    complete_api_poll_started_at.isoformat()
                )
        await self._persist_runtime_state()

    def _record_alert_poll_metadata(self, source: str, event_count: int) -> None:
        self._source_state["last_alert_count"] = max(0, int(event_count))
        self._last_alert_poll_at = datetime.now(service.TAIPEI_TIMEZONE).isoformat(
            timespec="seconds"
        )
        self._source_state["last_alert_poll_at"] = self._last_alert_poll_at

    async def _fetch_alert_source(self, source: str) -> Sequence[AlertEvent]:
        client = self._client_instance()
        if source == "api":
            return await client.fetch_api_alerts()
        if source == "rss":
            return await client.fetch_rss_alerts()
        raise CWAClientError("目前沒有可用的警報資料來源。")

    def _alert_is_current(
        self, event: AlertEvent, *, check_expiry: bool = True
    ) -> bool:
        """Apply the category-specific freshness and optional expiry checks."""
        if event.category in {
            CATEGORY_SIGNIFICANT_EARTHQUAKE,
            CATEGORY_LOCAL_EARTHQUAKE,
        }:
            recent = self._event_is_recent(
                event, minutes=EARTHQUAKE_LOOKBACK_MINUTES
            )
        elif event.source == "rss" or (
            API_DATASETS.get(event.category) in FILE_ALERT_FORMATS
            and (event.is_cancellation or not self._parse_datetime(event.expires_at))
        ):
            recent = self._event_is_recent(event, hours=6)
        else:
            recent = True
        return recent and (
            not check_expiry
            or event.is_cancellation
            or not self._event_is_expired(event)
        )

    async def _dispatch_alert_events(
        self,
        events: Sequence[AlertEvent],
        *,
        baseline_only: bool,
        baseline_after: datetime | None = None,
    ) -> None:
        if not self._settings.get("enabled"):
            return
        replaced = self._retire_replaced_alerts(events)
        known_keys = {
            alias: key
            for key, record in self._seen_events.items()
            for alias in record.get("identity_keys", ())
            if isinstance(alias, str) and alias.startswith("event:v2:")
        }
        batch_keys = set()
        queues: dict[
            str, list[tuple[str, AlertEvent, str, Mapping[str, Any] | None]]
        ] = {}
        media_rules: dict[str, list[Mapping[str, Any]]] = {}
        latest_typhoon_update = max(
            (
                timestamp
                for event in events
                if event.category == "typhoon"
                and (
                    event.is_cancellation
                    or service.should_download_typhoon_bulletin(event)
                )
                and (
                    timestamp := self._parse_datetime(
                        event.published_at or event.effective_at
                    )
                )
            ),
            default=None,
        )
        for event in sorted(events, key=self._alert_sequence_key):
            identities = service.event_identity_keys(event)
            legacy_key = identities[-1]
            # A legacy content hash cannot distinguish a cancellation or two
            # different CAP areas in one county. Only migrate it once.
            legacy = self._seen_events.get(legacy_key, {})
            fallback = identities[0] if legacy.get("identity_keys") else legacy_key
            fingerprint = next(
                (known_keys[key] for key in identities[:-1] if key in known_keys),
                fallback,
            )
            existing = self._seen_events.get(fingerprint)
            first_observation = not isinstance(existing, Mapping)
            dispatchable = not baseline_only or (
                baseline_after is not None
                and event.source == "rss"
                and event.category in service.ALERT_TYPES
                and event.category != "other"
                and (published := self._parse_datetime(event.published_at)) is not None
                and published > baseline_after
            )
            currently_eligible = self._alert_is_current(event, check_expiry=False)
            dispatchable = dispatchable and currently_eligible

            self._seen_events = service.mark_event_seen(
                self._seen_events, event, fingerprint=fingerprint
            )
            record = dict(self._seen_events.get(fingerprint, {}))
            aliases = tuple(
                dict.fromkeys((*record.get("identity_keys", ()), *identities[:-1]))
            )[-24:]
            record["identity_keys"] = list(aliases)
            if official := self._cap_event_key(event):
                previous_ids = [tuple(item) for item in record.get("official_ids", ())]
                record["official_ids"] = list(dict.fromkeys((*previous_ids, official)))[
                    -12:
                ]
                if official in replaced:
                    record["retired"] = True
            for alias in aliases:
                known_keys[alias] = fingerprint
            if first_observation:
                record["dispatchable"] = dispatchable
            self._seen_events[fingerprint] = record
            if event.category == "typhoon":
                tracker = {
                    "status": "已解除" if event.is_cancellation else "警報發布／更新",
                    "title": event.title[:160],
                    "bulletin_no": event.bulletin_no[:40],
                    "published_at": event.published_at,
                    "updated_at": datetime.now(service.TAIPEI_TIMEZONE).isoformat(
                        timespec="seconds"
                    ),
                }
                self._source_state["typhoon_tracker"] = tracker
            if record.get("retired") or event.reference_only:
                continue
            if not bool(record.get("dispatchable", False)) or not currently_eligible:
                continue
            if self._event_is_expired(event) and not event.is_cancellation:
                continue
            if fingerprint in batch_keys:
                continue
            batch_keys.add(fingerprint)
            if not self._settings.get("enabled"):
                continue

            matching = service.filter_subscriptions(
                self._settings.get("subscriptions", []), event
            )
            message = service.format_alert_event(event)
            for subscription in matching:
                target = subscription["target_umo"]
                typhoon_key = self._typhoon_report_key(event)
                if (
                    typhoon_key
                    and self._typhoon_was_delivered(target, typhoon_key)
                ):
                    continue
                previous = self._delivery_status.get(
                    service.delivery_key(fingerprint, target, "text"), {}
                )
                # The retry worker resumes the saved text without fetching
                # attachments that may already belong to a newer bulletin.
                if previous.get("retry_alert") or not self._alert_attempt_is_due(
                    previous
                ):
                    continue
                media_types = subscription.get("media_types") or ()
                if (
                    not event.is_cancellation
                    and media_types
                    and event.category
                    in {
                        "typhoon",
                        "rain",
                        CATEGORY_TSUNAMI,
                        CATEGORY_SIGNIFICANT_EARTHQUAKE,
                        CATEGORY_LOCAL_EARTHQUAKE,
                    }
                    and (
                        event.category != CATEGORY_TSUNAMI
                        or any(
                            kind in media_types
                            for kind in tsunami_media_urls(event.tsunami_report)
                        )
                    )
                    and not (previous.get("content") or {}).get("accepted")
                ):
                    media_rules.setdefault(fingerprint, []).append(subscription)
                    rule = subscription
                else:
                    rule = None
                queues.setdefault(target, []).append(
                    (fingerprint, event, message, rule)
                )

        # Groups progress independently, but an older alert can never overtake
        # a later update/cancellation in the same group's queue.
        remaining = {key: len(rules) for key, rules in media_rules.items()}
        directories: dict[str, TemporaryDirectory] = {}
        downloads: dict[
            str, asyncio.Task[dict[str, tuple[Path | None, str | None]]]
        ] = {}
        download_slots = asyncio.Semaphore(2)

        def cleanup(fingerprint: str) -> None:
            temp = directories.pop(fingerprint, None)
            if temp is not None:
                try:
                    temp.cleanup()
                except OSError as exc:
                    logger.warning("無法清除氣象圖資暫存：%s", self._safe_error(exc))

        async def prepare_media(
            fingerprint: str, event: AlertEvent
        ) -> dict[str, tuple[Path | None, str | None]]:
            async with download_slots:
                selected = {
                    kind
                    for rule in media_rules[fingerprint]
                    if self._alert_rule_is_current(
                        rule["target_umo"], event, media_types=rule["media_types"]
                    )
                    for kind in rule["media_types"]
                }
                if not selected:
                    return {}
                try:
                    directory = self._temp_directory()
                    directory.mkdir(parents=True, exist_ok=True)
                    temp = TemporaryDirectory(dir=directory, prefix="media_")
                    directories[fingerprint] = temp
                    return await self._collect_alert_media(
                        event,
                        fingerprint,
                        selected,
                        Path(temp.name),
                        latest_typhoon_update,
                    )
                except Exception as exc:
                    logger.warning(
                        "警報圖資處理異常，改送文字：%s", self._safe_error(exc)
                    )
                    return {}

        async def deliver_group(target: str) -> None:
            for fingerprint, event, message, rule in queues[target]:
                if rule is None:
                    await self._deliver_alert_text(fingerprint, target, event, message)
                    continue
                try:
                    if not self._alert_rule_is_current(target, event):
                        continue
                    if not self._alert_rule_is_current(
                        target, event, media_types=rule["media_types"]
                    ):
                        await self._deliver_alert_text(
                            fingerprint, target, event, message
                        )
                        continue
                    # The first interested group starts a shared download.
                    task = downloads.get(fingerprint)
                    if task is None:
                        task = jobs.create_task(prepare_media(fingerprint, event))
                        downloads[fingerprint] = task
                    media = await task
                    await self._deliver_alert_with_media(
                        fingerprint, event, message, rule, media
                    )
                finally:
                    remaining[fingerprint] -= 1
                    if remaining[fingerprint] == 0:
                        cleanup(fingerprint)

        try:
            async with asyncio.TaskGroup() as jobs:
                for target in queues:
                    jobs.create_task(deliver_group(target))
        finally:
            for fingerprint in tuple(directories):
                cleanup(fingerprint)

    def _alert_sequence_key(self, event: AlertEvent) -> tuple[datetime, bool]:
        timestamp = self._parse_datetime(
            event.issue_at or event.published_at or event.effective_at
        )
        return timestamp or datetime.min.replace(
            tzinfo=timezone.utc
        ), event.is_cancellation

    async def _deliver_alert_with_media(
        self,
        fingerprint: str,
        event: AlertEvent,
        message: str,
        rule: Mapping[str, Any],
        media: Mapping[str, tuple[Path | None, str | None]],
    ) -> None:
        """Send one group's selected attachments with or after its alert text."""
        target = rule["target_umo"]
        if not self._alert_rule_is_current(target, event):
            return
        if not self._alert_rule_is_current(
            target, event, media_types=rule["media_types"]
        ):
            await self._deliver_alert_text(fingerprint, target, event, message)
            return
        chosen = {
            kind: result
            for kind, result in media.items()
            if kind in rule["media_types"]
        }
        images = [
            value
            for kind, (value, _) in chosen.items()
            if kind != "typhoon_pdf" and isinstance(value, Path)
        ]
        pdf, _ = chosen.get("typhoon_pdf", (None, None))
        pdf_url = STATIC_MEDIA["typhoon_pdf"] if pdf else None
        send_file = bool(pdf and self._can_send_pdf(target))
        mixed: list[tuple[bool, str | None]] = []

        def permits_media() -> bool:
            return self._alert_rule_is_current(
                target, event, media_types=rule["media_types"]
            )

        _, error = await self._deliver_alert_text(
            fingerprint,
            target,
            event,
            message,
            images=images,
            mixed=mixed,
            pdf_url=None if send_file else pdf_url,
            media_types=rule["media_types"],
        )
        if error == SEND_SKIPPED:
            if self._alert_rule_is_current(target, event):
                await self._deliver_alert_text(fingerprint, target, event, message)
            return
        text_record = self._delivery_status.get(
            service.delivery_key(fingerprint, target, "text"), {}
        )
        first_chunk_sent = bool((text_record.get("content") or {}).get("accepted"))
        for kind, (value, download_error) in chosen.items():
            content: dict[str, Any] = {
                "title": service.MEDIA_LABELS[kind],
                "kind": event.category,
            }
            attachment_sent = False
            attachment_error = download_error
            if value and kind == "typhoon_pdf":
                if send_file and first_chunk_sent:
                    attachment_sent, attachment_error = await self._send_pdf(
                        target, value, still_subscribed=permits_media
                    )
                    content["media_name"] = value.name
                    if (
                        not attachment_sent
                        and pdf_url
                        and attachment_error not in {SEND_UNCONFIRMED, SEND_SKIPPED}
                    ):
                        attachment_sent, fallback_error = await self._send_text(
                            target, pdf_url, still_subscribed=permits_media
                        )
                        if attachment_sent:
                            content.pop("media_name", None)
                            content["chunks"] = [pdf_url]
                        attachment_error = fallback_error or attachment_error
                elif send_file:
                    attachment_error = error
                else:
                    content["chunks"] = [pdf_url]
                    attachment_sent = first_chunk_sent
                    attachment_error = None if attachment_sent else error
            elif value:
                content["media_name"] = value.name
                attachment_sent, attachment_error = (
                    mixed[0] if mixed else (False, error)
                )
            if attachment_error == SEND_SKIPPED:
                continue
            self._delivery_status = service.mark_delivery_status(
                self._delivery_status,
                event_fingerprint_value=fingerprint,
                target_umo=target,
                part=kind,
                succeeded=attachment_sent,
                unconfirmed=attachment_error == SEND_UNCONFIRMED,
                error=attachment_error,
                content=content,
                source=event.source,
                dataset_id=event.dataset_id,
            )

    def _alert_rule_is_current(
        self,
        target: str,
        event: AlertEvent,
        *,
        media_types: Sequence[str] | None = None,
    ) -> bool:
        """Check still-active settings immediately before an automatic send."""
        return (
            bool(self._settings.get("enabled"))
            and self._alert_is_current(event)
            and self._is_registered(target)
            and any(
                item["target_umo"] == target
                and service.subscription_accepts_event(item, event)
                and (media_types is None or item["media_types"] == media_types)
                for item in self._settings.get("subscriptions", [])
            )
        )

    def _alert_attempt_is_due(self, record: Mapping[str, Any]) -> bool:
        if self._alert_attempt_is_closed(record):
            return False
        tried = self._parse_datetime(record.get("last_attempt_at"))
        return tried is None or datetime.now(timezone.utc) - tried >= timedelta(
            seconds=ALERT_RETRY_SECONDS
        )

    def _alert_attempt_is_closed(self, record: Mapping[str, Any]) -> bool:
        if record.get("retry_closed") or record.get("status") in {
            "success",
            "unconfirmed",
        }:
            return True
        if int(record.get("attempts") or 0) >= ALERT_RETRY_ATTEMPTS:
            return True
        first = self._parse_datetime(record.get("first_attempt_at"))
        return (
            first is not None
            and datetime.now(timezone.utc) - first >= ALERT_RETRY_WINDOW
        )

    @classmethod
    def _cap_key(
        cls, source: str, sender: str, identifier: str, sent: str | None
    ) -> tuple[str, str, str, str] | None:
        timestamp = cls._parse_datetime(sent)
        if not (sender and identifier and timestamp):
            return None
        return (
            source,
            sender,
            identifier,
            timestamp.astimezone(timezone.utc).isoformat(),
        )

    @classmethod
    def _cap_event_key(cls, event: AlertEvent) -> tuple[str, str, str, str] | None:
        if event.official_id_kind != "cap":
            return None
        return cls._cap_key(
            event.source, event.cap_sender, event.official_id, event.issue_at
        )

    @classmethod
    def _replacement_references(
        cls, events: Sequence[AlertEvent]
    ) -> set[tuple[str, str, str, str]]:
        return {
            key
            for event in events
            if event.official_id_kind == "cap"
            and (event.is_cancellation or event.msg_type == "update")
            for sender, identifier, sent in event.references
            if (key := cls._cap_key(event.source, sender, identifier, sent))
        }

    def _retire_replaced_alerts(
        self, events: Sequence[AlertEvent]
    ) -> set[tuple[str, str, str, str]]:
        """Retire replaced reports and close retries for matching cancellations."""
        replaced = self._replacement_references(events)
        retired_fingerprints: set[str] = set()
        for fingerprint, record in self._seen_events.items():
            if any(tuple(item) in replaced for item in record.get("official_ids", ())):
                record["retired"] = True
                retired_fingerprints.add(fingerprint)

        cancellations = [event for event in events if event.is_cancellation]
        for delivery in self._delivery_status.values():
            if not isinstance(delivery, dict):
                continue
            retry = delivery.get("retry_alert")
            if not isinstance(retry, Mapping):
                continue
            try:
                pending = AlertEvent(
                    **{"description": "", "link": "", **retry}
                )
            except TypeError:
                continue
            for cancellation in cancellations:
                same_category = pending.category == cancellation.category
                same_report = bool(
                    (
                        pending.bulletin_no
                        and pending.bulletin_no == cancellation.bulletin_no
                    )
                    or (
                        pending.official_id
                        and pending.source == cancellation.source
                        and pending.official_id == cancellation.official_id
                    )
                    or (
                        pending.tsunami_report
                        and pending.tsunami_report == cancellation.tsunami_report
                    )
                    or (
                        pending.earthquake_report
                        and pending.earthquake_report == cancellation.earthquake_report
                    )
                )
                if same_category and same_report:
                    fingerprint = str(delivery.get("event_fingerprint") or "")
                    if fingerprint in self._seen_events:
                        self._seen_events[fingerprint]["retired"] = True
                        retired_fingerprints.add(fingerprint)
                    delivery.pop("retry_alert", None)
                    delivery["retry_closed"] = True
                    break
        if retired_fingerprints:
            for delivery in self._delivery_status.values():
                if (
                    isinstance(delivery, dict)
                    and delivery.get("event_fingerprint") in retired_fingerprints
                    and delivery.get("retry_alert")
                ):
                    delivery.pop("retry_alert", None)
                    delivery["retry_closed"] = True
        return replaced

    async def _deliver_alert_text(
        self,
        fingerprint: str,
        target: str,
        event: AlertEvent,
        message: str,
        *,
        images: Sequence[Path] = (),
        mixed: list[tuple[bool, str | None]] | None = None,
        pdf_url: str | None = None,
        media_types: Sequence[str] | None = None,
        retry: bool = False,
    ) -> tuple[bool, str | None]:
        key = service.delivery_key(fingerprint, target, "text")
        previous = self._delivery_status.get(key, {})
        cold_key = (
            previous.get("cold_content_key")
            if retry
            else service.cold_warning_content_key(event)
        )
        if cold_key and self._cold_warning_was_delivered(target, cold_key):
            if retry:
                previous.pop("retry_alert", None)
                previous["retry_closed"] = True
            return False, SEND_SKIPPED

        def permits_send() -> bool:
            return self._alert_rule_is_current(
                target, event, media_types=media_types
            ) and (
                not retry
                or (
                    not self._alert_attempt_is_closed(self._delivery_status.get(key, {}))
                    and not self._seen_events.get(fingerprint, {}).get("retired")
                )
            )

        succeeded, error = await self._deliver_text(
            fingerprint,
            target,
            message,
            event.title,
            kind=event.category,
            source=event.source,
            dataset_id=event.dataset_id,
            refresh=not retry,
            images=images,
            mixed=mixed,
            pdf_url=pdf_url,
            still_subscribed=permits_send,
        )
        # Only the information needed to recheck age and subscription is
        # stored; the exact text to resume already lives in the delivery snapshot.
        record = self._delivery_status.get(key, {})
        if record and cold_key:
            record["cold_content_key"] = cold_key
            if succeeded or error == SEND_UNCONFIRMED:
                record["cold_delivery_at"] = datetime.now(timezone.utc).isoformat()
        if record and not succeeded and error not in {SEND_UNCONFIRMED, SEND_SKIPPED}:
            record["retry_alert"] = {
                name: getattr(event, name)
                for name in (
                    "source",
                    "dataset_id",
                    "category",
                    "title",
                    "published_at",
                    "effective_at",
                    "expires_at",
                    "areas",
                    "official_id",
                    "is_cancellation",
                    "bulletin_no",
                    "tsunami_report",
                    "earthquake_report",
                    "msg_type",
                    "references",
                    "cap_sender",
                )
            }
        elif record:
            record.pop("retry_alert", None)
            if retry and error == SEND_SKIPPED:
                record["retry_closed"] = True
        if record and (typhoon_key := self._typhoon_report_key(event)):
            record["typhoon_key"] = typhoon_key
        return succeeded, error

    def _cold_warning_was_delivered(self, target: str, content_key: str) -> bool:
        """Suppress only a recent repeat of the target's latest cold warning."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=1)
        latest_time = cutoff
        latest_key = None
        for record in self._delivery_status.values():
            if (
                record.get("target_umo") == target
                and record.get("part") == "text"
                and record.get("status") in {"success", "unconfirmed"}
                and (sent := self._parse_datetime(record.get("cold_delivery_at")))
                and sent > latest_time
            ):
                latest_time = sent
                latest_key = record.get("cold_content_key")
        return latest_key == content_key

    @staticmethod
    def _typhoon_report_key(event: AlertEvent) -> str:
        """Build a cross-source key for one numbered typhoon report state."""
        if event.category != "typhoon":
            return ""
        report = re.sub(r"\D", "", str(event.bulletin_no or ""))
        if not report:
            match = re.search(r"第\s*([0-9]+)\s*報", event.title)
            report = match.group(1) if match else ""
        if not report:
            return ""
        title = service.format_alert_event(event).splitlines()[0]
        state = "cancel" if event.is_cancellation else "active"
        return f"{state}:{report}:{title.casefold()}"

    def _typhoon_was_delivered(self, target: str, report_key: str) -> bool:
        return any(
            record.get("target_umo") == target
            and record.get("part") == "text"
            and record.get("typhoon_key") == report_key
            and record.get("status") in {"success", "unconfirmed"}
            for record in self._delivery_status.values()
            if isinstance(record, Mapping)
        )

    async def _retry_pending_alerts(self) -> None:
        """Resume unfinished alert text within its deadline even if it leaves the feed."""
        if not self._settings.get("enabled"):
            return
        pending = []
        changed = False
        for record in self._delivery_status.values():
            raw = record.get("retry_alert")
            if not isinstance(raw, Mapping):
                continue
            fingerprint = record["event_fingerprint"]
            target = record["target_umo"]
            try:
                event = AlertEvent(**{"description": "", "link": "", **raw})
            except TypeError:
                record.pop("retry_alert", None)
                record["retry_closed"] = True
                changed = True
                continue
            if (
                self._seen_events.get(fingerprint, {}).get("retired")
                or not self._alert_rule_is_current(target, event)
                or self._alert_attempt_is_closed(record)
            ):
                record.pop("retry_alert", None)
                record["retry_closed"] = True
                changed = True
                continue
            if self._alert_attempt_is_due(record) and (record.get("content") or {}).get(
                "chunks"
            ):
                pending.append((fingerprint, target, event))
        if pending:
            # Keep each group's own retry order. Separate groups never await each other's adapter.
            by_target: dict[str, list[tuple[str, AlertEvent]]] = {}
            for fingerprint, target, event in reversed(pending):
                by_target.setdefault(target, []).append((fingerprint, event))

            async def retry_group(
                target: str, alerts: list[tuple[str, AlertEvent]]
            ) -> None:
                for fingerprint, event in alerts:
                    await self._deliver_alert_text(
                        fingerprint, target, event, "", retry=True
                    )

            await asyncio.gather(
                *(retry_group(target, alerts) for target, alerts in by_target.items())
            )
        if pending or changed:
            await self._persist_runtime_state()

    async def _collect_alert_media(
        self,
        event: AlertEvent,
        fingerprint: str,
        selected: set[str],
        directory: Path,
        latest_typhoon_update: datetime | None,
    ) -> dict[str, tuple[Path | None, str | None]]:
        """Fetch the selected official attachments before the alert is sent.

        Args:
            event: Alert whose media may be attached.
            fingerprint: Cross-source event identity.
            selected: Union of requested media types across pending groups.
            directory: Temporary attachment directory.
            latest_typhoon_update: Most recent typhoon bulletin or cancellation in the batch.

        Returns:
            Per-type validated attachment path or error.
        """
        timestamp = self._parse_datetime(event.published_at or event.effective_at)
        if event.category == "typhoon":
            urls = {
                "typhoon_bulletin": TYPHOON_BULLETIN_URL,
                "typhoon_track": STATIC_MEDIA["typhoon_track"],
                "typhoon_pdf": STATIC_MEDIA["typhoon_pdf"],
            }
        elif event.category == "rain":
            urls = {
                key: STATIC_MEDIA[key] for key in ("rain_warning_map", "rain_forecast")
            }
        elif event.category == CATEGORY_TSUNAMI:
            urls = tsunami_media_urls(event.tsunami_report)
        else:
            urls = {
                "earthquake_report": event.report_image,
                "earthquake_shakemap": event.shakemap_image,
            }
        urls = {kind: url for kind, url in urls.items() if kind in selected}
        if not urls:
            return {}
        client = self._client_instance()

        async def download(kind: str, url: str) -> tuple[Path | None, str | None]:
            try:
                if not url:
                    raise CWAClientError("本次官方報告未提供此圖資。")
                cutoff = None
                if kind.startswith("typhoon_") or kind == "rain_warning_map":
                    if not timestamp:
                        raise CWAClientError("警報缺少發布時間，無法確認圖資是否更新。")
                    cutoff = timestamp - timedelta(minutes=5)
                elif kind == "rain_forecast":
                    cutoff = datetime.now(timezone.utc) - timedelta(hours=12)
                label = service.MEDIA_LABELS[kind].split("（", 1)[0]
                path = await client.download_official_media(
                    url, directory, label, modified_since=cutoff
                )
                if kind == "typhoon_bulletin":
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    last = self._source_state.get("last_typhoon_image_hash")
                    record = self._seen_events.get(fingerprint, {})
                    if digest == last and digest != record.get("typhoon_image_hash"):
                        raise CWAClientError("中央氣象署警報單圖片尚未更新。")
                    record["typhoon_image_hash"] = digest
                    self._source_state["last_typhoon_image_hash"] = digest
                return path, None
            except Exception as exc:
                error = self._safe_error(exc)
                logger.warning("中央氣象署官方圖資處理失敗（類型=%s）：%s", kind, error)
                return None, error

        results: dict[str, tuple[Path | None, str | None]] = {}
        tasks: dict[str, asyncio.Task[tuple[Path | None, str | None]]] = {}
        # Bound the alert delay and keep successful attachments if another times out.
        try:
            async with asyncio.timeout(ALERT_MEDIA_TIMEOUT_SECONDS):
                if event.category == "typhoon":
                    if (
                        not timestamp
                        or (latest_typhoon_update and timestamp < latest_typhoon_update)
                        or not (
                            service.should_download_typhoon_bulletin(event)
                            or (event.source == "api" and event.title.strip() == "颱風")
                        )
                    ):
                        return {}
                    issued = await client.active_typhoon_issued_at()
                    if not issued or abs(
                        timestamp - issued.replace(tzinfo=service.TAIPEI_TIMEZONE)
                    ) > timedelta(minutes=30):
                        return dict.fromkeys(
                            urls, (None, "官網沒有與本次警報相符的颱風圖資。")
                        )
                async with asyncio.TaskGroup() as group:
                    for kind, url in urls.items():
                        tasks[kind] = group.create_task(download(kind, url))
        except (TimeoutError, CWAClientError) as exc:
            error = (
                "官方圖資查詢逾時。"
                if isinstance(exc, TimeoutError)
                else self._safe_error(exc)
            )
            logger.warning("中央氣象署警報圖資未全部取得：%s", error)
            results = dict.fromkeys(urls, (None, error))
        results.update(
            (kind, task.result())
            for kind, task in tasks.items()
            if not task.cancelled()
        )
        return results

    def _can_send_pdf(self, target_umo: str) -> bool:
        """Check whether the target adapter handles the File component.

        Args:
            target_umo: Destination group.

        Returns:
            Whether the configured adapter supports PDF files.
        """
        if self._validate_target_umo(target_umo):
            return False
        session = MessageSession.from_str(target_umo)
        platform = self.context.get_platform_inst(session.platform_id)
        return platform is not None and platform.meta().name in {
            "aiocqhttp",
            "discord",
            "lark",
            "telegram",
            "satori",
        }

    async def _platform_send(
        self,
        target: str,
        chain: MessageChain,
        still_subscribed: Callable[[], bool] | None = None,
    ) -> tuple[bool, str | None]:
        """Bound platform calls and serialize sends to the same group."""
        lock = self._target_locks.setdefault(target, asyncio.Lock())
        async with lock, self._send_slots:
            if still_subscribed and not still_subscribed():
                return False, SEND_SKIPPED
            try:
                async with asyncio.timeout(PLATFORM_SEND_TIMEOUT_SECONDS):
                    if await self.context.send_message(target, chain):
                        return True, None
                    return False, "找不到目標所屬的平台實例。"
            except Exception as exc:
                message = self._safe_error(exc)
                # Some adapters wrap QQ/OneBot send timeouts in ActionFailed.
                if isinstance(exc, TimeoutError) or any(
                    token in message.lower()
                    for token in ("timeout", "timed out", "逾時", "超时")
                ):
                    logger.warning(
                        "中央氣象署主動傳送逾時，平台回覆未確認（目標=%s）：%s",
                        target,
                        message,
                    )
                    return False, SEND_UNCONFIRMED
                return False, message

    async def _send_pdf(
        self,
        target_umo: str,
        path: Path,
        *,
        still_subscribed: Callable[[], bool] | None = None,
    ) -> tuple[bool, str | None]:
        """Send a validated PDF as its own platform message.

        Args:
            target_umo: Destination group.
            path: Validated temporary PDF file.

        Returns:
            Whether the platform accepted the file and an optional error.
        """
        if not self._can_send_pdf(target_umo):
            return False, "此平台改用官方 PDF 網址。"
        try:
            chain = MessageChain(chain=[File(name=path.name, file=str(path))]).use_t2i(
                False
            )
            result = await self._platform_send(target_umo, chain, still_subscribed)
            if not result[0] and result[1] not in {SEND_UNCONFIRMED, SEND_SKIPPED}:
                logger.warning(
                    "中央氣象署 PDF 傳送失敗（目標=%s）：%s", target_umo, result[1]
                )
            return result
        except Exception as exc:
            error = self._safe_error(exc)
            logger.warning("中央氣象署 PDF 傳送失敗（目標=%s）：%s", target_umo, error)
            return False, error

    async def _send_due_forecasts(self) -> None:
        subscriptions = [
            item
            for item in self._settings.get("subscriptions", [])
            if item.get("enabled") and item.get("forecast_enabled")
        ]
        sent_slots = self._source_state.get("forecast_slots")
        if not isinstance(sent_slots, dict):
            sent_slots = {}
            self._source_state["forecast_slots"] = sent_slots
        due: list[tuple[Mapping[str, Any], service.ForecastSlot]] = []
        for subscription in subscriptions:
            for slot in service.due_forecast_slots(subscription, sent_slots):
                due.append((subscription, slot))
        if not due:
            self._prune_forecast_slots()
            return
        monotonic_now = time.monotonic()
        if monotonic_now < self._next_weather_attempt_at:
            return
        self._next_weather_attempt_at = monotonic_now + 60

        cities = sorted(
            {city for subscription, _ in due for city in subscription.get("cities", [])}
        )
        try:
            source, forecasts = await self._fetch_weather_with_fallback(cities)
        except Exception:
            await self._persist_source_state()
            raise
        forecast_map = {forecast.city: forecast for forecast in forecasts}

        async def deliver_forecast(
            subscription: Mapping[str, Any], slot: service.ForecastSlot
        ) -> None:
            if not self._forecast_slot_is_current(subscription, slot):
                return
            requested_cities = list(subscription.get("cities", []))
            selected = [
                forecast_map[city] for city in requested_cities if city in forecast_map
            ]
            if not selected:
                return
            missing_cities = [
                city for city in requested_cities if city not in forecast_map
            ]
            text = self._format_group_forecast(selected, missing_cities)
            target = subscription["target_umo"]
            card_path: Path | None = None
            try:
                if subscription.get("weather_card_enabled"):
                    card_dir = self._temp_directory()
                    card_dir.mkdir(parents=True, exist_ok=True)
                    with TemporaryDirectory(dir=card_dir, prefix="weather_") as temp:
                        card_path = Path(temp) / "weather-card.png"
                        service.save_weather_card(selected, card_path)
                        succeeded, error = await self._deliver_text(
                            slot.key,
                            target,
                            text,
                            "定時天氣預報",
                            kind="weather",
                            images=[card_path],
                            refresh=True,
                            still_subscribed=lambda: self._forecast_slot_is_current(
                                subscription, slot
                            ),
                        )
                else:
                    succeeded, error = await self._deliver_text(
                        slot.key,
                        target,
                        text,
                        "定時天氣預報",
                        kind="weather",
                        refresh=True,
                        still_subscribed=lambda: self._forecast_slot_is_current(
                            subscription, slot
                        ),
                    )
            except Exception as exc:
                logger.warning("天氣圖片卡片產生失敗，改送文字：%s", self._safe_error(exc))
                succeeded, error = await self._deliver_text(
                    slot.key,
                    target,
                    text,
                    "定時天氣預報",
                    kind="weather",
                    refresh=True,
                    still_subscribed=lambda: self._forecast_slot_is_current(
                        subscription, slot
                    ),
                )
            delivery = self._delivery_status.get(
                service.delivery_key(slot.key, target, "text"), {}
            )
            unconfirmed = delivery.get("status") == "unconfirmed"
            if succeeded or unconfirmed:
                sent_slots[slot.key] = {
                    "date": slot.date,
                    "time": slot.time,
                    "source": self._weather_source_for(selected) or source,
                    "status": "sent" if succeeded else "unconfirmed",
                    "sent_at" if succeeded else "closed_at": datetime.now(
                        service.TAIPEI_TIMEZONE
                    ).isoformat(timespec="seconds"),
                }
            elif error and error != SEND_SKIPPED:
                logger.warning("定時天氣播報失敗：%s", error)

        by_target: dict[str, list[tuple[Mapping[str, Any], service.ForecastSlot]]] = {}
        for subscription, slot in due:
            by_target.setdefault(subscription["target_umo"], []).append(
                (subscription, slot)
            )

        async def deliver_group(
            queue: list[tuple[Mapping[str, Any], service.ForecastSlot]],
        ) -> None:
            for subscription, slot in sorted(
                queue, key=lambda item: (item[1].date, item[1].time)
            ):
                await deliver_forecast(subscription, slot)

        async with asyncio.TaskGroup() as jobs:
            for queue in by_target.values():
                jobs.create_task(deliver_group(queue))
        self._prune_forecast_slots()
        async with self._runtime_state_lock:
            await self.put_kv_data(SOURCE_STATE_KEY, self._source_state)
            await self.put_kv_data(DELIVERY_STATUS_KEY, self._delivery_status)

    def _forecast_slot_is_current(
        self, subscription: Mapping[str, Any], slot: service.ForecastSlot
    ) -> bool:
        """Check that a queued forecast still matches the live rule and schedule."""
        target = subscription["target_umo"]
        if not self._settings.get("enabled") or not self._is_registered(target):
            return False
        current_rule = any(
            item.get("target_umo") == target
            and item.get("enabled")
            and item.get("forecast_enabled")
            and item.get("cities") == subscription.get("cities")
            and item.get("forecast_times") == subscription.get("forecast_times")
            and item.get("weather_card_enabled", False)
            == subscription.get("weather_card_enabled", False)
            for item in self._settings.get("subscriptions", [])
        )
        return current_rule and slot in service.due_forecast_slots(subscription, ())

    @staticmethod
    def _format_group_forecast(
        forecasts: Sequence[WeatherForecast], missing_cities: Sequence[str] = ()
    ) -> str:
        """Format the selected cities in subscription order for delivery or preview."""
        parts = [service.format_weather_forecast(item) for item in forecasts]
        if missing_cities:
            parts.append("暫未取得預報：" + "、".join(missing_cities))
        return "\n\n".join(parts)

    def _prune_forecast_slots(self) -> None:
        slots = self._source_state.get("forecast_slots")
        if not isinstance(slots, Mapping):
            self._source_state["forecast_slots"] = {}
            return
        cutoff = datetime.now(service.TAIPEI_TIMEZONE) - timedelta(days=2)
        retained: dict[str, Any] = {}
        for key, value in slots.items():
            if not isinstance(value, Mapping):
                continue
            sent_at = self._parse_datetime(
                value.get("sent_at") or value.get("closed_at")
            )
            if sent_at and sent_at.astimezone(service.TAIPEI_TIMEZONE) >= cutoff:
                retained[str(key)] = dict(value)
        self._source_state["forecast_slots"] = retained

    @staticmethod
    def _weather_source_for(forecasts: Sequence[WeatherForecast]) -> str:
        sources = {item.source for item in forecasts}
        return "mixed" if len(sources) > 1 else next(iter(sources), "")

    async def _fetch_weather_with_fallback(
        self,
        cities: Sequence[str],
        *,
        source: str = "current",
        record_health: bool = True,
    ) -> tuple[str, Sequence[WeatherForecast]]:
        """Retain available cities and only request missing ones from RSS in auto mode."""
        decision = service.select_data_source(self._settings, self._source_state)
        use_fallback = source == "current" and decision.requested_mode == "auto"
        if source == "current":
            source = decision.active_source
        if source == "unavailable":
            raise CWAClientError(decision.reason)
        sources = [source, "rss"] if source == "api" and use_fallback else [source]
        ordered = list(dict.fromkeys(cities))
        missing = ordered
        by_city: dict[str, WeatherForecast] = {}
        for index, provider in enumerate(sources):
            try:
                results = await self._fetch_weather_source(
                    provider, missing, record_city_errors=record_health
                )
            except Exception as exc:
                if record_health:
                    self._record_weather_source_attempt(
                        provider, succeeded=False, error=self._safe_error(exc)
                    )
                if not by_city and index == len(sources) - 1:
                    raise
                continue
            by_city.update(
                (item.city, item) for item in results if item.city in missing
            )
            missing = [city for city in ordered if city not in by_city]
            if record_health:
                self._record_weather_source_attempt(
                    provider,
                    succeeded=not missing,
                    error="未取得縣市天氣：" + "、".join(missing) if missing else None,
                )
            if not missing:
                break
        forecasts = tuple(by_city[city] for city in ordered if city in by_city)
        if not forecasts:
            raise CWAClientError("暫未取得預報：" + "、".join(ordered))
        used_source = self._weather_source_for(forecasts)
        if record_health:
            self._source_state["last_weather_source"] = used_source
        return used_source, forecasts

    def _record_weather_source_attempt(
        self, source: str, *, succeeded: bool, error: str | None = None
    ) -> None:
        timestamp = datetime.now(service.TAIPEI_TIMEZONE).isoformat(timespec="seconds")
        self._source_state["last_weather_source"] = source
        self._source_state[f"last_weather_{source}_available"] = bool(succeeded)
        if succeeded:
            self._source_state[f"last_weather_{source}_success_at"] = timestamp
            self._source_state[f"last_weather_{source}_error"] = None
        else:
            self._source_state[f"last_weather_{source}_error"] = str(
                error or "未知錯誤"
            )[:500]

    async def _fetch_weather_source(
        self, source: str, cities: Sequence[str], *, record_city_errors: bool = True
    ) -> Sequence[WeatherForecast]:
        client = self._client_instance()
        if source == "api":
            return await client.fetch_api_weather(cities)
        if source == "rss":
            selected_cities = list(dict.fromkeys(cities))
            responses = await asyncio.gather(
                *(client.fetch_rss_weather(city) for city in selected_cities),
                return_exceptions=True,
            )
            forecasts: list[WeatherForecast] = []
            city_errors: dict[str, str] = {}
            for city, result in zip(selected_cities, responses, strict=True):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, BaseException):
                    city_errors[city] = self._safe_error(result)
                else:
                    forecasts.append(result)
            if record_city_errors:
                self._source_state["last_weather_rss_city_errors"] = city_errors
            if not forecasts and city_errors:
                raise CWAClientError(
                    "縣市天氣 RSS 皆無法取得：" + "、".join(city_errors)
                )
            return tuple(forecasts)
        raise CWAClientError("目前沒有可用的天氣資料來源。")

    async def _deliver_text(
        self,
        fingerprint: str,
        target_umo: str,
        text: str,
        title: str,
        *,
        kind: str,
        images: Sequence[Path] = (),
        mixed: list[tuple[bool, str | None]] | None = None,
        refresh: bool = False,
        pdf_url: str | None = None,
        source: str | None = None,
        dataset_id: str | None = None,
        still_subscribed: Callable[[], bool] | None = None,
    ) -> tuple[bool, str | None]:
        key = service.delivery_key(fingerprint, target_umo, "text")
        previous = self._delivery_status.get(key, {})
        if previous.get("status") == "success":
            return True, None
        if previous.get("status") == "unconfirmed":
            return False, SEND_UNCONFIRMED
        snapshot = previous.get("content") or {}
        chunks = snapshot.get("chunks")
        if (refresh and not snapshot.get("accepted")) or not chunks:
            if pdf_url:
                chunks = service.split_message(
                    text, service.MAX_MESSAGE_LENGTH - len(pdf_url) - 1
                )
                chunks[0] += f"\n{pdf_url}"
            else:
                chunks = service.split_message(text)
        accepted = list(chunks[: snapshot.get("accepted", 0)])
        succeeded, error = await self._send_text(
            target_umo,
            text,
            chunks=chunks,
            accepted=accepted,
            images=images,
            mixed=mixed,
            still_subscribed=still_subscribed,
        )
        if error == SEND_SKIPPED and not accepted:
            return False, error
        self._delivery_status = service.mark_delivery_status(
            self._delivery_status,
            event_fingerprint_value=fingerprint,
            target_umo=target_umo,
            part="text",
            succeeded=succeeded,
            unconfirmed=error == SEND_UNCONFIRMED,
            error=error,
            content={
                "title": title,
                "kind": kind,
                "chunks": chunks,
                "accepted": len(chunks) if succeeded else len(accepted),
            },
            source=source,
            dataset_id=dataset_id,
        )
        return succeeded, error

    async def _send_text(
        self,
        target_umo: str,
        text: str,
        *,
        chunks: Sequence[str] | None = None,
        accepted: list[str] | None = None,
        images: Sequence[Path] = (),
        mixed: list[tuple[bool, str | None]] | None = None,
        still_subscribed: Callable[[], bool] | None = None,
    ) -> tuple[bool, str | None]:
        try:
            validation_error = self._validate_target_umo(target_umo)
            if validation_error:
                logger.warning(
                    "中央氣象署主動播報目標不可用（目標=%s）：%s",
                    target_umo,
                    validation_error,
                )
                return False, validation_error
            chunks = service.split_message(text) if chunks is None else chunks
            offset = len(accepted) if accepted is not None else 0
            for index, chunk in enumerate(chunks[offset:], start=offset):
                sent = False
                if index == 0 and images:
                    try:
                        chain = MessageChain().message(chunk).use_t2i(False)
                        for path in images:
                            chain.file_image(str(path))
                        sent, image_error = await self._platform_send(
                            target_umo, chain, still_subscribed
                        )
                    except Exception as exc:
                        image_error = self._safe_error(exc)
                    if mixed is not None:
                        mixed.append((sent, image_error))
                    if image_error in {SEND_UNCONFIRMED, SEND_SKIPPED}:
                        return False, image_error
                    if not sent:
                        logger.warning(
                            "中央氣象署圖文合併傳送失敗，改試純文字（目標=%s）：%s",
                            target_umo,
                            image_error,
                        )
                if not sent:
                    sent, error = await self._platform_send(
                        target_umo,
                        MessageChain().message(chunk).use_t2i(False),
                        still_subscribed,
                    )
                if not sent:
                    if error in {SEND_UNCONFIRMED, SEND_SKIPPED}:
                        return False, error
                    logger.error(
                        "中央氣象署主動文字播報未送出（目標=%s）：%s",
                        target_umo,
                        error,
                    )
                    return False, error
                if accepted is not None:
                    accepted.append(chunk)
                if index < len(chunks) - 1:
                    await asyncio.sleep(0.2)
            return True, None
        except Exception as exc:
            error = self._safe_error(exc)
            logger.error(
                "中央氣象署主動文字播報失敗（目標=%s）：%s",
                target_umo,
                error,
            )
            return False, error

    def _validate_target_umo(
        self, target_umo: str, *, require_available: bool = True
    ) -> str | None:
        try:
            session = MessageSession.from_str(target_umo)
        except Exception:
            return "群組目標 UMO 格式無效。"
        if not session.platform_id.strip() or not session.session_id.strip():
            return "群組目標 UMO 格式無效。"
        if session.message_type != MessageType.GROUP_MESSAGE:
            return "主動播報只支援群組目標。"
        if not require_available:
            return None
        platform = self.context.get_platform_inst(session.platform_id)
        if platform is None:
            return "群組目標所屬平台目前未載入。"
        metadata = platform.meta()
        if metadata.name in {"wecom", "weixin_official_account"}:
            return "此平台不支援群組主動播報登記。"
        if not metadata.support_proactive_message:
            return "群組目標所屬平台不支援主動訊息。"
        return None

    def _is_registered(self, target: str) -> bool:
        return any(group.get("target_umo") == target for group in self._groups)

    async def _mark_target_tested(self, target: Mapping[str, Any]) -> str:
        sent_at = datetime.now(service.TAIPEI_TIMEZONE).isoformat(timespec="seconds")
        async with self._state_lock:
            current = next((group for group in self._groups if group is target), None)
            if current is not None:
                current["tested_at"] = sent_at
                await self.put_kv_data(GROUPS_KEY, self._groups)
        return sent_at

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("cwa_register")
    async def cwa_register(
        self, event: AstrMessageEvent, display_name: str = ""
    ) -> None:
        """Register the current group as a broadcast target."""
        if event.get_message_type() != MessageType.GROUP_MESSAGE:
            await event.send(MessageChain().message("此指令只能在群組中使用。"))
            return
        target_umo = event.unified_msg_origin
        validation_error = self._validate_target_umo(target_umo)
        if validation_error:
            await event.send(MessageChain().message(validation_error))
            return
        session = MessageSession.from_str(target_umo)
        platform = self.context.get_platform_inst(session.platform_id)
        assert platform is not None
        platform_type = platform.meta().name
        group = getattr(event.message_obj, "group", None)
        fallback_name = getattr(group, "group_name", None) or event.get_group_id()
        raw_target = {
            "target_umo": target_umo,
            "platform_id": session.platform_id,
            "platform_type": platform_type,
            "group_id": event.get_group_id() or session.session_id,
            "display_name": display_name.strip() or fallback_name or session.session_id,
            "registered_at": datetime.now(service.TAIPEI_TIMEZONE),
            "enabled": True,
        }
        try:
            target = service.normalize_group_target(raw_target)
        except service.ValidationError as exc:
            await event.send(MessageChain().message(str(exc)))
            return
        conflict = False
        async with self._state_lock:
            conflict = platform_type == "wecom_ai_bot" and any(
                item["platform_id"] == session.platform_id
                and item["target_umo"] != target_umo
                for item in self._groups
            )
            if not conflict:
                previous = next(
                    (item for item in self._groups if item["target_umo"] == target_umo),
                    None,
                )
                if previous:
                    if not display_name.strip():
                        target["display_name"] = previous["display_name"]
                    target["registered_at"] = previous["registered_at"]
                    target["tested_at"] = previous.get("tested_at")
                self._groups = [
                    item for item in self._groups if item["target_umo"] != target_umo
                ]
                self._groups.append(target)
                await self.put_kv_data(GROUPS_KEY, self._groups)
                subscriptions = self._settings.setdefault("subscriptions", [])
                if not any(
                    item.get("target_umo") == target_umo for item in subscriptions
                ):
                    subscriptions.append(
                        service.normalize_subscription(
                            {
                                "target_umo": target_umo,
                                "enabled": False,
                                "cities": [],
                                "forecast_enabled": False,
                                "forecast_times": list(service.DEFAULT_FORECAST_TIMES),
                                "alert_types": [],
                                "media_types": [],
                            }
                        )
                    )
                    self._settings["revision"] = (
                        int(self._settings.get("revision", 0)) + 1
                    )
                    await self.put_kv_data(SETTINGS_KEY, self._settings)
        if conflict:
            await event.send(
                MessageChain().message(
                    "此企業微信智慧機器人使用固定推送 Webhook，同一平台實例只能登記一個目標。"
                )
            )
            return
        suffix = (
            "\n提醒：QQ 官方平台重啟後，請在群內產生新訊息並再次測試主動傳送。"
            if platform_type in {"qq_official", "qqofficial"}
            else ""
        )
        await event.send(
            MessageChain().message(
                f"已登記群組「{target['display_name']}」。請在外掛管理頁的「群組播報」調整設定。{suffix}"
            )
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("cwa_unregister")
    async def cwa_unregister(self, event: AstrMessageEvent) -> None:
        """Unregister the current group and disable its subscription."""
        if event.get_message_type() != MessageType.GROUP_MESSAGE:
            await event.send(MessageChain().message("此指令只能在群組中使用。"))
            return
        target_umo = event.unified_msg_origin
        removed = False
        async with self._state_lock:
            original_count = len(self._groups)
            self._groups = [
                item for item in self._groups if item["target_umo"] != target_umo
            ]
            removed = len(self._groups) != original_count
            if removed:
                for subscription in self._settings.get("subscriptions", []):
                    if subscription.get("target_umo") == target_umo:
                        subscription["enabled"] = False
                self._settings["revision"] = int(self._settings.get("revision", 0)) + 1
                await self.put_kv_data(GROUPS_KEY, self._groups)
                await self.put_kv_data(SETTINGS_KEY, self._settings)
        if not removed:
            await event.send(MessageChain().message("目前群組尚未登記。"))
            return
        await event.send(
            MessageChain().message("已取消目前群組登記，相關播報規則已停用。")
        )

    @filter.command("cwa_weather")
    async def cwa_weather(self, event: AstrMessageEvent, city: str = "") -> None:
        """Query current 36-hour weather for a city or configured group."""
        cities: list[str] = []
        if city.strip():
            try:
                cities = [service.normalize_city(city)]
            except service.ValidationError as exc:
                await event.send(MessageChain().message(str(exc)))
                return
        else:
            subscription = next(
                (
                    item
                    for item in self._settings.get("subscriptions", [])
                    if item.get("target_umo") == event.unified_msg_origin
                ),
                None,
            )
            if subscription:
                cities = list(subscription.get("cities", []))
        if not cities:
            await event.send(
                MessageChain().message(
                    "請指定縣市，例如 /cwa_weather 臺北市，或先在管理頁設定目前群組的縣市。"
                )
            )
            return
        try:
            _, forecasts = await self._fetch_weather_with_fallback(cities)
            returned_cities = {forecast.city for forecast in forecasts}
            missing_cities = [city for city in cities if city not in returned_cities]
            text = self._format_group_forecast(forecasts, missing_cities)
            for chunk in service.split_message(text):
                await event.send(MessageChain().message(chunk).use_t2i(False))
        except Exception as exc:
            await event.send(
                MessageChain().message(f"天氣查詢失敗：{self._safe_error(exc)}")
            )

    @filter.command("cwa_status")
    async def cwa_status(self, event: AstrMessageEvent) -> None:
        """Show source, scheduler, and current-group registration status."""
        decision = service.select_data_source(self._settings, self._source_state)
        mode_label = {
            "auto": "自動",
            "api": "僅開放資料 API",
            "rss": "僅官方 RSS",
        }.get(decision.requested_mode, "未知")

        def health_label(value: Any) -> str:
            if value is True:
                return "正常"
            if value is False:
                return "異常"
            return "尚未測試"

        try:
            api_failures = max(
                0, int(self._source_state.get("api_consecutive_failures") or 0)
            )
        except (TypeError, ValueError):
            api_failures = 0

        target = next(
            (
                item
                for item in self._groups
                if item.get("target_umo") == event.unified_msg_origin
            ),
            None,
        )
        lines = [
            "中央氣象署播報狀態",
            f"總開關：{'啟用' if self._settings.get('enabled') else '停用'}",
            f"資料模式：{mode_label}",
            f"目前來源：{decision.status_label}",
            f"授權碼：{'已設定' if decision.api_key_configured else '未設定（選填）'}",
            "API 健康："
            f"{health_label(self._source_state.get('api_available'))}"
            f"（連續失敗 {api_failures} 次）",
            f"RSS 健康：{health_label(self._source_state.get('rss_available'))}",
            f"已登記群組：{len(self._groups)} 個",
            f"目前群組：{target['display_name'] if target else '尚未登記'}",
            f"最近警報輪詢：{self._last_alert_poll_at or '尚未執行'}",
        ]
        last_error = (
            self._last_loop_error
            or self._source_state.get("last_api_error")
            or self._source_state.get("last_rss_error")
            or self._source_state.get("last_weather_api_error")
            or self._source_state.get("last_weather_rss_error")
        )
        if last_error:
            lines.append("最近有異常，詳細資訊請查看管理頁或 AstrBot 日誌。")
        await event.send(MessageChain().message("\n".join(lines)).use_t2i(False))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("cwa_test")
    async def cwa_test(self, event: AstrMessageEvent) -> None:
        """Send one proactive test message to the registered current group."""
        if event.get_message_type() != MessageType.GROUP_MESSAGE:
            await event.send(MessageChain().message("此指令只能在群組中使用。"))
            return
        target = next(
            (
                item
                for item in self._groups
                if item.get("target_umo") == event.unified_msg_origin
            ),
            None,
        )
        if not target:
            await event.send(
                MessageChain().message("目前群組尚未登記，請先使用 /cwa_register。")
            )
            return
        succeeded, error = await self._deliver_text(
            uuid4().hex,
            target["target_umo"],
            "【中央氣象署播報測試】\n主動訊息傳送已交由 AstrBot 平台介面處理。",
            "群組測試",
            kind="test",
            still_subscribed=lambda: self._is_registered(target["target_umo"]),
        )
        await self._persist_delivery_state()
        if not succeeded:
            notice = (
                SEND_UNCONFIRMED
                if error == SEND_UNCONFIRMED
                else "測試傳送失敗，請查看管理頁的傳送紀錄。"
            )
            await event.send(MessageChain().message(notice))
            return
        await self._mark_target_tested(target)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("cwa_media")
    async def cwa_media(self, event: AstrMessageEvent, section: str = "") -> None:
        """Fetch official media for the current group without polling.

        Args:
            event: The administrator's group command event.
            section: Optional selection of tsunami or observation images.
        """
        target = event.unified_msg_origin
        if event.get_message_type() != MessageType.GROUP_MESSAGE:
            reason = "此指令只能在群組中使用。"
        elif not any(group.get("target_umo") == target for group in self._groups):
            reason = "目前群組尚未登記，請先使用 /cwa_register。"
        elif target in self._manual_media_targets:
            reason = "此群組已有圖資查詢正在進行，請稍候。"
        else:
            reason = self._validate_target_umo(target)
        section = section.strip()
        if not reason and section not in {"", "海嘯", "觀測"}:
            reason = "用法：/cwa_media [海嘯｜觀測]"
        if reason:
            await event.send(MessageChain().message(reason).use_t2i(False))
            return

        self._manual_media_targets.add(target)
        try:
            await self._send_latest_media(target, section)
        except Exception as exc:
            error = self._safe_error(exc)
            logger.warning("中央氣象署手動圖資查詢失敗：%s", error)
            await event.send(
                MessageChain().message(f"圖資查詢失敗：{error}").use_t2i(False)
            )
        finally:
            self._manual_media_targets.discard(target)

    async def _send_latest_media(self, target: str, section: str = "") -> None:
        """Collect and send the latest supported official attachments.

        Args:
            target: Validated unified message origin of the requesting group.
            section: Optional selection of tsunami or observation images.

        """
        client = self._client_instance()
        notes: list[str] = []
        media = {
            key: (STATIC_MEDIA[key], None)
            for key in ("rain_warning_map", "rain_forecast")
            if not section
        }

        if section == "觀測":
            media["radar_composite"] = (STATIC_MEDIA["radar_composite"], None)
            try:
                url, observed_at = await client.latest_satellite_image()
                media["satellite_infrared"] = (url, None)
                notes.append(
                    f"衛星雲圖觀測時間：{observed_at:%Y/%m/%d %H:%M}（臺灣時間）。"
                )
            except CWAClientError as exc:
                notes.append(f"無法查詢衛星雲圖：{self._safe_error(exc)}")
        else:
            try:
                report = await client.latest_tsunami_report()
                media.update(
                    (kind, (url, None))
                    for kind, url in tsunami_media_urls(report).items()
                )
                notes.append(f"海嘯歷史報文：{report[:6]} 第 {int(report[6:])} 報。")
            except CWAClientError as exc:
                notes.append(f"無法查詢海嘯圖資：{self._safe_error(exc)}")

        if not section and self._settings.get("source_mode") == "rss":
            notes.append("地震圖資：僅 RSS 模式不查詢開放資料 API。")
        elif not section and not service.effective_api_key(self._settings):
            notes.append("地震圖資：需要設定開放資料 API 授權碼。")
        elif not section:
            reports: Sequence[AlertEvent] | None = None
            try:
                reports = await client.fetch_api_alerts(
                    (
                        API_DATASETS["significant_earthquake"],
                        API_DATASETS["local_earthquake"],
                    )
                )
            except CWAAlertBatchError as exc:
                reports = exc.partial_events
                notes.append(f"地震資料集部分或全部無法取得：{self._safe_error(exc)}")
            except CWAClientError as exc:
                notes.append(f"無法查詢地震圖資：{self._safe_error(exc)}")

            latest = max(
                (
                    (issued, report)
                    for report in reports or ()
                    if not report.is_cancellation
                    and (report.report_image or report.shakemap_image)
                    and (
                        issued := self._parse_datetime(
                            report.published_at or report.effective_at
                        )
                    )
                ),
                key=lambda item: item[0],
                default=None,
            )
            if latest:
                issued, report = latest
                local = issued.astimezone(service.TAIPEI_TIMEZONE)
                notes.append(f"地震圖資報告時間：{local:%Y/%m/%d %H:%M}（臺灣時間）。")
                for kind, url in (
                    ("earthquake_report", report.report_image),
                    ("earthquake_shakemap", report.shakemap_image),
                ):
                    if url:
                        media[kind] = (url, None)
                    else:
                        notes.append(f"{service.MEDIA_LABELS[kind]}：該報告未提供。")
            elif reports is not None:
                notes.append("地震圖資：找不到附有圖片的地震報告。")

        issued = None
        if not section:
            try:
                issued = await client.active_typhoon_issued_at()
            except CWAClientError as exc:
                notes.append(
                    f"颱風警報狀態無法確認，略過警報圖片：{self._safe_error(exc)}"
                )
            else:
                if issued is None:
                    notes.append("官網目前未發布有效颱風警報，略過警報單與動態圖。")
            cutoff = None
            if issued:
                cutoff = issued.replace(tzinfo=service.TAIPEI_TIMEZONE) - timedelta(
                    minutes=5
                )
                media["typhoon_bulletin"] = (TYPHOON_BULLETIN_URL, cutoff)
                media["typhoon_track"] = (STATIC_MEDIA["typhoon_track"], cutoff)
            media["typhoon_pdf"] = (STATIC_MEDIA["typhoon_pdf"], cutoff)

        fingerprint = uuid4().hex
        directory = self._temp_directory()
        directory.mkdir(parents=True, exist_ok=True)
        contents: dict[str, dict[str, Any]] = {}
        outcomes: dict[str, tuple[bool, str | None]] = {}
        images: dict[str, Path] = {}
        labels = service.MEDIA_LABELS | service.MANUAL_MEDIA_LABELS
        with TemporaryDirectory(dir=directory, prefix="media_") as temp:
            for kind, (url, modified_since) in media.items():
                label = labels[kind].split("（", 1)[0]
                if kind == "typhoon_pdf" and not issued:
                    label += "（不作現行警報使用）"
                content: dict[str, Any] = {
                    "title": f"手動圖資｜{label}",
                    "kind": "test",
                }
                contents[kind] = content
                try:
                    path = await client.download_official_media(
                        url, Path(temp), label, modified_since=modified_since
                    )
                    if kind == "typhoon_pdf":
                        succeeded, error = await self._send_pdf(
                            target,
                            path,
                            still_subscribed=lambda: self._is_registered(target),
                        )
                        if succeeded:
                            content["media_name"] = path.name
                            outcomes[kind] = (True, None)
                            notes.append(f"{label}：已另外交付檔案給平台。")
                        elif error == SEND_SKIPPED:
                            return
                        elif error == SEND_UNCONFIRMED:
                            content["media_name"] = path.name
                            outcomes[kind] = (False, error)
                            notes.append(f"{label}：{SEND_UNCONFIRMED}")
                        else:
                            content["chunks"] = [url]
                            notes.extend((f"{label}：{error or '無法傳檔'}", url))
                    else:
                        content["media_name"] = path.name
                        images[kind] = path
                        notes.append(f"{label}：已下載。")
                except Exception as exc:
                    error = self._safe_error(exc)
                    logger.warning(
                        "中央氣象署手動圖資處理失敗（類型=%s）：%s", label, error
                    )
                    outcomes[kind] = (False, error)
                    notes.append(f"{label}：{error}")
            text = "\n".join(
                [
                    "【中央氣象署｜手動圖資查詢】",
                    "可能包含過往報告，不代表有新警報。",
                    *notes,
                ]
            )
            mixed: list[tuple[bool, str | None]] = []
            succeeded, error = await self._deliver_text(
                fingerprint,
                target,
                text,
                "手動圖資查詢",
                kind="test",
                images=list(images.values()),
                mixed=mixed,
                still_subscribed=lambda: self._is_registered(target),
            )
            if error == SEND_SKIPPED:
                return
            for kind in images:
                outcomes[kind] = mixed[0] if mixed else (False, error)
            if "typhoon_pdf" in contents and "typhoon_pdf" not in outcomes:
                outcomes["typhoon_pdf"] = (succeeded, error)
            for kind, (part_succeeded, part_error) in outcomes.items():
                self._delivery_status = service.mark_delivery_status(
                    self._delivery_status,
                    event_fingerprint_value=fingerprint,
                    target_umo=target,
                    part=kind,
                    succeeded=part_succeeded,
                    unconfirmed=part_error == SEND_UNCONFIRMED,
                    error=part_error,
                    content=contents[kind],
                )
            await self._persist_delivery_state()
        if not succeeded:
            raise CWAClientError(error or "查詢結果未能交付平台。")

    async def page_state(self):
        targets = [self._target_public_state(target) for target in self._groups]
        deliveries = sorted(
            (
                {
                    **{
                        name: value
                        for name, value in record.items()
                        if name not in {"content", "retry_alert", "retry_closed"}
                    },
                    "id": key,
                    "title": (record.get("content") or {}).get("title"),
                    "kind": (record.get("content") or {}).get("kind"),
                }
                for key, record in self._delivery_status.items()
                if isinstance(record, Mapping)
            ),
            key=lambda item: str(
                item.get("last_attempt_at") or item.get("delivered_at") or ""
            ),
            reverse=True,
        )
        source_state = dict(self._source_state)
        decision = service.select_data_source(self._settings, self._source_state)
        source_state.update(asdict(decision))
        source_state["status_label"] = decision.status_label
        source_state["last_loop_error"] = self._last_loop_error
        return json_response(
            {
                "revision": int(self._settings.get("revision", 0)),
                "settings": service.public_settings(self._settings),
                "targets": targets,
                "source_state": source_state,
                "delivery_status": deliveries,
                "cities": list(service.OFFICIAL_CITIES),
                "alert_types": dict(service.ALERT_TYPE_LABELS),
                "national_alert_types": sorted(service.NATIONAL_ALERT_TYPES),
                "media_types": dict(service.MEDIA_LABELS),
                "started_at": self._started_at.isoformat(timespec="seconds"),
            }
        )

    async def page_delivery_detail(self):
        payload = await request.json(default={})
        key = payload.get("id") if isinstance(payload, Mapping) else None
        if not isinstance(key, str) or len(key) > 256:
            return error_response("傳送紀錄識別碼無效。")
        record = self._delivery_status.get(key)
        if not isinstance(record, Mapping):
            return error_response("這筆傳送紀錄已不存在。", status_code=404)
        return json_response(
            {
                "record": {
                    name: value
                    for name, value in record.items()
                    if name not in {"retry_alert", "retry_closed"}
                }
            }
        )

    async def page_save_settings(self):
        payload = await request.json(default={})
        if not isinstance(payload, Mapping):
            return error_response("設定內容必須是 JSON 物件。")
        try:
            supplied_revision = int(payload.get("revision", -1))
        except (TypeError, ValueError):
            return error_response("設定版本格式無效。")
        async with self._state_lock:
            current_revision = int(self._settings.get("revision", 0))
            if supplied_revision != current_revision:
                return error_response(
                    "設定已由其他操作更新，請重新整理後再儲存。",
                    status_code=409,
                )
            try:
                normalized = service.normalize_settings(
                    payload,
                    known_targets=self._groups,
                    existing_api_key=str(self._settings.get("api_key") or ""),
                )
                previous_by_target = {
                    item["target_umo"]: item for item in self._settings["subscriptions"]
                }
                for subscription in normalized["subscriptions"]:
                    previous = previous_by_target.get(subscription["target_umo"])
                    if subscription["enabled"] and previous != subscription:
                        if (
                            not subscription["forecast_enabled"]
                            and not subscription["alert_types"]
                        ):
                            raise service.ValidationError(
                                "啟用群組前請先選擇播報內容。"
                            )
                        if not subscription[
                            "cities"
                        ] and not service.NATIONAL_ALERT_TYPES.intersection(
                            subscription["alert_types"]
                        ):
                            raise service.ValidationError(
                                "只訂閱地方警報時，請至少選擇一個縣市。"
                            )
                    target_error = self._validate_target_umo(
                        subscription["target_umo"],
                        require_available=subscription["enabled"]
                        and not (previous and previous["enabled"]),
                    )
                    if target_error:
                        raise service.ValidationError(target_error)
                if normalized["admin_notifications_enabled"]:
                    admin_target = normalized["admin_notify_target_umo"]
                    if not self._is_registered(admin_target):
                        raise service.ValidationError(
                            "管理員通知目標必須是已登記群組。"
                        )
                    target_error = self._validate_target_umo(admin_target)
                    if target_error:
                        raise service.ValidationError(target_error)
            except service.ValidationError as exc:
                return error_response(str(exc))
            normalized["revision"] = current_revision + 1
            if normalized["source_mode"] != self._settings.get("source_mode"):
                self._source_state["force_alert_baseline"] = True
            self._settings = normalized
            self._client_instance().api_key = service.effective_api_key(normalized)
            await self.put_kv_data(SETTINGS_KEY, normalized)
            await self._persist_source_state()
        return json_response(
            {
                "ok": True,
                "revision": normalized["revision"],
                "message": "設定已儲存。",
            }
        )

    async def page_save_template(self):
        payload = await request.json(default={})
        if not isinstance(payload, Mapping):
            return error_response("範本內容必須是 JSON 物件。")
        try:
            revision = int(payload.get("revision", -1))
        except (TypeError, ValueError):
            return error_response("設定版本格式無效。")
        async with self._state_lock:
            if revision != int(self._settings.get("revision", 0)):
                return error_response(
                    "設定已更新，請重新整理後再儲存範本。", status_code=409
                )
            raw_template = payload.get("template")
            if not isinstance(raw_template, Mapping):
                return error_response("範本內容必須是物件。")
            try:
                template = service.normalize_subscription_template(raw_template)
            except service.ValidationError as exc:
                return error_response(str(exc))
            templates = list(self._settings.get("subscription_templates", []))
            duplicate = next(
                (
                    item
                    for item in templates
                    if item["name"].casefold() == template["name"].casefold()
                    and item["id"] != template["id"]
                ),
                None,
            )
            if duplicate:
                return error_response("範本名稱已存在，請換一個名稱。")
            index = next(
                (i for i, item in enumerate(templates) if item["id"] == template["id"]),
                None,
            )
            if index is None:
                if len(templates) >= 30:
                    return error_response("最多可保存 30 個訂閱範本。")
                templates.append(template)
            else:
                templates[index] = template
            self._settings["subscription_templates"] = templates
            self._settings["revision"] = revision + 1
            await self.put_kv_data(SETTINGS_KEY, self._settings)
        return json_response(
            {
                "ok": True,
                "revision": self._settings["revision"],
                "template": template,
                "templates": templates,
            }
        )

    async def page_apply_template(self):
        payload = await request.json(default={})
        if not isinstance(payload, Mapping):
            return error_response("批次套用內容必須是 JSON 物件。")
        try:
            revision = int(payload.get("revision", -1))
        except (TypeError, ValueError):
            return error_response("設定版本格式無效。")
        target_ids = payload.get("target_ids", [])
        template_id = str(payload.get("template_id") or "")
        if (
            not isinstance(target_ids, Sequence)
            or isinstance(target_ids, (str, bytes))
            or not 1 <= len(target_ids) <= 200
        ):
            return error_response("請選擇 1 至 200 個群組。")
        if len({str(item) for item in target_ids}) != len(target_ids):
            return error_response("批次群組不可重複。")
        async with self._state_lock:
            if revision != int(self._settings.get("revision", 0)):
                return error_response(
                    "設定已更新，請重新整理後再批次套用。", status_code=409
                )
            template = next(
                (
                    item
                    for item in self._settings.get("subscription_templates", [])
                    if item.get("id") == template_id
                ),
                None,
            )
            if not template:
                return error_response("找不到指定的訂閱範本。", status_code=404)
            targets = {
                item["id"]: item for item in self._groups if item.get("id")
            }
            selected = [targets.get(str(target_id)) for target_id in target_ids]
            if any(item is None for item in selected):
                return error_response("有群組已取消登記，請重新整理後再試。")
            current = {
                item["target_umo"]: item
                for item in self._settings.get("subscriptions", [])
            }
            subscriptions = list(self._settings.get("subscriptions", []))
            index_by_target = {
                item["target_umo"]: index for index, item in enumerate(subscriptions)
            }
            try:
                for target in selected:
                    assert target is not None
                    rule = service.normalize_subscription(
                        {
                            **template,
                            "id": current.get(target["target_umo"], {}).get("id"),
                            "target_umo": target["target_umo"],
                        }
                    )
                    if rule["enabled"]:
                        target_error = self._validate_target_umo(target["target_umo"])
                        if target_error:
                            raise service.ValidationError(target_error)
                    index = index_by_target.get(target["target_umo"])
                    if index is None:
                        index_by_target[target["target_umo"]] = len(subscriptions)
                        subscriptions.append(rule)
                    else:
                        subscriptions[index] = rule
                normalized = service.normalize_settings(
                    {
                        **self._settings,
                        "revision": revision,
                        "subscriptions": subscriptions,
                    },
                    known_targets=self._groups,
                    existing_api_key=str(self._settings.get("api_key") or ""),
                )
            except service.ValidationError as exc:
                return error_response(str(exc))
            normalized["revision"] = revision + 1
            self._settings = normalized
            await self.put_kv_data(SETTINGS_KEY, normalized)
        return json_response(
            {
                "ok": True,
                "revision": normalized["revision"],
                "applied_count": len(selected),
                "message": f"已將「{template['name']}」套用至 {len(selected)} 個群組。",
            }
        )

    async def page_delete_template(self):
        payload = await request.json(default={})
        payload = payload if isinstance(payload, Mapping) else {}
        try:
            revision = int(payload.get("revision", -1))
        except (TypeError, ValueError):
            return error_response("設定版本格式無效。")
        template_id = str(payload.get("template_id") or "")
        async with self._state_lock:
            if revision != int(self._settings.get("revision", 0)):
                return error_response("設定已更新，請重新整理後再刪除範本。", status_code=409)
            templates = list(self._settings.get("subscription_templates", []))
            updated = [item for item in templates if item.get("id") != template_id]
            if len(updated) == len(templates):
                return error_response("找不到指定的訂閱範本。", status_code=404)
            self._settings["subscription_templates"] = updated
            self._settings["revision"] = revision + 1
            await self.put_kv_data(SETTINGS_KEY, self._settings)
        return json_response(
            {
                "ok": True,
                "revision": self._settings["revision"],
                "templates": updated,
            }
        )

    async def page_test_source(self):
        payload = await request.json(default={})
        payload = payload if isinstance(payload, Mapping) else {}
        source = str(payload.get("source") or "current").lower()
        if source == "current":
            source = service.select_data_source(
                self._settings, self._source_state
            ).active_source
        if source not in {"api", "rss"}:
            return json_response(
                {"ok": False, "source": source, "message": "目前沒有可測試的資料來源。"}
            )
        started = time.perf_counter()
        try:
            if source == "api":
                result = await self._client_instance().test_api()
            else:
                result = await self._client_instance().test_rss()
            result = dict(result)
            result["latency_ms"] = round((time.perf_counter() - started) * 1000)
            result["item_count"] = result.get("count", 0)
            return json_response(result)
        except Exception as exc:
            return json_response(
                {
                    "ok": False,
                    "source": source,
                    "latency_ms": round((time.perf_counter() - started) * 1000),
                    "message": self._safe_error(exc),
                }
            )

    async def page_preview(self):
        payload = await request.json(default={})
        payload = payload if isinstance(payload, Mapping) else {}
        kind = str(payload.get("kind") or "alerts").lower()
        source = str(payload.get("source") or "current").lower()
        if source == "current" and kind != "weather":
            source = service.select_data_source(
                self._settings, self._source_state
            ).active_source
        generated_at = datetime.now(service.TAIPEI_TIMEZONE).isoformat(
            timespec="seconds"
        )
        preview_warning = ""
        try:
            rule = None
            if "rule" in payload:
                draft = payload["rule"]
                if not isinstance(draft, Mapping):
                    raise service.ValidationError("預覽規則必須是物件。")
                rule = service.normalize_subscription(
                    {
                        "target_umo": draft.get("target_umo"),
                        "cities": draft.get("cities", []),
                        "alert_types": draft.get("alert_types", []),
                        "weather_card_enabled": draft.get(
                            "weather_card_enabled", False
                        ),
                        "enabled": True,
                        "forecast_enabled": False,
                        "media_types": [],
                    }
                )
            if kind == "weather":
                cities = (
                    rule["cities"]
                    if rule
                    else [service.normalize_city(payload.get("city"))]
                )
                if not cities:
                    raise service.ValidationError("請先選擇縣市，再預覽天氣。")
                source, forecasts = await self._fetch_weather_with_fallback(
                    cities, source=source, record_health=False
                )
                returned_cities = {forecast.city for forecast in forecasts}
                missing = [city for city in cities if city not in returned_cities]
                messages = service.split_message(
                    self._format_group_forecast(forecasts, missing)
                )
                weather_card = None
                if rule and rule.get("weather_card_enabled") and forecasts:
                    with TemporaryDirectory(prefix="cwa_weather_preview_") as temp:
                        card_path = Path(temp) / "weather-card.png"
                        service.save_weather_card(forecasts, card_path)
                        weather_card = "data:image/png;base64," + base64.b64encode(
                            card_path.read_bytes()
                        ).decode("ascii")
            elif kind == "alerts":
                if rule and not rule["alert_types"]:
                    raise service.ValidationError("請先選擇災害類型，再預覽警報。")
                if (
                    rule
                    and not rule["cities"]
                    and not service.NATIONAL_ALERT_TYPES.intersection(
                        rule["alert_types"]
                    )
                ):
                    raise service.ValidationError("請先選擇縣市，再預覽地方警報。")
                try:
                    events = await self._fetch_alert_source(source)
                except CWAAlertBatchError as exc:
                    if not exc.partial_events and not (
                        SUPPLEMENTAL_ALERT_DATASET_IDS.issuperset(
                            exc.failed_dataset_ids
                        )
                    ):
                        raise
                    events = exc.partial_events
                    preview_warning = self._safe_error(exc)
                seen: set[str] = set()
                visible: list[AlertEvent] = []
                replaced = self._replacement_references(events)
                for event in events:
                    if (
                        event.reference_only
                        or not self._alert_is_current(event)
                        or (
                            rule and not service.subscription_accepts_event(rule, event)
                        )
                    ):
                        continue
                    if self._cap_event_key(event) in replaced:
                        continue
                    aliases = service.event_identity_keys(event)[:-1]
                    duplicate = not seen.isdisjoint(aliases)
                    seen.update(aliases)
                    if not duplicate:
                        visible.append(event)
                messages = [
                    message
                    for event in visible[:5]
                    for message in service.split_message(
                        service.format_alert_event(event)
                    )
                ]
            else:
                raise service.ValidationError("預覽類型只支援天氣或警報。")
            return json_response(
                {
                    "ok": True,
                    "source": source,
                    "generated_at": generated_at,
                    "messages": messages,
                    "weather_card": weather_card if kind == "weather" else None,
                    "warning": preview_warning,
                }
            )
        except Exception as exc:
            return json_response(
                {
                    "ok": False,
                    "source": source,
                    "generated_at": generated_at,
                    "message": self._safe_error(exc),
                    "messages": [],
                }
            )

    async def page_test_send(self):
        payload = await request.json(default={})
        payload = payload if isinstance(payload, Mapping) else {}
        target_id = str(payload.get("target_id") or "")
        if len(target_id) > 128:
            return error_response("群組目標識別碼格式過長。")
        target = next((item for item in self._groups if item["id"] == target_id), None)
        if not target:
            return error_response("找不到指定的已登記群組。", status_code=404)
        succeeded, error = await self._deliver_text(
            uuid4().hex,
            target["target_umo"],
            "【中央氣象署播報測試】\n此訊息由外掛管理頁主動傳送。",
            "群組測試",
            kind="test",
            still_subscribed=lambda: self._is_registered(target["target_umo"]),
        )
        await self._persist_delivery_state()
        if not succeeded:
            return json_response(
                {
                    "ok": False,
                    "message": error or "傳送失敗。",
                    "delivery_status": "unconfirmed"
                    if error == SEND_UNCONFIRMED
                    else "failed",
                }
            )
        sent_at = await self._mark_target_tested(target)
        return json_response(
            {"ok": True, "message": "測試訊息已交由平台介面傳送。", "sent_at": sent_at}
        )

    async def page_diagnose(self):
        """Explain current delivery eligibility for one registered group."""
        payload = await request.json(default={})
        payload = payload if isinstance(payload, Mapping) else {}
        target_id = str(payload.get("target_id") or "")
        target = next((item for item in self._groups if item.get("id") == target_id), None)
        if not target:
            return error_response("找不到指定的已登記群組。", status_code=404)
        target_umo = target["target_umo"]
        rule = next(
            (
                item
                for item in self._settings.get("subscriptions", [])
                if item.get("target_umo") == target_umo
            ),
            None,
        )
        source = service.select_data_source(
            self._settings, self._source_state
        ).active_source
        checks: list[str] = []
        checks.append(
            "全域播報已啟用。"
            if self._settings.get("enabled")
            else "全域播報未啟用，所有群組都不會收到自動播報。"
        )
        checks.append(
            "群組已登記。" if self._is_registered(target_umo) else "群組尚未登記。"
        )
        if rule is None:
            checks.append("此群組尚未建立訂閱規則。")
            return json_response(
                {"ok": True, "source": source, "checks": checks, "events": []}
            )
        checks.append("群組訂閱已啟用。" if rule["enabled"] else "群組訂閱目前已停用。")
        if not rule["alert_types"]:
            checks.append("尚未選擇任何災害類型。")
        if not self._settings.get("enabled") or not rule["enabled"]:
            return json_response(
                {"ok": True, "source": source, "checks": checks, "events": []}
            )
        if not rule["alert_types"]:
            checks.append("請先選擇災害類型，再檢查目前警報是否符合訂閱。")
            return json_response(
                {"ok": True, "source": source, "checks": checks, "events": []}
            )
        try:
            events = await self._fetch_alert_source(source)
            source_error = ""
        except CWAAlertBatchError as exc:
            events = exc.partial_events
            source_error = self._safe_error(exc)
        except Exception as exc:
            events = ()
            source_error = self._safe_error(exc)
        if source_error:
            checks.append(f"資料來源檢查：{source_error}")
        if not events:
            checks.append("目前來源沒有可檢查的警報資料。")
        diagnostic_events = []
        for event in events:
            if event.reference_only:
                continue
            if not self._alert_is_current(event, check_expiry=False):
                reason = "事件已超過可播報時效。"
            elif self._event_is_expired(event):
                reason = "警報已過期。"
            elif not rule["enabled"]:
                reason = "群組訂閱已停用。"
            elif event.category not in rule["alert_types"]:
                reason = "此群組未訂閱這類警報。"
            elif not service.subscription_accepts_event(rule, event):
                reason = "警報影響區域與訂閱縣市不符。"
            else:
                identities = service.event_identity_keys(event)
                fingerprint = next(
                    (
                        key
                        for key, seen in self._seen_events.items()
                        if key in identities
                        or not set(identities).isdisjoint(
                            seen.get("identity_keys", ())
                        )
                    ),
                    identities[0],
                )
                record = self._delivery_status.get(
                    service.delivery_key(fingerprint, target_umo, "text"), {}
                )
                status = record.get("status")
                if status == "success":
                    reason = "此警報已成功交給平台。"
                elif status == "unconfirmed":
                    reason = "平台傳送逾時，結果未確認；為避免重複，未自動重送。"
                elif record.get("retry_alert"):
                    reason = "傳送失敗，仍在自動重試期限內。"
                else:
                    reason = "符合目前訂閱條件，等待下一輪派送。"
            diagnostic_events.append(
                {
                    "title": service.format_alert_event(event).splitlines()[0],
                    "category": service.ALERT_TYPE_LABELS.get(
                        event.category, event.category
                    ),
                    "published_at": event.published_at,
                    "reason": reason,
                }
            )
        checks.append(
            f"已檢查 {len(diagnostic_events)} 筆來源警報；最多顯示最新 12 筆。"
        )
        return json_response(
            {
                "ok": True,
                "source": source,
                "checked_at": datetime.now(service.TAIPEI_TIMEZONE).isoformat(
                    timespec="seconds"
                ),
                "checks": checks,
                "events": diagnostic_events[:12],
            }
        )

    async def page_delete_target(self, target_id: str | None = None):
        payload = await request.json(default={})
        payload = payload if isinstance(payload, Mapping) else {}
        target_id = str(target_id or payload.get("target_id") or "")
        if len(target_id) > 128:
            return error_response("群組目標識別碼格式過長。")
        try:
            revision = int(payload.get("revision", -1))
        except (TypeError, ValueError):
            return error_response("設定版本格式無效。")
        async with self._state_lock:
            if revision != int(self._settings.get("revision", 0)):
                return error_response(
                    "設定已由其他操作更新，請重新整理後再操作。",
                    status_code=409,
                )
            target = next(
                (item for item in self._groups if item["id"] == target_id), None
            )
            if not target:
                return error_response("找不到指定的已登記群組。", status_code=404)
            self._groups = [item for item in self._groups if item["id"] != target_id]
            self._settings["subscriptions"] = [
                item
                for item in self._settings.get("subscriptions", [])
                if item.get("target_umo") != target["target_umo"]
            ]
            self._settings["revision"] = revision + 1
            await self.put_kv_data(GROUPS_KEY, self._groups)
            await self.put_kv_data(SETTINGS_KEY, self._settings)
        return json_response(
            {
                "ok": True,
                "revision": self._settings["revision"],
                "message": "已移除群組及其播報規則。",
            }
        )

    def _target_public_state(self, target: Mapping[str, Any]) -> dict[str, Any]:
        result = dict(target)
        error = self._validate_target_umo(str(target.get("target_umo") or ""))
        result["available"] = error is None
        result["availability_message"] = error or "平台已載入並支援主動訊息。"
        return result

    def _event_is_recent(
        self,
        event: AlertEvent,
        *,
        minutes: int | None = None,
        hours: int | None = None,
    ) -> bool:
        timestamp = self._parse_datetime(event.published_at or event.effective_at)
        if timestamp is None:
            return False
        maximum_age = (
            timedelta(minutes=minutes)
            if minutes is not None
            else timedelta(hours=hours or 0)
        )
        age = datetime.now(timezone.utc) - timestamp.astimezone(timezone.utc)
        earliest_age = -maximum_age if minutes is not None else timedelta(minutes=-5)
        return earliest_age <= age <= maximum_age

    def _event_is_expired(self, event: AlertEvent) -> bool:
        expires = self._parse_datetime(event.expires_at)
        return bool(
            expires and expires.astimezone(timezone.utc) < datetime.now(timezone.utc)
        )

    @staticmethod
    def _parse_datetime(value: Any) -> datetime | None:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            try:
                parsed = parsedate_to_datetime(text)
            except (TypeError, ValueError, OverflowError):
                return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=service.TAIPEI_TIMEZONE)
        return parsed

    def _safe_error(self, exc: BaseException) -> str:
        message = str(exc).strip() or exc.__class__.__name__
        api_key = service.effective_api_key(self._settings)
        if api_key:
            message = message.replace(api_key, "***")
        if "Authorization=" in message:
            message = message.split("Authorization=", 1)[0].rstrip("?& ")
        return message[:500]


__all__ = ["CWAAlertPlugin"]
