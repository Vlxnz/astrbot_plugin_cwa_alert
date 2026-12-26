from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

TAIPEI_TIMEZONE = timezone(timedelta(hours=8), name="Asia/Taipei")
DEFAULT_POLL_INTERVAL_SECONDS = 120
DEFAULT_FORECAST_TIMES = ("07:30", "18:30")
MAX_FORECAST_TIMES = 4
MAX_MESSAGE_LENGTH = 1800
STATE_RETENTION_DAYS = 30
STATE_MAX_ENTRIES = 2000

OFFICIAL_CITIES = (
    "臺北市",
    "新北市",
    "桃園市",
    "臺中市",
    "臺南市",
    "高雄市",
    "基隆市",
    "新竹縣",
    "新竹市",
    "苗栗縣",
    "彰化縣",
    "南投縣",
    "雲林縣",
    "嘉義縣",
    "嘉義市",
    "屏東縣",
    "宜蘭縣",
    "花蓮縣",
    "臺東縣",
    "澎湖縣",
    "金門縣",
    "連江縣",
)

ALERT_TYPE_LABELS = {
    "significant_earthquake": "顯著有感地震",
    "local_earthquake": "小區域有感地震",
    "tsunami": "海嘯",
    "typhoon": "颱風",
    "rain": "豪雨／大雨",
    "wind": "陸上強風",
    "thunderstorm": "大雷雨即時訊息",
    "typhoon_wind": "颱風強風告警",
    "mountain_rain": "山區暴雨警示",
    "fog": "濃霧",
    "heat": "高溫",
    "cold": "低溫",
    "other": "其他天氣警報",
}
ALERT_TYPES = tuple(ALERT_TYPE_LABELS)
_DEFAULT_ALERT_TYPES = tuple(
    category
    for category in ALERT_TYPES
    if category not in {"thunderstorm", "typhoon_wind", "mountain_rain"}
)
MEDIA_LABELS = {
    "typhoon_bulletin": "颱風警報單",
    "typhoon_track": "颱風動態圖",
    "typhoon_pdf": "颱風輔助說明（PDF）",
    "earthquake_report": "地震報告圖（需 API）",
    "earthquake_shakemap": "地震震度圖（需 API）",
    "tsunami_bulletin": "海嘯消息發布圖",
    "tsunami_earthquake": "海嘯報文地震資訊圖",
    "rain_warning_map": "豪大雨特報區域圖",
    "rain_forecast": "12 小時定量降水預報圖",
}
MANUAL_MEDIA_LABELS = {
    "radar_composite": "臺灣雷達合成圖",
    "satellite_infrared": "臺灣紅外線衛星雲圖",
}
NATIONAL_ALERT_TYPES = frozenset(
    {"significant_earthquake", "local_earthquake", "tsunami", "typhoon"}
)
SOURCE_MODES = frozenset({"auto", "api", "rss"})
CITIES = OFFICIAL_CITIES
DEFAULT_SETTINGS = {
    "revision": 0,
    "enabled": False,
    "source_mode": "auto",
    "api_key": "",
    "poll_interval_seconds": DEFAULT_POLL_INTERVAL_SECONDS,
    "subscriptions": [],
    "admin_notifications_enabled": False,
    "admin_notify_target_umo": "",
    "subscription_templates": [],
}

_CITY_ALIASES = {
    "台北市": "臺北市",
    "台中市": "臺中市",
    "台南市": "臺南市",
    "台東縣": "臺東縣",
}
_CATEGORY_ALIASES = {
    **{key: key for key in ALERT_TYPES},
    **{label: category for category, label in ALERT_TYPE_LABELS.items()},
    "earthquake": "significant_earthquake",
    "significant-earthquake": "significant_earthquake",
    "local-earthquake": "local_earthquake",
    "heavy_rain": "rain",
    "heavy-rain": "rain",
    "strong_wind": "wind",
    "strong-wind": "wind",
    "high_temperature": "heat",
    "high-temperature": "heat",
    "low_temperature": "cold",
    "low-temperature": "cold",
    "地震": "significant_earthquake",
    "台風": "typhoon",
    "豪雨": "rain",
    "大雨": "rain",
    "強風": "wind",
}
_TIME_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_RSS_TITLE_PREFIX_PATTERN = re.compile(
    r"^\s*\d{1,2}\s*/\s*\d{1,2}\s+"
    r"\d{1,2}\s*:\s*\d{2}(?:\s*:\s*\d{2})?\s*"
    r"(?:發布|發佈)\s*[:：\-－—|｜]?\s*",
)


class ValidationError(ValueError):
    """Represent invalid persisted or dashboard configuration."""


@dataclass(frozen=True, slots=True)
class SourceDecision:
    """Describe the data source selected for the next polling cycle."""

    requested_mode: str
    active_source: str
    is_fallback: bool
    reason: str
    api_key_configured: bool

    @property
    def status_label(self) -> str:
        """Return a Traditional Chinese label for the dashboard.

        Returns:
            Human-readable source status label.
        """
        if self.active_source == "api":
            return "開放資料 API"
        if self.active_source == "rss" and self.is_fallback:
            return "RSS 降級中"
        if self.active_source == "rss":
            return "RSS 模式"
        return "資料來源不可用"


@dataclass(frozen=True, slots=True)
class ForecastSlot:
    """Represent one due daily forecast delivery slot."""

    date: str
    time: str
    key: str


def default_settings() -> dict[str, Any]:
    """Return a new default settings dictionary.

    Returns:
        Independent settings dictionary suitable for plugin KV storage.
    """
    return {
        "revision": 0,
        "enabled": False,
        "source_mode": "auto",
        "api_key": "",
        "poll_interval_seconds": DEFAULT_POLL_INTERVAL_SECONDS,
        "subscriptions": [],
        "admin_notifications_enabled": False,
        "admin_notify_target_umo": "",
        "subscription_templates": [],
    }


def default_source_state() -> dict[str, Any]:
    """Return a new source-health state dictionary.

    Returns:
        Serializable source state with neutral health values.
    """
    return {
        "active_source": "rss",
        "requested_mode": "auto",
        "is_fallback": False,
        "api_available": None,
        "rss_available": None,
        "api_consecutive_failures": 0,
        "last_api_success_at": None,
        "last_api_error": None,
        "last_rss_success_at": None,
        "last_rss_error": None,
        "last_switch_at": None,
    }


def normalize_city(value: Any) -> str:
    """Normalize one city name to the CWA official spelling.

    Args:
        value: Candidate city name.

    Returns:
        Official city or county name.

    Raises:
        ValidationError: The value is not one of Taiwan's 22 cities/counties.
    """
    city = str(value or "").strip()
    city = _CITY_ALIASES.get(city, city)
    if city not in OFFICIAL_CITIES:
        raise ValidationError(f"不支援的縣市：{city or '空白'}")
    return city


def normalize_alert_type(value: Any) -> str:
    """Normalize one alert category to its internal identifier.

    Args:
        value: Internal or Traditional Chinese category value.

    Returns:
        Canonical alert category identifier.

    Raises:
        ValidationError: The category is not supported.
    """
    candidate = str(value or "").strip()
    normalized = _CATEGORY_ALIASES.get(candidate)
    if normalized is None:
        normalized = _CATEGORY_ALIASES.get(candidate.lower())
    if normalized is None:
        raise ValidationError(f"不支援的災害類型：{candidate or '空白'}")
    return normalized


def normalize_subscription(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize one subscription rule.

    Args:
        raw: Subscription mapping received from KV or the dashboard.

    Returns:
        Serializable normalized subscription.

    Raises:
        ValidationError: A required field or selection is invalid.
    """
    if not isinstance(raw, Mapping):
        raise ValidationError("訂閱規則必須是物件。")

    target_umo = str(raw.get("target_umo") or "").strip()
    if not target_umo:
        raise ValidationError("訂閱規則缺少群組目標。")
    if len(target_umo) > 1024:
        raise ValidationError("群組目標格式過長。")

    subscription_id = str(raw.get("id") or "").strip()
    if not subscription_id:
        digest = hashlib.sha256(target_umo.encode("utf-8")).hexdigest()[:16]
        subscription_id = f"subscription-{digest}"
    if len(subscription_id) > 128:
        raise ValidationError("訂閱識別碼格式過長。")

    cities_value = raw.get("cities", [])
    if isinstance(cities_value, (str, bytes)) or not isinstance(cities_value, Sequence):
        raise ValidationError("訂閱縣市必須是陣列。")
    cities: list[str] = []
    for value in cities_value:
        city = normalize_city(value)
        if city not in cities:
            cities.append(city)

    enabled = _normalize_bool(raw.get("enabled", True), "訂閱啟用狀態")
    forecast_enabled = _normalize_bool(
        raw.get("forecast_enabled", True), "天氣播報啟用狀態"
    )
    if forecast_enabled and not cities:
        raise ValidationError("啟用天氣播報時至少需要選擇一個縣市。")

    times_value = raw.get("forecast_times", list(DEFAULT_FORECAST_TIMES))
    if isinstance(times_value, (str, bytes)) or not isinstance(times_value, Sequence):
        raise ValidationError("天氣播報時間必須是陣列。")
    forecast_times: list[str] = []
    for value in times_value:
        candidate = str(value or "").strip()
        if not _TIME_PATTERN.fullmatch(candidate):
            raise ValidationError(f"無效的天氣播報時間：{candidate or '空白'}")
        if candidate not in forecast_times:
            forecast_times.append(candidate)
    forecast_times.sort()
    if forecast_enabled and not forecast_times:
        raise ValidationError("啟用天氣播報時至少需要一個播報時間。")
    if len(forecast_times) > MAX_FORECAST_TIMES:
        raise ValidationError(f"每個群組最多設定 {MAX_FORECAST_TIMES} 個播報時間。")

    alerts_value = raw.get("alert_types", _DEFAULT_ALERT_TYPES)
    if isinstance(alerts_value, (str, bytes)) or not isinstance(alerts_value, Sequence):
        raise ValidationError("災害類型必須是陣列。")
    alert_types: list[str] = []
    for value in alerts_value:
        alert_type = normalize_alert_type(value)
        if alert_type not in alert_types:
            alert_types.append(alert_type)

    media_types = raw.get(
        "media_types", ["typhoon_bulletin"] if "typhoon" in alert_types else []
    )
    if not isinstance(media_types, (list, tuple)) or any(
        not isinstance(value, str) or value not in MEDIA_LABELS for value in media_types
    ):
        raise ValidationError("官方圖資類型無效。")

    weather_card_enabled = _normalize_bool(
        raw.get("weather_card_enabled", False), "天氣圖片卡片狀態"
    )

    return {
        "id": subscription_id,
        "target_umo": target_umo,
        "enabled": enabled,
        "cities": cities,
        "forecast_enabled": forecast_enabled,
        "forecast_times": forecast_times,
        "alert_types": alert_types,
        "media_types": list(dict.fromkeys(media_types)),
        "weather_card_enabled": weather_card_enabled,
    }


def normalize_subscription_template(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a reusable group subscription template."""
    if not isinstance(raw, Mapping):
        raise ValidationError("訂閱範本必須是物件。")
    template_id = _bounded_text(raw.get("id"), "範本識別碼", 64, required=True)
    name = _bounded_text(raw.get("name"), "範本名稱", 40, required=True)
    subscription = normalize_subscription(
        {
            "target_umo": f"template:{template_id}",
            "enabled": raw.get("enabled", True),
            "cities": raw.get("cities", []),
            "forecast_enabled": raw.get("forecast_enabled", False),
            "forecast_times": raw.get("forecast_times", list(DEFAULT_FORECAST_TIMES)),
            "alert_types": raw.get("alert_types", []),
            "media_types": raw.get("media_types", []),
            "weather_card_enabled": raw.get("weather_card_enabled", False),
        }
    )
    if not subscription["forecast_enabled"] and not subscription["alert_types"]:
        raise ValidationError("訂閱範本至少要包含天氣或一種警報。")
    return {
        "id": template_id,
        "name": name,
        "enabled": subscription["enabled"],
        "cities": subscription["cities"],
        "forecast_enabled": subscription["forecast_enabled"],
        "forecast_times": subscription["forecast_times"],
        "alert_types": subscription["alert_types"],
        "media_types": subscription["media_types"],
        "weather_card_enabled": subscription["weather_card_enabled"],
    }


def normalize_settings(
    raw: Mapping[str, Any] | None,
    known_targets: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    previous: Mapping[str, Any] | None = None,
    *,
    existing_api_key: str | None = None,
) -> dict[str, Any]:
    """Validate and normalize all plugin settings.

    Args:
        raw: Settings mapping. Missing fields use documented defaults.
        known_targets: Optional registered targets used to reject enabled orphan rules.
        previous: Optional previous settings used to preserve an omitted secret.
        existing_api_key: Explicit secret to preserve when ``api_key`` is omitted.

    Returns:
        Serializable normalized settings.

    Raises:
        ValidationError: A field is malformed or subscriptions conflict.
    """
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise ValidationError("外掛設定必須是物件。")

    try:
        revision = int(raw.get("revision", 0))
    except (TypeError, ValueError) as exc:
        raise ValidationError("設定版本必須是非負整數。") from exc
    if revision < 0:
        raise ValidationError("設定版本必須是非負整數。")

    source_mode = str(raw.get("source_mode", "auto") or "").strip().lower()
    if source_mode not in SOURCE_MODES:
        raise ValidationError("資料來源模式必須是 auto、api 或 rss。")

    try:
        poll_interval = int(
            raw.get("poll_interval_seconds", DEFAULT_POLL_INTERVAL_SECONDS)
        )
    except (TypeError, ValueError) as exc:
        raise ValidationError("輪詢間隔必須是 60 至 600 秒的整數。") from exc
    if not 60 <= poll_interval <= 600:
        raise ValidationError("輪詢間隔必須介於 60 至 600 秒。")

    preserved_api_key = existing_api_key
    if preserved_api_key is None and isinstance(previous, Mapping):
        preserved_api_key = str(previous.get("api_key") or "")
    if "api_key" in raw:
        api_key = str(raw.get("api_key") or "").strip()
    else:
        api_key = str(preserved_api_key or "").strip()
    if len(api_key) > 512:
        raise ValidationError("中央氣象署授權碼格式過長。")

    admin_notify_target = str(raw.get("admin_notify_target_umo") or "").strip()
    if len(admin_notify_target) > 1024:
        raise ValidationError("管理員通知目標格式過長。")
    admin_notifications_enabled = _normalize_bool(
        raw.get("admin_notifications_enabled", False), "管理員異常通知狀態"
    )
    if admin_notifications_enabled and not admin_notify_target:
        raise ValidationError("啟用管理員異常通知前，請先選擇通知群組。")

    templates_value = raw.get("subscription_templates", [])
    if isinstance(templates_value, (str, bytes)) or not isinstance(
        templates_value, Sequence
    ):
        raise ValidationError("訂閱範本必須是陣列。")
    if len(templates_value) > 30:
        raise ValidationError("最多可保存 30 個訂閱範本。")
    templates = [normalize_subscription_template(item) for item in templates_value]
    template_ids = [item["id"] for item in templates]
    template_names = [item["name"].casefold() for item in templates]
    if len(set(template_ids)) != len(template_ids) or len(set(template_names)) != len(
        template_names
    ):
        raise ValidationError("訂閱範本的識別碼和名稱不可重複。")

    subscriptions_value = raw.get("subscriptions", [])
    if isinstance(subscriptions_value, (str, bytes)) or not isinstance(
        subscriptions_value, Sequence
    ):
        raise ValidationError("訂閱規則必須是陣列。")
    subscriptions: list[dict[str, Any]] = []
    subscription_ids: set[str] = set()
    target_umos: set[str] = set()
    for item in subscriptions_value:
        subscription = normalize_subscription(item)
        if subscription["id"] in subscription_ids:
            raise ValidationError("訂閱識別碼不可重複。")
        if subscription["target_umo"] in target_umos:
            raise ValidationError("每個群組最多只能建立一條訂閱規則。")
        subscription_ids.add(subscription["id"])
        target_umos.add(subscription["target_umo"])
        subscriptions.append(subscription)

    if known_targets is not None:
        target_values: Any = (
            list(known_targets.values())
            if isinstance(known_targets, Mapping)
            else known_targets
        )
        registered_umos = {
            str(target.get("target_umo") or "").strip()
            for target in target_values
            if isinstance(target, Mapping)
        }
        orphaned = [
            subscription["target_umo"]
            for subscription in subscriptions
            if subscription["enabled"]
            and subscription["target_umo"] not in registered_umos
        ]
        if orphaned:
            raise ValidationError("訂閱規則包含尚未登記的群組目標。")

    return {
        "revision": revision,
        "enabled": _normalize_bool(raw.get("enabled", False), "外掛啟用狀態"),
        "source_mode": source_mode,
        "api_key": api_key,
        "poll_interval_seconds": poll_interval,
        "subscriptions": subscriptions,
        "admin_notifications_enabled": admin_notifications_enabled,
        "admin_notify_target_umo": admin_notify_target,
        "subscription_templates": templates,
    }


def normalize_group_target(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize one explicitly registered group target.

    Args:
        raw: Group registry mapping assembled by the AstrBot integration.

    Returns:
        Serializable normalized group target.

    Raises:
        ValidationError: Required target metadata is missing or too long.
    """
    if not isinstance(raw, Mapping):
        raise ValidationError("群組目標必須是物件。")
    target_umo = str(raw.get("target_umo") or "").strip()
    if not target_umo:
        raise ValidationError("群組目標缺少完整 UMO。")
    if len(target_umo) > 1024:
        raise ValidationError("群組目標 UMO 格式過長。")

    target_id = str(raw.get("id") or "").strip()
    if not target_id:
        digest = hashlib.sha256(target_umo.encode("utf-8")).hexdigest()[:16]
        target_id = f"target-{digest}"

    normalized: dict[str, Any] = {
        "id": _bounded_text(target_id, "群組目標識別碼", 128, required=True),
        "target_umo": target_umo,
        "platform_id": _bounded_text(
            raw.get("platform_id"), "平台實例識別碼", 256, required=True
        ),
        "platform_type": _bounded_text(
            raw.get("platform_type"), "平台類型", 128, required=True
        ),
        "group_id": _bounded_text(
            raw.get("group_id"), "群組識別碼", 256, required=True
        ),
        "display_name": _bounded_text(
            raw.get("display_name") or raw.get("group_id"),
            "群組顯示名稱",
            80,
            required=True,
        ),
        "registered_at": _normalize_timestamp(
            raw.get("registered_at") or datetime.now(TAIPEI_TIMEZONE)
        ),
        "enabled": _normalize_bool(raw.get("enabled", True), "群組目標啟用狀態"),
    }
    tested_at = raw.get("tested_at")
    normalized["tested_at"] = (
        _normalize_timestamp(tested_at) if tested_at not in (None, "") else None
    )
    return normalized


def normalize_group_registry(raw: Any) -> list[dict[str, Any]]:
    """Validate and normalize the explicitly registered group collection.

    Args:
        raw: Sequence of targets, or a mapping whose values are targets.

    Returns:
        Deduplicated normalized group target list.

    Raises:
        ValidationError: Registry structure or a target is invalid.
    """
    if raw is None:
        return []
    values: Any = list(raw.values()) if isinstance(raw, Mapping) else raw
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValidationError("群組登記資料必須是陣列或物件。")

    targets: list[dict[str, Any]] = []
    ids: set[str] = set()
    umos: set[str] = set()
    for item in values:
        target = normalize_group_target(item)
        if target["id"] in ids or target["target_umo"] in umos:
            raise ValidationError("群組登記資料含有重複目標。")
        ids.add(target["id"])
        umos.add(target["target_umo"])
        targets.append(target)
    return targets


def effective_api_key(
    settings: Mapping[str, Any],
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve the API key with the environment variable taking precedence.

    Args:
        settings: Normalized or partially normalized plugin settings.
        environ: Optional environment mapping, primarily for deterministic tests.

    Returns:
        Effective API key, or an empty string when none is configured.
    """
    environment = os.environ if environ is None else environ
    return str(environment.get("CWA_API_KEY") or settings.get("api_key") or "").strip()


def public_settings(
    settings: Mapping[str, Any],
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Create a dashboard-safe settings view without the API secret.

    Args:
        settings: Plugin settings containing an optional API key.
        environ: Optional environment mapping used to resolve key precedence.

    Returns:
        Settings copy with key presence and suffix metadata.
    """
    result = dict(settings)
    result.pop("api_key", None)
    key = effective_api_key(settings, environ)
    result["api_key_configured"] = bool(key)
    result["api_key_suffix"] = key[-4:] if key else ""
    result["api_key_from_environment"] = bool(
        (os.environ if environ is None else environ).get("CWA_API_KEY")
    )
    return result


def select_data_source(
    settings: Mapping[str, Any],
    source_state: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> SourceDecision:
    """Select API, RSS, or unavailable according to mode and health state.

    Args:
        settings: Plugin settings containing ``source_mode`` and optional key.
        source_state: Persisted source health information.
        environ: Optional environment mapping for API key resolution.

    Returns:
        Immutable source selection decision.
    """
    mode = str(settings.get("source_mode") or "auto").strip().lower()
    if mode not in SOURCE_MODES:
        mode = "auto"
    has_key = bool(effective_api_key(settings, environ))
    state = source_state or {}
    try:
        failures = max(0, int(state.get("api_consecutive_failures", 0)))
    except (TypeError, ValueError):
        failures = 0

    if mode == "rss":
        return SourceDecision(mode, "rss", False, "已設定為僅使用 RSS。", has_key)
    if mode == "api":
        if has_key:
            return SourceDecision(
                mode, "api", False, "已設定為僅使用開放資料 API。", True
            )
        return SourceDecision(
            mode,
            "unavailable",
            False,
            "僅 API 模式需要中央氣象署授權碼。",
            False,
        )
    if not has_key:
        return SourceDecision(mode, "rss", False, "未設定授權碼，使用官方 RSS。", False)
    if failures >= 3:
        return SourceDecision(
            mode,
            "rss",
            True,
            "開放資料 API 連續失敗三次，暫時改用官方 RSS。",
            True,
        )
    return SourceDecision(mode, "api", False, "授權碼可用，優先使用 API。", True)


def update_source_state(
    settings: Mapping[str, Any],
    source_state: Mapping[str, Any] | None,
    *,
    source: str,
    succeeded: bool,
    error: str | None = None,
    now: datetime | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Record one source attempt and recompute the active source.

    Args:
        settings: Current plugin settings.
        source_state: Existing serializable health state.
        source: Attempted source, either ``api`` or ``rss``.
        succeeded: Whether the attempt completed successfully.
        error: Optional sanitized error summary.
        now: Attempt time. Defaults to current Taipei time.
        environ: Optional environment mapping for source selection.

    Returns:
        Updated serializable health state.

    Raises:
        ValidationError: The source identifier is unsupported.
    """
    if source not in {"api", "rss"}:
        raise ValidationError("來源健康狀態只支援 api 或 rss。")
    state = default_source_state()
    if source_state:
        state.update(dict(source_state))
    timestamp = _normalize_timestamp(now or datetime.now(TAIPEI_TIMEZONE))

    if source == "api":
        state["api_available"] = bool(succeeded)
        if succeeded:
            state["api_consecutive_failures"] = 0
            state["last_api_success_at"] = timestamp
            state["last_api_error"] = None
        else:
            try:
                failures = int(state.get("api_consecutive_failures", 0))
            except (TypeError, ValueError):
                failures = 0
            state["api_consecutive_failures"] = max(0, failures) + 1
            state["last_api_error"] = str(error or "未知錯誤")[:500]
    else:
        state["rss_available"] = bool(succeeded)
        if succeeded:
            state["last_rss_success_at"] = timestamp
            state["last_rss_error"] = None
        else:
            state["last_rss_error"] = str(error or "未知錯誤")[:500]

    previous_source = str(state.get("active_source") or "")
    decision = select_data_source(settings, state, environ)
    state["active_source"] = decision.active_source
    state["requested_mode"] = decision.requested_mode
    state["is_fallback"] = decision.is_fallback
    if previous_source != decision.active_source:
        state["last_switch_at"] = timestamp
    return state


def event_fingerprint(event: Any) -> str:
    """Build the legacy content fingerprint for one alert event.

    API-only identifiers, RSS GUIDs, source names, and tracking query strings are
    deliberately excluded so a source switch does not replay the same warning.

    Args:
        event: Mapping, dataclass, or object representing an alert event.

    Returns:
        Lowercase hexadecimal SHA-256 digest.
    """
    category = _event_category(event)
    raw_title = unicodedata.normalize(
        "NFKC", str(_value(event, "title", "headline", default="") or "")
    )
    title = _canonical_fingerprint_text(
        _RSS_TITLE_PREFIX_PATTERN.sub("", raw_title, count=1)
    )
    bulletin = _normalize_bulletin(
        _value(event, "bulletin_no", "report_no", "serial_no", default="")
    )
    published = _canonical_event_time(
        _value(
            event,
            "published_at",
            "published_time",
            "sent_at",
            "update_time",
            default=None,
        )
    )
    areas = sorted(
        {
            canonical
            for area in _event_areas(event)
            if (canonical := _canonical_fingerprint_text(area))
        }
    )
    description = _canonical_fingerprint_text(
        _value(event, "description", "summary", "content", default="")
    )
    parts = [category, title, bulletin, published, "|".join(areas), description]
    canonical = "\x1f".join(parts)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def event_identity_keys(event: Any) -> tuple[str, ...]:
    """Return verified identity candidates followed by the legacy content hash.

    Source-scoped identifiers must have a version timestamp and are never
    compared between API and RSS. Matching across sources requires an official
    report key; publication time alone never identifies an event.

    Args:
        event: Normalized alert event.

    Returns:
        Identity candidates, from strongest to legacy.
    """
    category = _event_category(event)
    cancelled = "cancel" if _value(event, "is_cancellation", default=False) else "live"
    source = str(_value(event, "source", default="") or "")
    issue = _parse_datetime(_event_issue_at(event))
    issued = _canonical_event_time(issue) if issue else ""
    bulletin = _normalize_bulletin(_value(event, "bulletin_no", default=""))
    update = (
        "update"
        if str(_value(event, "msg_type", default="") or "").lower() == "update"
        else ""
    )
    keys: list[str] = []

    def add(*parts: str) -> None:
        payload = "\x1f".join((category, cancelled, update, *parts))
        keys.append(f"event:v2:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}")

    report = ""
    quake_scope: tuple[str, ...] = ()
    if category == "tsunami":
        report = str(_value(event, "tsunami_report", default="") or "")
        if issued and re.fullmatch(r"[0-9]{6}(?:0[1-9]|[1-9][0-9])", report):
            add("tsunami-report", report, issued)
    elif category in {"significant_earthquake", "local_earthquake"}:
        report = str(_value(event, "earthquake_report", default="") or "")
        # The annual number can include the ROC year in structured data. The
        # suffix 000 is not a numbered report and must never be a shared key.
        if (
            issue
            and re.fullmatch(r"[0-9]{6}", report)
            and int(report[:3]) == _as_taipei(issue).year - 1911
        ):
            report = report[-3:]
        if (
            category == "significant_earthquake"
            and issue
            and re.fullmatch(r"[0-9]{1,3}", report)
            and int(report) > 0
        ):
            report = str(int(report))
            add("earthquake-report", report, issued, bulletin)
        else:
            quake_scope = (
                _canonical_event_time(_value(event, "origin_at")),
                _canonical_fingerprint_text(_value(event, "location", "epicenter")),
            )

    identifier = str(_value(event, "official_id", "guid", default="") or "").strip()
    id_kind = str(_value(event, "official_id_kind", default="") or "")
    if not id_kind:
        id_kind = {"api": "api", "rss": "rss_guid"}.get(source, "")
    real_id = (
        0 < len(identifier) <= 256
        and not any(ord(char) < 32 for char in identifier)
        and not identifier.lower().startswith(("http:", "https:", "//", "/"))
        and not re.fullmatch(r"[A-Z]-[A-Z]\d{4}-\d{3}", identifier)
        and not (
            category in {"significant_earthquake", "local_earthquake"}
            and re.fullmatch(r"(?:[0-9]{3})?000|0", identifier)
        )
    )
    if (
        issued
        and real_id
        and (
            (source == "api" and id_kind in {"api", "cap", "earthquake"})
            or (source == "rss" and id_kind == "rss_guid")
        )
    ):
        # A single CAP envelope may contain separate areas/levels. A county
        # used to route messages is not enough to distinguish those entries.
        scope = ()
        if id_kind == "cap" or category not in NATIONAL_ALERT_TYPES:
            scope = tuple(
                sorted(
                    {
                        canonical
                        for area in _alert_display_areas(event)
                        if (canonical := _canonical_fingerprint_text(area))
                    }
                )
            )
        if id_kind != "cap" or scope:
            label = (
                _canonical_fingerprint_text(_value(event, "title", default=""))
                if id_kind == "cap"
                else ""
            )
            add(
                "source",
                source,
                id_kind,
                str(_value(event, "cap_sender", default="") or "")
                if id_kind == "cap"
                else "",
                identifier,
                issued,
                bulletin,
                report,
                *quake_scope,
                label,
                *scope,
            )

    legacy = event_fingerprint(event)
    add(
        "content",
        legacy,
        issued,
        report,
        *quake_scope,
        _canonical_fingerprint_text(_value(event, "instruction", default="")),
        *sorted(
            {_canonical_fingerprint_text(area) for area in _alert_display_areas(event)}
        ),
    )
    return (*keys, legacy)


def cold_warning_content_key(event: Any) -> str:
    """Identify unchanged low-temperature warning content for delivery.

    Args:
        event: Normalized alert event.

    Returns:
        Content digest for the dedicated cold dataset, or an empty string.
    """
    if (
        _event_category(event) != "cold"
        or _value(event, "source") != "api"
        or _value(event, "dataset_id") != "W-C0033-004"
    ):
        return ""
    parts = (
        _normalized_text(_value(event, "title")),
        _normalized_text(_value(event, "description")),
        _normalize_bulletin(_value(event, "bulletin_no")),
        bool(_value(event, "is_cancellation")),
        tuple(sorted({_normalized_text(area) for area in _event_areas(event)})),
        tuple(sorted({_normalized_text(area) for area in _alert_display_areas(event)})),
    )
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()


def subscription_accepts_event(subscription: Mapping[str, Any], event: Any) -> bool:
    """Check category and city filters for one subscription and event.

    Args:
        subscription: Normalized subscription rule.
        event: Mapping, dataclass, or alert object.

    Returns:
        True when the rule should receive the event.
    """
    if not bool(subscription.get("enabled", False)):
        return False
    category = _event_category(event)
    selected_types = {
        _CATEGORY_ALIASES.get(str(value), str(value))
        for value in subscription.get("alert_types", [])
    }
    if category not in selected_types:
        return False
    if category in NATIONAL_ALERT_TYPES:
        return True

    selected_cities: set[str] = set()
    for value in subscription.get("cities", []):
        try:
            selected_cities.add(normalize_city(value))
        except ValidationError:
            continue
    if not selected_cities:
        return False

    affected_cities = _cities_mentioned(_event_areas(event))
    if not affected_cities:
        return True
    return bool(selected_cities.intersection(affected_cities))


def filter_subscriptions(
    subscriptions: Sequence[Mapping[str, Any]], event: Any
) -> list[Mapping[str, Any]]:
    """Return enabled subscriptions matching one alert event.

    Args:
        subscriptions: Subscription rules to evaluate.
        event: Alert event to filter.

    Returns:
        Matching rules in input order.
    """
    return [
        subscription
        for subscription in subscriptions
        if subscription_accepts_event(subscription, event)
    ]


def format_weather_forecast(forecast: Any, *, max_periods: int = 3) -> str:
    """Format a CWA forecast as Traditional Chinese plain text.

    Args:
        forecast: Mapping, dataclass, or object with city and period data.
        max_periods: Maximum number of forecast periods to display.

    Returns:
        Plain-text forecast preserving the provider's original wording.

    Raises:
        ValueError: ``max_periods`` is not positive.
    """
    if max_periods <= 0:
        raise ValueError("max_periods 必須大於零。")
    city = str(
        _value(forecast, "city", "location_name", "location", default="未指定縣市")
        or "未指定縣市"
    ).strip()
    try:
        city = normalize_city(city)
    except ValidationError:
        pass

    lines = [f"【{city} 36 小時天氣預報】"]
    issued_at = _value(
        forecast,
        "issued_at",
        "published_at",
        "update_time",
        default=None,
    )
    if issued_at:
        lines.append(f"更新時間：{_display_time(issued_at)}")

    periods = _value(forecast, "periods", "time_periods", default=[])
    if not isinstance(periods, Sequence) or isinstance(periods, (str, bytes)):
        periods = []
    for index, period in enumerate(periods[:max_periods], start=1):
        start = _value(period, "start_time", "start", default=None)
        end = _value(period, "end_time", "end", default=None)
        time_range = _display_forecast_range(start, end)
        period_parts = [f"{index}. {time_range}"]

        weather = _value(period, "weather", "description", "wx", default=None)
        if weather not in (None, ""):
            period_parts.append(str(weather).strip())
        probability = _value(
            period,
            "rain_probability",
            "precipitation_probability",
            "pop",
            default=None,
        )
        if probability not in (None, ""):
            probability_text = str(probability).strip()
            if not probability_text.endswith("%"):
                probability_text += "%"
            period_parts.append(f"降雨 {probability_text}")
        minimum = _value(
            period, "min_temperature", "min_temp", "minimum_temperature", default=None
        )
        maximum = _value(
            period, "max_temperature", "max_temp", "maximum_temperature", default=None
        )
        if minimum not in (None, "") or maximum not in (None, ""):
            minimum_text = str(minimum).strip() if minimum not in (None, "") else "—"
            maximum_text = str(maximum).strip() if maximum not in (None, "") else "—"
            period_parts.append(f"{minimum_text}～{maximum_text} °C")
        comfort = _value(period, "comfort", "comfort_index", "ci", default=None)
        if comfort not in (None, ""):
            period_parts.append(f"舒適度 {str(comfort).strip()}")
        lines.append("｜".join(period_parts))

    if not periods:
        lines.append("目前沒有可顯示的預報時段。")
    link = _clean_url(str(_value(forecast, "link", "url", default="") or ""))
    if link:
        lines.append(f"\n{link}")
    return "\n".join(lines)


def save_weather_card(forecasts: Sequence[Any], destination: Any) -> str:
    """Render a readable, Traditional Chinese-first overview of city forecasts."""
    from pathlib import Path

    from PIL import Image, ImageDraw, ImageFont

    city_labels = {
        "臺北市": "TAIPEI",
        "新北市": "NEW TAIPEI",
        "桃園市": "TAOYUAN",
        "臺中市": "TAICHUNG",
        "臺南市": "TAINAN",
        "高雄市": "KAOHSIUNG",
        "基隆市": "KEELUNG",
        "新竹縣": "HSINCHU CO.",
        "新竹市": "HSINCHU CITY",
        "苗栗縣": "MIAOLI",
        "彰化縣": "CHANGHUA",
        "南投縣": "NANTOU",
        "雲林縣": "YUNLIN",
        "嘉義縣": "CHIAYI CO.",
        "嘉義市": "CHIAYI CITY",
        "屏東縣": "PINGTUNG",
        "宜蘭縣": "YILAN",
        "花蓮縣": "HUALIEN",
        "臺東縣": "TAITUNG",
        "澎湖縣": "PENGHU",
        "金門縣": "KINMEN",
        "連江縣": "LIENCHIANG",
    }
    selected = list(forecasts)
    if not selected:
        raise ValueError("沒有可繪製的天氣預報。")

    cjk_font_paths = (
        Path(__file__).with_name("fonts") / "NotoSansCJKtc-Regular.otf",
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
        Path("/usr/share/fonts/truetype/arphic/uming.ttc"),
    )
    latin_font_paths = (
        Path(r"C:\Windows\Fonts\segoeui.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    )
    font_path = next((path for path in cjk_font_paths if path.is_file()), None)
    if font_path is None:
        font_path = next((path for path in latin_font_paths if path.is_file()), None)
    has_cjk_font = font_path in cjk_font_paths

    def font(size: int, *, bold: bool = False) -> Any:
        if font_path is not None:
            selected_path = font_path
            if bold and has_cjk_font and Path(r"C:\Windows\Fonts\msyhbd.ttc").is_file():
                selected_path = Path(r"C:\Windows\Fonts\msyhbd.ttc")
            elif bold and not has_cjk_font:
                bold_path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
                if bold_path.is_file():
                    selected_path = bold_path
            return ImageFont.truetype(str(selected_path), size=size)
        return ImageFont.load_default(size=size)

    def short_weather(value: Any) -> str:
        text = str(value or "").strip()
        if has_cjk_font:
            return text or "天氣資料未提供"
        if any(word in text for word in ("雷", "雷雨", "雷暴")):
            return "THUNDERSTORMS"
        if any(word in text for word in ("雨", "陣雨")):
            return "SHOWERS"
        if "霧" in text:
            return "FOG"
        if "風" in text:
            return "WINDY"
        if "晴" in text:
            return "SUNNY"
        if "雲" in text:
            return "CLOUDY"
        return text[:24] if text.isascii() else "FORECAST"

    width = 1120
    outer = 32
    header_height = 144
    row_top = 194
    row_height = 178
    row_gap = 14
    height = row_top + len(selected) * (row_height + row_gap) - row_gap + outer
    image = Image.new("RGB", (width, height), "#eef3f1")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (outer, 22, width - outer, header_height + 22),
        radius=24,
        fill="#123c35",
    )
    logo_path = Path(__file__).with_name("logo.png")
    if logo_path.is_file():
        try:
            with Image.open(logo_path) as logo_source:
                logo = logo_source.convert("RGBA")
                logo.thumbnail((58, 58), Image.Resampling.LANCZOS)
                image.paste(logo, (56, 56), logo)
        except OSError:
            pass
    title = "臺灣天氣預報" if has_cjk_font else "TAIWAN WEATHER"
    subtitle = (
        "未來 36 小時"
        if has_cjk_font
        else "36-HOUR OUTLOOK"
    )
    draw.text((150, 48), title, font=font(38, bold=True), fill="#ffffff")
    draw.text(
        (152, 104), subtitle, font=font(20), fill="#c8e6da"
    )

    for index, forecast in enumerate(selected):
        y = row_top + index * (row_height + row_gap)
        periods = list(getattr(forecast, "periods", ()) or ())[:3]
        draw.rounded_rectangle(
            (outer, y, width - outer, y + row_height),
            radius=20,
            fill="#ffffff",
            outline="#dbe6e1",
            width=1,
        )
        city = str(getattr(forecast, "city", "") or "")
        city_label = city if has_cjk_font else city_labels.get(city, city[:16].upper())
        city_font = font(31, bold=True)
        while draw.textbbox((0, 0), city_label, font=city_font)[2] > 190:
            city_font = font(max(20, city_font.size - 2), bold=True)
            if city_font.size <= 20:
                break
        draw.text((58, y + 37), city_label, font=city_font, fill="#153f37")
        draw.line((246, y + 24, 246, y + row_height - 24), fill="#e2ebe7", width=2)

        for period_index in range(3):
            x = 274 + period_index * 270
            if period_index:
                draw.line((x - 15, y + 26, x - 15, y + row_height - 26), fill="#edf1ef", width=1)
            if period_index >= len(periods):
                empty_text = "暫無資料" if has_cjk_font else "NO DATA"
                draw.text((x, y + 56), empty_text, font=font(20), fill="#77847e")
                continue
            period = periods[period_index]
            start = _value(period, "start_time", "start", default=None)
            end = _value(period, "end_time", "end", default=None)
            time_label = _display_forecast_range(
                start, end, show_both_dates=True
            )
            draw.text((x, y + 20), time_label, font=font(15), fill="#6e7d76")
            weather = short_weather(
                _value(period, "weather", "description", "wx", default="")
            )
            draw.text((x, y + 47), weather, font=font(19, bold=True), fill="#153f37")
            minimum = str(
                _value(period, "min_temperature", "min_temp", default="—") or "—"
            )
            maximum = str(
                _value(period, "max_temperature", "max_temp", default="—") or "—"
            )
            draw.text(
                (x, y + 76),
                f"{minimum}° － {maximum}°",
                font=font(29, bold=True),
                fill="#183e37",
            )
            raw_rain = _value(
                period,
                "rain_probability",
                "precipitation_probability",
                "pop",
                default=None,
            )
            rain_text = str(raw_rain).strip().rstrip("%") if raw_rain not in (None, "") else "—"
            rain_label = f"降雨機率 {rain_text}%" if has_cjk_font else f"RAIN {rain_text}%"
            draw.text((x, y + 133), rain_label, font=font(15), fill="#566b63")
            try:
                rain_value = max(0, min(100, int(float(rain_text))))
            except (TypeError, ValueError):
                rain_value = 0
            bar_left, bar_top, bar_width, bar_height = x + 130, y + 139, 105, 8
            draw.rounded_rectangle(
                (bar_left, bar_top, bar_left + bar_width, bar_top + bar_height),
                radius=4,
                fill="#e2ece8",
            )
            if rain_value:
                fill_width = max(8, round(bar_width * rain_value / 100))
                draw.rounded_rectangle(
                    (bar_left, bar_top, bar_left + fill_width, bar_top + bar_height),
                    radius=4,
                    fill="#4f9f88",
                )
    image.save(destination, format="PNG", optimize=True)
    return str(destination)


def format_alert_event(event: Any) -> str:
    """Format one CWA alert as Traditional Chinese plain text.

    Args:
        event: Mapping, dataclass, or object representing an alert.

    Returns:
        Plain-text alert with official wording and source attribution.
    """
    category = _event_category(event)
    default_title = ALERT_TYPE_LABELS[category]
    cancelled = bool(
        _value(event, "is_cancellation", "is_cancelled", "cancelled", default=False)
    )
    published = _event_issue_at(event)
    title = _display_alert_title(event, published) or default_title
    description = str(
        _value(event, "description", "summary", "content", default="") or ""
    ).strip()
    description = re.split(
        r"(?im)^\s*(?:[二三四五六七八九十]+[、.．]\s*)?注意\s*[（(]?警戒[）)]?\s*事項.*$",
        description,
        maxsplit=1,
    )[0].strip()
    description = re.sub(
        r"(?:[，,、]\s*)?請(?:注意(?:防範)?|嚴加戒備|提高警覺|小心|留意|防範)[^。！？.!?]*[。！？.!?]?\s*$",
        "",
        description,
    )
    if _normalized_text(description) == _normalized_text(title):
        description = ""
    if cancelled and not re.search(r"解除|取消|撤銷|終止|結束", title):
        title += "（解除）"
    lines = [f"【中央氣象署｜{title}】"]

    bulletin = _value(event, "bulletin_no", "report_no", "serial_no", default=None)
    if bulletin:
        number = _normalize_bulletin(bulletin)
        displayed_number = re.search(
            r"第\s*([0-9]+)\s*報",
            unicodedata.normalize("NFKC", f"{title} {description}"),
        )
        if not displayed_number or _normalize_bulletin(displayed_number[1]) != number:
            lines.append(f"報次：{str(bulletin).strip()}")

    is_earthquake = category in {"significant_earthquake", "local_earthquake"}
    origin = _value(event, "origin_at", default=None) if is_earthquake else None
    if origin:
        lines.append(f"發震時間：{_display_time(origin, seconds=True)}")
    elif published:
        lines.append(f"發布時間：{_display_time(published)}")

    if is_earthquake:
        lines.extend(_earthquake_details(event, description))

    if description:
        lines.append(f"\n{description}")
    link = _clean_url(str(_value(event, "link", "url", default="") or ""))
    if link:
        lines.append(f"\n{link}")
    return "\n".join(lines)


def split_message(
    text: str,
    max_chars: int = MAX_MESSAGE_LENGTH,
    *,
    limit: int | None = None,
) -> list[str]:
    """Split plain text into platform-safe chunks without losing content.

    Paragraph and line boundaries are preferred. Hard splitting is only used
    when an individual unbroken segment itself exceeds the configured limit.

    Args:
        text: Plain text to split.
        max_chars: Maximum number of Python characters in each chunk.
        limit: Backward-compatible keyword override for ``max_chars``.

    Returns:
        Non-empty chunks, each no longer than ``limit``.

    Raises:
        ValueError: The selected character limit is not positive.
    """
    selected_limit = max_chars if limit is None else limit
    if selected_limit <= 0:
        raise ValueError("訊息長度上限必須大於零。")
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []

    pieces: list[str] = []
    for paragraph in normalized.split("\n\n"):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        pieces.extend(_split_long_segment(paragraph, selected_limit))

    chunks: list[str] = []
    current = ""
    for piece in pieces:
        separator = "\n\n" if current else ""
        if len(current) + len(separator) + len(piece) <= selected_limit:
            current += separator + piece
            continue
        if current:
            chunks.append(current)
        current = piece
    if current:
        chunks.append(current)
    return chunks


def event_is_recent(
    event: Any,
    *,
    now: datetime | None = None,
    window_minutes: int = 5,
) -> bool:
    """Check whether an event falls inside a symmetric freshness window.

    The small future allowance handles clock skew between the bot host and the
    official feed. This is intended for first-start earthquake baselining.

    Args:
        event: Alert event mapping, dataclass, or object.
        now: Comparison time. Defaults to current Taipei time.
        window_minutes: Maximum absolute age in minutes.

    Returns:
        True when the published time is parseable and inside the window.

    Raises:
        ValueError: ``window_minutes`` is negative.
    """
    if window_minutes < 0:
        raise ValueError("事件新鮮度時間窗不可為負數。")
    published = _parse_datetime(
        _value(
            event,
            "published_at",
            "published_time",
            "sent_at",
            default=None,
        )
    )
    if published is None:
        return False
    current = now or datetime.now(TAIPEI_TIMEZONE)
    if current.tzinfo is None:
        current = current.replace(tzinfo=TAIPEI_TIMEZONE)
    age = abs(current.astimezone(timezone.utc) - published.astimezone(timezone.utc))
    return age <= timedelta(minutes=window_minutes)


def should_download_typhoon_bulletin(event: Any) -> bool:
    """Check whether an alert requires the official typhoon bulletin image.

    Args:
        event: Alert event mapping, dataclass, or object.

    Returns:
        True only for an active sea or sea-and-land typhoon warning.
    """
    if _event_category(event) != "typhoon":
        return False
    if bool(
        _value(event, "is_cancellation", "is_cancelled", "cancelled", default=False)
    ):
        return False
    text = "\n".join(
        str(_value(event, name, default="") or "") for name in ("title", "description")
    )
    return "海上" in text and "颱風警報" in text


def forecast_slot_key(target_umo: str, date: str, send_time: str) -> str:
    """Build a compact stable key for one target's daily forecast slot.

    Args:
        target_umo: Full unified message origin.
        date: Local calendar date in ISO format.
        send_time: Scheduled local time in HH:MM format.

    Returns:
        Stable non-secret slot key.

    Raises:
        ValidationError: Date or time format is invalid.
    """
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except (TypeError, ValueError) as exc:
        raise ValidationError("天氣播報日期格式必須是 YYYY-MM-DD。") from exc
    if not _TIME_PATTERN.fullmatch(str(send_time or "")):
        raise ValidationError("天氣播報時間格式必須是 HH:MM。")
    digest = hashlib.sha256(str(target_umo).encode("utf-8")).hexdigest()[:16]
    return f"forecast:{digest}:{date}:{send_time}"


def due_forecast_slots(
    subscription: Mapping[str, Any],
    sent_slot_keys: Collection[str] | Mapping[str, Any],
    *,
    now: datetime | None = None,
    grace_minutes: int = 30,
) -> list[ForecastSlot]:
    """Return unsent forecast slots inside the allowed late-send window.

    Yesterday is also checked so a 23:xx schedule can be delivered shortly
    after midnight without widening the normal 30-minute recovery window.

    Args:
        subscription: Normalized subscription rule.
        sent_slot_keys: Collection or mapping of already completed slot keys.
        now: Current time. Naive values are interpreted as Taipei local time.
        grace_minutes: Inclusive late-send allowance in minutes.

    Returns:
        Due slots ordered by their scheduled instant.

    Raises:
        ValueError: ``grace_minutes`` is negative.
    """
    if grace_minutes < 0:
        raise ValueError("補送時間窗不可為負數。")
    if not bool(subscription.get("enabled", False)) or not bool(
        subscription.get("forecast_enabled", False)
    ):
        return []
    current = _as_taipei(now or datetime.now(TAIPEI_TIMEZONE))
    sent = (
        set(sent_slot_keys.keys())
        if isinstance(sent_slot_keys, Mapping)
        else set(sent_slot_keys)
    )
    candidates: list[tuple[datetime, ForecastSlot]] = []
    for day_offset in (1, 0):
        local_date = (current - timedelta(days=day_offset)).date()
        for send_time in subscription.get("forecast_times", []):
            send_time = str(send_time)
            if not _TIME_PATTERN.fullmatch(send_time):
                continue
            hour, minute = (int(part) for part in send_time.split(":"))
            scheduled = datetime(
                local_date.year,
                local_date.month,
                local_date.day,
                hour,
                minute,
                tzinfo=TAIPEI_TIMEZONE,
            )
            if not scheduled <= current <= scheduled + timedelta(minutes=grace_minutes):
                continue
            date_text = local_date.isoformat()
            key = forecast_slot_key(
                str(subscription.get("target_umo") or ""), date_text, send_time
            )
            if key not in sent:
                candidates.append((scheduled, ForecastSlot(date_text, send_time, key)))
    candidates.sort(key=lambda item: item[0])
    return [slot for _, slot in candidates]


def mark_event_seen(
    seen_events: Mapping[str, Any] | None,
    event: Any,
    *,
    fingerprint: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record an event fingerprint and prune the resulting state.

    Args:
        seen_events: Existing fingerprint-to-record mapping.
        event: Alert event to mark.
        fingerprint: Previously resolved identity for source or version aliases.
        now: Observation time.

    Returns:
        New pruned seen-event mapping.
    """
    result = dict(seen_events or {})
    fingerprint = fingerprint or event_fingerprint(event)
    timestamp = _normalize_timestamp(now or datetime.now(TAIPEI_TIMEZONE))
    existing = result.get(fingerprint)
    record = dict(existing) if isinstance(existing, Mapping) else {}
    first_seen = (
        existing.get("first_seen_at")
        if isinstance(existing, Mapping) and existing.get("first_seen_at")
        else timestamp
    )
    record.update(
        {
            "fingerprint": fingerprint,
            "category": _event_category(event),
            "first_seen_at": first_seen,
            "last_seen_at": timestamp,
        }
    )
    result[fingerprint] = record
    return prune_seen_events(result, now=now)


def event_was_seen(seen_events: Mapping[str, Any] | None, event: Any) -> bool:
    """Check whether an event fingerprint is already stored.

    Args:
        seen_events: Existing fingerprint-to-record mapping.
        event: Alert event to check.

    Returns:
        True when the event is present in state.
    """
    return event_fingerprint(event) in (seen_events or {})


def prune_seen_events(
    seen_events: Mapping[str, Any] | None,
    *,
    now: datetime | None = None,
    retention_days: int = STATE_RETENTION_DAYS,
    max_entries: int = STATE_MAX_ENTRIES,
) -> dict[str, Any]:
    """Remove expired, malformed, and excess seen-event records.

    Args:
        seen_events: Fingerprint-to-record mapping.
        now: Current time used for retention comparison.
        retention_days: Maximum record age in days.
        max_entries: Maximum retained records after age pruning.

    Returns:
        New mapping ordered from newest to oldest.

    Raises:
        ValueError: Retention or entry limits are invalid.
    """
    return _prune_records(
        seen_events,
        timestamp_fields=("last_seen_at", "first_seen_at"),
        now=now,
        retention_days=retention_days,
        max_entries=max_entries,
    )


def delivery_key(event_fingerprint_value: str, target_umo: str, part: str) -> str:
    """Build a stable key for one event/target/message-part delivery.

    Args:
        event_fingerprint_value: Event SHA-256 identity.
        target_umo: Full unified message origin.
        part: ``text`` or ``image``.

    Returns:
        Stable delivery-state key.

    Raises:
        ValidationError: The part is unsupported.
    """
    if part not in {"text", "image", *MEDIA_LABELS, *MANUAL_MEDIA_LABELS}:
        raise ValidationError("傳送內容類型無效。")
    target_digest = hashlib.sha256(str(target_umo).encode("utf-8")).hexdigest()[:16]
    return f"{event_fingerprint_value}:{target_digest}:{part}"


def mark_delivery_status(
    delivery_status: Mapping[str, Any] | None,
    *,
    event_fingerprint_value: str,
    target_umo: str,
    part: str,
    succeeded: bool,
    unconfirmed: bool = False,
    error: str | None = None,
    content: Mapping[str, Any] | None = None,
    source: str | None = None,
    dataset_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record one text or image delivery attempt and prune state.

    Args:
        delivery_status: Existing delivery state mapping.
        event_fingerprint_value: Event SHA-256 identity.
        target_umo: Full unified message origin.
        part: ``text`` or ``image``.
        succeeded: Whether AstrBot accepted the delivery.
        unconfirmed: A platform call ended without a positive or negative receipt.
        error: Optional sanitized failure summary.
        content: Optional snapshot of the attempted delivery.
        source: Optional alert source, either ``api`` or ``rss``.
        dataset_id: Optional CWA API dataset identifier.
        now: Attempt time.

    Returns:
        New pruned delivery-state mapping.
    """
    result = dict(delivery_status or {})
    key = delivery_key(event_fingerprint_value, target_umo, part)
    previous = result.get(key)
    try:
        attempts = (
            int(previous.get("attempts", 0)) if isinstance(previous, Mapping) else 0
        )
    except (TypeError, ValueError):
        attempts = 0
    timestamp = _normalize_timestamp(now or datetime.now(TAIPEI_TIMEZONE))
    delivered_at = (
        timestamp
        if succeeded
        else previous.get("delivered_at")
        if isinstance(previous, Mapping)
        else None
    )
    result[key] = {
        "event_fingerprint": str(event_fingerprint_value),
        "target_umo": str(target_umo),
        "part": part,
        "status": "success"
        if succeeded
        else "unconfirmed"
        if unconfirmed
        else "failed",
        "attempts": max(0, attempts) + 1,
        "first_attempt_at": (
            previous.get("first_attempt_at", timestamp)
            if isinstance(previous, Mapping)
            else timestamp
        ),
        "last_attempt_at": timestamp,
        "delivered_at": delivered_at,
        "error": (
            None
            if succeeded
            else str(error or ("平台未確認是否送達。" if unconfirmed else "未知錯誤"))[
                :500
            ]
        ),
    }
    if content is not None:
        result[key]["content"] = dict(content)
    if source in {"api", "rss"}:
        result[key]["source"] = source
    if dataset_id and source == "api":
        result[key]["dataset_id"] = str(dataset_id)[:64]
    return prune_delivery_status(result, now=now)


def delivery_succeeded(
    delivery_status: Mapping[str, Any] | None,
    event_fingerprint_value: str,
    target_umo: str,
    part: str,
) -> bool:
    """Check whether one event part was delivered successfully.

    Args:
        delivery_status: Existing delivery state mapping.
        event_fingerprint_value: Event SHA-256 identity.
        target_umo: Full unified message origin.
        part: ``text`` or ``image``.

    Returns:
        True only for a stored successful delivery.
    """
    key = delivery_key(event_fingerprint_value, target_umo, part)
    record = (delivery_status or {}).get(key)
    return isinstance(record, Mapping) and record.get("status") == "success"


def prune_delivery_status(
    delivery_status: Mapping[str, Any] | None,
    *,
    now: datetime | None = None,
    retention_days: int = STATE_RETENTION_DAYS,
    max_entries: int = STATE_MAX_ENTRIES,
) -> dict[str, Any]:
    """Remove expired, malformed, and excess delivery records.

    Args:
        delivery_status: Delivery-key-to-record mapping.
        now: Current time used for retention comparison.
        retention_days: Maximum record age in days.
        max_entries: Maximum retained records after age pruning.

    Returns:
        New mapping ordered from newest to oldest.

    Raises:
        ValueError: Retention or entry limits are invalid.
    """
    return _prune_records(
        delivery_status,
        timestamp_fields=("last_attempt_at", "delivered_at"),
        now=now,
        retention_days=retention_days,
        max_entries=max_entries,
    )


def normalize_registry(raw: Any) -> list[dict[str, Any]]:
    """Compatibility wrapper for group registry normalization.

    Args:
        raw: Sequence or mapping of explicitly registered group targets.

    Returns:
        Normalized group target list.
    """
    return normalize_group_registry(raw)


def alert_matches_subscription(event: Any, subscription: Mapping[str, Any]) -> bool:
    """Compatibility wrapper using event-first argument order.

    Args:
        event: Alert event mapping, dataclass, or object.
        subscription: Normalized subscription rule.

    Returns:
        True when the subscription should receive the event.
    """
    return subscription_accepts_event(subscription, event)


def format_alert(event: Any) -> str:
    """Compatibility wrapper for Traditional Chinese alert formatting.

    Args:
        event: Alert event mapping, dataclass, or object.

    Returns:
        Formatted alert text.
    """
    return format_alert_event(event)


def format_forecast(forecast: Any, *, max_periods: int = 3) -> str:
    """Compatibility wrapper for Traditional Chinese forecast formatting.

    Args:
        forecast: Forecast mapping, dataclass, or object.
        max_periods: Maximum number of periods to display.

    Returns:
        Formatted forecast text.
    """
    return format_weather_forecast(forecast, max_periods=max_periods)


def _normalize_bool(value: Any, field_name: str) -> bool:
    """Normalize a common JSON-compatible boolean representation.

    Args:
        value: Candidate boolean value.
        field_name: Traditional Chinese field label for errors.

    Returns:
        Normalized boolean.

    Raises:
        ValidationError: The value cannot be interpreted as a boolean.
    """
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in {"true", "1", "yes", "on"}:
            return True
        if candidate in {"false", "0", "no", "off"}:
            return False
    raise ValidationError(f"{field_name}必須是布林值。")


def _bounded_text(
    value: Any, field_name: str, max_length: int, *, required: bool
) -> str:
    """Validate one trimmed bounded string field.

    Args:
        value: Candidate text.
        field_name: Traditional Chinese field label for errors.
        max_length: Maximum character count.
        required: Whether blank text is rejected.

    Returns:
        Trimmed text.

    Raises:
        ValidationError: Required text is blank or too long.
    """
    text = str(value or "").strip()
    if required and not text:
        raise ValidationError(f"{field_name}不可空白。")
    if len(text) > max_length:
        raise ValidationError(f"{field_name}不可超過 {max_length} 個字元。")
    return text


def _value(obj: Any, *names: str, default: Any = None) -> Any:
    """Read the first available name from a mapping, dataclass, or object.

    Args:
        obj: Source mapping or object.
        *names: Candidate field names in priority order.
        default: Value returned when no field exists.

    Returns:
        First matching field value or ``default``.
    """
    if is_dataclass(obj) and not isinstance(obj, type):
        obj = asdict(obj)
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _event_category(event: Any) -> str:
    """Read an event category with a safe ``other`` fallback.

    Args:
        event: Alert event mapping or object.

    Returns:
        Canonical internal alert category.
    """
    value = str(
        _value(event, "category", "alert_type", "type", default="other") or "other"
    )
    return _CATEGORY_ALIASES.get(value, _CATEGORY_ALIASES.get(value.lower(), "other"))


def _event_issue_at(event: Any) -> Any:
    """Avoid relabeling an event's onset or earthquake origin as an issue time."""
    issued = _value(event, "issue_at", default=None)
    if issued is not None:
        return issued
    return _value(event, "published_at", "published_time", "sent_at", default=None)


def _alert_display_areas(event: Any) -> list[str]:
    """Prefer original CAP area descriptions over a county routing projection."""
    areas = _value(event, "display_areas", default=None)
    if areas:
        display = _event_areas({"areas": areas})
        if display:
            return display
    return _event_areas(event)


def _event_areas(event: Any) -> list[str]:
    """Extract non-empty affected-area strings from an event.

    Args:
        event: Alert event mapping or object.

    Returns:
        Deduplicated area strings in provider order.
    """
    value = _value(
        event,
        "areas",
        "affected_areas",
        "locations",
        "area",
        default=[],
    )
    if isinstance(value, str):
        values: Sequence[Any] = [value]
    elif isinstance(value, Sequence):
        values = value
    else:
        values = []
    areas: list[str] = []
    for item in values:
        if isinstance(item, Mapping):
            item = item.get("name") or item.get("location_name") or item.get("area")
        text = str(item or "").strip()
        if text and text not in areas:
            areas.append(text)
    return areas


def _cities_mentioned(areas: Sequence[str]) -> set[str]:
    """Find official cities mentioned anywhere in provider area text.

    Args:
        areas: Provider area descriptions.

    Returns:
        Set of official city names, empty when location is indeterminate.
    """
    text = " ".join(str(area) for area in areas)
    normalized_text = text.replace("台北", "臺北").replace("台中", "臺中")
    normalized_text = normalized_text.replace("台南", "臺南").replace("台東", "臺東")
    return {city for city in OFFICIAL_CITIES if city in normalized_text}


def _normalized_text(value: Any) -> str:
    """Normalize Unicode and whitespace for stable event identities.

    Args:
        value: Text-like value.

    Returns:
        NFKC-normalized single-line text.
    """
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).split())


def _canonical_fingerprint_text(value: Any) -> str:
    """Normalize semantically equivalent event text for stable identities.

    Whitespace and prose punctuation are ignored, while punctuation embedded
    between digits is retained so dates, times, ranges, and decimal values do
    not collapse into different numbers.

    Args:
        value: Provider text from an event title, body, or affected area.

    Returns:
        Case-folded canonical text suitable for event fingerprinting.
    """
    text = unicodedata.normalize("NFKC", str(value or "")).replace("台", "臺")
    result: list[str] = []
    for index, character in enumerate(text):
        if character.isspace():
            continue
        if unicodedata.category(character).startswith("P"):
            previous = text[index - 1] if index else ""
            following = text[index + 1] if index + 1 < len(text) else ""
            if character in {".", ":", "/", "-"} and (
                previous.isdigit() and following.isdigit()
            ):
                result.append(character)
            elif (
                character in {"+", "-"}
                and following.isdigit()
                and (not previous or not previous.isalnum())
            ):
                result.append(character)
            continue
        result.append(character.casefold())
    return "".join(result)


def _normalize_bulletin(value: Any) -> str:
    """Normalize numeric warning issue labels across API and RSS sources.

    Args:
        value: Bulletin value such as ``3`` or ``第 3 報``.

    Returns:
        Numeric issue string when recognized, otherwise normalized text.
    """
    text = _normalized_text(value)
    match = re.fullmatch(r"(?:第\s*)?(\d+)(?:\s*報)?", text)
    return str(int(match.group(1))) if match else text


def _parse_datetime(value: Any) -> datetime | None:
    """Parse datetime, ISO-8601, or RFC-2822 values.

    Args:
        value: Candidate datetime value.

    Returns:
        Timezone-aware datetime when parseable, otherwise ``None``.
    """
    if isinstance(value, datetime):
        parsed = value
    else:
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
        parsed = parsed.replace(tzinfo=TAIPEI_TIMEZONE)
    return parsed


def _as_taipei(value: datetime) -> datetime:
    """Convert a datetime to the fixed Taiwan civil timezone.

    Args:
        value: Aware or naive datetime.

    Returns:
        Aware datetime with the Taipei UTC+8 timezone.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=TAIPEI_TIMEZONE)
    return value.astimezone(TAIPEI_TIMEZONE)


def _normalize_timestamp(value: Any) -> str:
    """Normalize a timestamp to an ISO-8601 string.

    Args:
        value: Datetime or parseable timestamp text.

    Returns:
        ISO-8601 timestamp with second precision.

    Raises:
        ValidationError: The timestamp cannot be parsed.
    """
    parsed = _parse_datetime(value)
    if parsed is None:
        raise ValidationError(f"無效的日期時間：{value}")
    return parsed.isoformat(timespec="seconds")


def _canonical_event_time(value: Any) -> str:
    """Normalize event time to a UTC second for cross-source matching.

    Args:
        value: Event timestamp.

    Returns:
        UTC second string, or normalized original text when unparseable.
    """
    parsed = _parse_datetime(value)
    if parsed is None:
        return _normalized_text(value)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _display_time(value: Any, *, seconds: bool = False) -> str:
    """Format one timestamp for Traditional Chinese user messages.

    Args:
        value: Datetime or timestamp text.
        seconds: Include seconds for earthquake origin times.

    Returns:
        Taipei-local display time or the untouched source text.
    """
    parsed = _parse_datetime(value)
    if parsed is None:
        return str(value or "未提供").strip()
    pattern = "%Y/%m/%d %H:%M:%S" if seconds else "%Y/%m/%d %H:%M"
    return _as_taipei(parsed).strftime(pattern)


def _display_alert_title(event: Any, published: Any) -> str:
    """Drop duplicate RSS timestamps without dropping the cancellation verb."""
    title = str(_value(event, "title", "headline", default="") or "").strip()
    title = re.sub(
        r"^(?:交通部)?中央氣象署(?:\s*[|｜:：\-－—]\s*|\s+|發布|發佈)", "", title
    )
    issue = _parse_datetime(published)
    if issue:
        issue = _as_taipei(issue)
        prefix = (
            rf"^0?{issue.month}\s*/\s*0?{issue.day}\s+0?{issue.hour}\s*:\s*{issue.minute:02d}"
            r"(?:\s*:\s*[0-9]{2})?\s*(?:(?:發布|發佈)\s*[:：\-－—|｜]?\s*|(?=解除|取消|撤銷|結束|終止))"
        )
        title = re.sub(prefix, "", title, count=1)
    return title.strip()


def _earthquake_details(event: Any, description: str) -> list[str]:
    """List only structured earthquake details absent from the official prose."""
    fields = (
        ("規模", _value(event, "magnitude")),
        ("震央", _value(event, "location", "epicenter")),
        ("深度", _value(event, "depth_km")),
        ("最大震度", _value(event, "max_intensity")),
    )
    body = _canonical_fingerprint_text(description)
    extra = []
    for label, value in fields:
        if value in (None, ""):
            continue
        text = str(value).strip()
        token = _canonical_fingerprint_text(text)
        if token and label == "震央" and token in body:
            continue
        if token and re.search(
            rf"{label}(?:為|達)?{re.escape(token)}(?![0-9.強弱])", body
        ):
            continue
        if label == "深度" and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
            text += " 公里"
        extra.append(f"{label}：{text}")
    return ["｜".join(extra[start : start + 2]) for start in range(0, len(extra), 2)]


def _display_forecast_range(
    start: Any, end: Any, *, show_both_dates: bool = False
) -> str:
    """Shorten dates without obscuring a date change or replacing RSS labels."""
    first, last = _parse_datetime(start), _parse_datetime(end)
    if first and last:
        first, last = _as_taipei(first), _as_taipei(last)
        pattern = "%m/%d %H:%M" if show_both_dates else (
            "%m/%d %H:%M" if first.year == last.year else "%Y/%m/%d %H:%M"
        )
        end_pattern = (
            pattern
            if show_both_dates or first.date() != last.date()
            else "%H:%M"
        )
        return f"{first.strftime(pattern)}－{last.strftime(end_pattern)}"
    times = [_display_time(value) for value in (start, end) if value]
    return "－".join(times) or "預報時段未提供"


def _clean_url(value: str) -> str:
    """Remove tracking/cache query strings from an official display URL.

    Args:
        value: URL to display.

    Returns:
        URL without private query components, preserving a verified tsunami key.
    """
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return ""
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or "@" in parts.netloc
    ):
        return ""
    query = ""
    if (
        parts.scheme == "https"
        and parts.netloc.lower() in {"scweb.cwa.gov.tw", "scweb.cwa.gov.tw:443"}
        and parts.path == "/zh-tw/tsunami/details"
    ):
        codes = [
            v
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k == "fileString"
        ]
        if len(codes) == 1 and re.fullmatch(r"[0-9]{8}", codes[0]):
            query = f"fileString={codes[0]}"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _split_long_segment(segment: str, limit: int) -> list[str]:
    """Split one oversized paragraph at natural punctuation where possible.

    Args:
        segment: Non-empty paragraph text.
        limit: Maximum output length.

    Returns:
        Non-empty pieces no longer than the limit.
    """
    pieces: list[str] = []
    remaining = segment.strip()
    while len(remaining) > limit:
        window = remaining[: limit + 1]
        split_at = -1
        include_boundary = False
        for boundary in ("\n", "。", "！", "？", "；", "，", " "):
            candidate = window.rfind(boundary, 0, limit + 1)
            if candidate > split_at:
                split_at = candidate
                include_boundary = boundary not in {"\n", " "}
        if split_at < max(1, limit // 3):
            split_at = limit
            include_boundary = False
        elif include_boundary:
            split_at += 1
        piece = remaining[:split_at].strip()
        if not piece:
            piece = remaining[:limit]
            split_at = limit
        pieces.append(piece)
        remaining = remaining[split_at:].strip()
    if remaining:
        pieces.append(remaining)
    return pieces


def _prune_records(
    records: Mapping[str, Any] | None,
    *,
    timestamp_fields: Sequence[str],
    now: datetime | None,
    retention_days: int,
    max_entries: int,
) -> dict[str, Any]:
    """Prune a timestamped state mapping by age and count.

    Args:
        records: Key-to-record mapping.
        timestamp_fields: Timestamp fields in priority order.
        now: Current time for age comparison.
        retention_days: Maximum age in days.
        max_entries: Maximum number of records.

    Returns:
        New mapping ordered from newest to oldest.

    Raises:
        ValueError: Retention or count values are invalid.
    """
    if retention_days < 0:
        raise ValueError("保留天數不可為負數。")
    if max_entries < 0:
        raise ValueError("紀錄數量上限不可為負數。")
    current = _as_taipei(now or datetime.now(TAIPEI_TIMEZONE))
    cutoff = current - timedelta(days=retention_days)
    valid: list[tuple[datetime, str, dict[str, Any]]] = []
    for key, value in (records or {}).items():
        if not isinstance(value, Mapping):
            continue
        timestamp = None
        for field in timestamp_fields:
            timestamp = _parse_datetime(value.get(field))
            if timestamp is not None:
                break
        if timestamp is None or timestamp.astimezone(TAIPEI_TIMEZONE) < cutoff:
            continue
        valid.append((timestamp, str(key), dict(value)))
    valid.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return {key: value for _, key, value in valid[:max_entries]}


__all__ = [
    "ALERT_TYPES",
    "ALERT_TYPE_LABELS",
    "CITIES",
    "DEFAULT_FORECAST_TIMES",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_SETTINGS",
    "ForecastSlot",
    "MAX_MESSAGE_LENGTH",
    "NATIONAL_ALERT_TYPES",
    "OFFICIAL_CITIES",
    "SOURCE_MODES",
    "SourceDecision",
    "TAIPEI_TIMEZONE",
    "ValidationError",
    "alert_matches_subscription",
    "default_settings",
    "default_source_state",
    "delivery_key",
    "delivery_succeeded",
    "due_forecast_slots",
    "effective_api_key",
    "event_fingerprint",
    "event_identity_keys",
    "event_is_recent",
    "event_was_seen",
    "filter_subscriptions",
    "format_alert",
    "forecast_slot_key",
    "format_alert_event",
    "format_forecast",
    "format_weather_forecast",
    "mark_delivery_status",
    "mark_event_seen",
    "normalize_alert_type",
    "normalize_city",
    "normalize_group_registry",
    "normalize_group_target",
    "normalize_registry",
    "normalize_settings",
    "normalize_subscription",
    "prune_delivery_status",
    "prune_seen_events",
    "public_settings",
    "select_data_source",
    "should_download_typhoon_bulletin",
    "split_message",
    "subscription_accepts_event",
    "update_source_state",
]
