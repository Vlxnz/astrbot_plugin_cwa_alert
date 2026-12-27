from __future__ import annotations

import importlib.util
import sys
import unittest
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "service.py"
SPEC = importlib.util.spec_from_file_location("cwa_alert_service", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
service = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = service
SPEC.loader.exec_module(service)


@dataclass
class PeriodFixture:
    """Provide a cwa_client-compatible weather period fixture."""

    start_time: str
    end_time: str
    weather: str
    rain_probability: int
    min_temperature: int
    max_temperature: int
    comfort: str


@dataclass
class ForecastFixture:
    """Provide a cwa_client-compatible weather forecast fixture."""

    city: str
    periods: list[PeriodFixture]
    issued_at: str


class SettingsTests(unittest.TestCase):
    """Validate settings and registry normalization."""

    def test_defaults_are_independent_and_disabled(self) -> None:
        first = service.default_settings()
        second = service.default_settings()

        first["subscriptions"].append({"id": "changed"})

        self.assertFalse(second["enabled"])
        self.assertEqual(second["source_mode"], "auto")
        self.assertEqual(second["poll_interval_seconds"], 120)
        self.assertEqual(second["subscriptions"], [])

    def test_normalize_settings_preserves_secret_and_normalizes_rule(self) -> None:
        settings = service.normalize_settings(
            {
                "revision": 4,
                "enabled": "true",
                "source_mode": "AUTO",
                "poll_interval_seconds": "180",
                "subscriptions": [
                    {
                        "target_umo": "qq:group:123",
                        "cities": ["台北市", "臺北市", "高雄市"],
                        "forecast_times": ["18:30", "07:30", "07:30"],
                        "alert_types": ["颱風", "rain", "颱風"],
                    }
                ],
            },
            existing_api_key="secret",
        )

        self.assertEqual(settings["api_key"], "secret")
        self.assertEqual(settings["source_mode"], "auto")
        rule = settings["subscriptions"][0]
        self.assertTrue(rule["id"].startswith("subscription-"))
        self.assertEqual(rule["cities"], ["臺北市", "高雄市"])
        self.assertEqual(rule["forecast_times"], ["07:30", "18:30"])
        self.assertEqual(rule["alert_types"], ["typhoon", "rain"])

    def test_normalize_settings_rejects_invalid_and_duplicate_rules(self) -> None:
        with self.assertRaisesRegex(service.ValidationError, "60 至 600"):
            service.normalize_settings({"poll_interval_seconds": 30})
        with self.assertRaisesRegex(service.ValidationError, "至少需要選擇"):
            service.normalize_subscription({"target_umo": "qq:group:1", "cities": []})
        with self.assertRaisesRegex(service.ValidationError, "最多只能建立一條"):
            service.normalize_settings(
                {
                    "subscriptions": [
                        {
                            "id": "a",
                            "target_umo": "qq:group:1",
                            "cities": ["臺北市"],
                        },
                        {
                            "id": "b",
                            "target_umo": "qq:group:1",
                            "cities": ["高雄市"],
                        },
                    ]
                }
            )

    def test_group_registry_normalizes_and_rejects_duplicates(self) -> None:
        raw = {
            "one": {
                "target_umo": "qq:group:123",
                "platform_id": "qq-main",
                "platform_type": "aiocqhttp",
                "group_id": "123",
                "display_name": "防災群",
                "registered_at": "2026-07-12T08:00:00+08:00",
            }
        }
        targets = service.normalize_group_registry(raw)
        self.assertEqual(targets[0]["display_name"], "防災群")
        self.assertTrue(targets[0]["id"].startswith("target-"))

        with self.assertRaisesRegex(service.ValidationError, "重複目標"):
            service.normalize_group_registry([raw["one"], raw["one"]])

    def test_public_settings_never_returns_api_key(self) -> None:
        result = service.public_settings(
            {"api_key": "stored-secret", "source_mode": "auto"},
            {"CWA_API_KEY": "environment-secret"},
        )

        self.assertNotIn("api_key", result)
        self.assertTrue(result["api_key_configured"])
        self.assertEqual(result["api_key_suffix"], "cret")
        self.assertTrue(result["api_key_from_environment"])

    def test_subscription_template_and_admin_notice_settings_are_validated(self) -> None:
        template = {
            "id": "template-1",
            "name": "北部天氣",
            "cities": ["臺北市", "新北市"],
            "forecast_enabled": True,
            "forecast_times": ["07:30"],
            "alert_types": ["rain"],
            "weather_card_enabled": True,
        }
        settings = service.normalize_settings(
            {
                "subscription_templates": [template],
                "admin_notifications_enabled": True,
                "admin_notify_target_umo": "qq:group:ops",
            }
        )
        self.assertEqual(settings["subscription_templates"][0]["name"], "北部天氣")
        self.assertTrue(settings["subscription_templates"][0]["weather_card_enabled"])
        self.assertEqual(settings["admin_notify_target_umo"], "qq:group:ops")
        with self.assertRaisesRegex(service.ValidationError, "請先選擇通知群組"):
            service.normalize_settings({"admin_notifications_enabled": True})

    def test_known_targets_rejects_orphan_subscription(self) -> None:
        payload = {
            "subscriptions": [
                {
                    "target_umo": "qq:group:missing",
                    "cities": ["臺北市"],
                }
            ]
        }

        with self.assertRaisesRegex(service.ValidationError, "尚未登記"):
            service.normalize_settings(
                payload,
                [{"target_umo": "qq:group:registered"}],
            )

        payload["subscriptions"][0]["enabled"] = False
        settings = service.normalize_settings(
            payload,
            [{"target_umo": "qq:group:registered"}],
        )
        self.assertFalse(settings["subscriptions"][0]["enabled"])


class SourceSelectionTests(unittest.TestCase):
    """Validate API/RSS source choice and health transitions."""

    def test_auto_without_key_uses_rss_without_fallback_label(self) -> None:
        decision = service.select_data_source(
            {"source_mode": "auto", "api_key": ""}, {}, {}
        )

        self.assertEqual(decision.active_source, "rss")
        self.assertFalse(decision.is_fallback)
        self.assertEqual(decision.status_label, "RSS 模式")

    def test_auto_with_key_degrades_after_three_failures(self) -> None:
        settings = {"source_mode": "auto", "api_key": "key"}
        decision = service.select_data_source(
            settings, {"api_consecutive_failures": 3}, {}
        )

        self.assertEqual(decision.active_source, "rss")
        self.assertTrue(decision.is_fallback)
        self.assertEqual(decision.status_label, "RSS 降級中")

    def test_api_mode_without_key_is_explicitly_unavailable(self) -> None:
        decision = service.select_data_source(
            {"source_mode": "api", "api_key": ""}, {}, {}
        )

        self.assertEqual(decision.active_source, "unavailable")
        self.assertIn("需要", decision.reason)

    def test_environment_key_takes_precedence(self) -> None:
        settings = {"source_mode": "auto", "api_key": "stored"}
        self.assertEqual(
            service.effective_api_key(settings, {"CWA_API_KEY": "environment"}),
            "environment",
        )

    def test_successful_api_probe_recovers_from_fallback(self) -> None:
        settings = {"source_mode": "auto", "api_key": "key"}
        state = {
            "active_source": "rss",
            "api_consecutive_failures": 3,
            "is_fallback": True,
        }

        updated = service.update_source_state(
            settings,
            state,
            source="api",
            succeeded=True,
            now=datetime(2026, 7, 12, 9, 0, tzinfo=service.TAIPEI_TIMEZONE),
            environ={},
        )

        self.assertEqual(updated["api_consecutive_failures"], 0)
        self.assertEqual(updated["active_source"], "api")
        self.assertFalse(updated["is_fallback"])
        self.assertIsNotNone(updated["last_switch_at"])


class EventTests(unittest.TestCase):
    def test_new_categories_use_local_area_and_require_opt_in(self) -> None:
        rule = {
            "enabled": True,
            "cities": ["臺北市"],
            "alert_types": ["typhoon", "rain"],
        }
        for category in ("thunderstorm", "typhoon_wind", "mountain_rain"):
            with self.subTest(category=category):
                local_rule = {**rule, "alert_types": [category]}
                event = {"category": category, "areas": ["臺北市"]}
                self.assertFalse(service.subscription_accepts_event(rule, event))
                self.assertTrue(service.subscription_accepts_event(local_rule, event))
                event["areas"] = ["花蓮縣"]
                self.assertFalse(service.subscription_accepts_event(local_rule, event))
                self.assertFalse(service.should_download_typhoon_bulletin(event))

    """Validate event identity, filtering, and formatting."""

    def setUp(self) -> None:
        """Create a reusable normalized subscription."""
        self.subscription = service.normalize_subscription(
            {
                "target_umo": "qq:group:123",
                "cities": ["臺北市"],
                "alert_types": ["typhoon", "rain", "fog"],
            }
        )

    def test_fingerprint_ignores_source_ids_and_timezone_representation(self) -> None:
        api_event = {
            "source": "api",
            "official_id": "API-123",
            "category": "typhoon",
            "title": "海上颱風警報",
            "bulletin_no": "第 3 報",
            "published_at": "2026-07-12T08:30:00+08:00",
            "areas": ["臺灣東部海面"],
            "link": "https://example.test/api?id=secret",
        }
        rss_event = {
            "source": "rss",
            "guid": "RSS-999",
            "category": "typhoon",
            "title": "海上颱風警報",
            "report_no": "3",
            "published_at": "2026-07-12T00:30:00Z",
            "areas": ["臺灣東部海面"],
            "link": "https://example.test/rss",
        }

        self.assertEqual(
            service.event_fingerprint(api_event),
            service.event_fingerprint(rss_event),
        )

    def test_real_shaped_api_and_rss_warning_share_fingerprint(self) -> None:
        api_event = {
            "source": "api",
            "official_id": "W-C0034-001-22",
            "category": "typhoon",
            "title": "海上陸上颱風警報",
            "description": "中度颱風巴威（第 22 報）。臺北市、高雄市請注意。",
            "published_at": "2026-07-12T05:30:00+08:00",
            "areas": ["臺北市", "高雄市"],
            "bulletin_no": "第 22 報",
            "link": "https://opendata.cwa.gov.tw/warning/22",
        }
        rss_event = {
            "source": "rss",
            "official_id": "rss-typhoon-22",
            "category": "typhoon",
            "description": "中度颱風巴威(第22報)，台北市、高雄市請注意！",
            "published_at": "2026-07-11T21:30:00Z",
            "areas": ["高雄市", "台北市"],
            "bulletin_no": "22",
            "link": "https://www.cwa.gov.tw/V8/C/P/Typhoon/TY_WARN.html",
        }

        for wrapped_title in (
            "07/12 05:30 發布海上陸上颱風警報",
            "07/12 05:30:00 發佈：海上陸上颱風警報",
        ):
            with self.subTest(wrapped_title=wrapped_title):
                self.assertEqual(
                    service.event_fingerprint(api_event),
                    service.event_fingerprint({**rss_event, "title": wrapped_title}),
                )

    def test_fingerprint_distinguishes_bulletin_time_and_body_changes(self) -> None:
        base = {
            "category": "typhoon",
            "title": "海上陸上颱風警報",
            "description": "中度颱風巴威。臺北市、高雄市請注意。",
            "published_at": "2026-07-12T05:30:00+08:00",
            "areas": ["臺北市", "高雄市"],
            "bulletin_no": "22",
        }
        variants = (
            {**base, "bulletin_no": "23"},
            {**base, "published_at": "2026-07-12T05:30:01+08:00"},
            {
                **base,
                "description": "中度颱風巴威。臺北市、高雄市請注意強風。",
            },
        )
        base_fingerprint = service.event_fingerprint(base)

        for variant in variants:
            with self.subTest(variant=variant):
                self.assertNotEqual(
                    base_fingerprint,
                    service.event_fingerprint(variant),
                )

    def test_scoped_official_id_ignores_copy_edits_but_not_versions(self) -> None:
        event = {
            "source": "api",
            "category": "typhoon",
            "official_id_kind": "api",
            "official_id": "annual-cyclone-03",
            "title": "海上颱風警報",
            "bulletin_no": "第 3 報",
            "published_at": "2026-07-12T08:30:00+08:00",
            "description": "最早收到的完整正文。",
        }
        same = {**event, "description": "後來收到的同報次摘要。"}
        keys = service.event_identity_keys(event)
        self.assertEqual(keys[0], service.event_identity_keys(same)[0])
        self.assertEqual(keys[-1], service.event_fingerprint(event))
        for variant in (
            {**same, "source": "rss", "official_id_kind": "rss_guid"},
            {**same, "bulletin_no": "4"},
            {**same, "published_at": "2026-07-12T08:30:01+08:00"},
            {**same, "is_cancellation": True},
            {**same, "msg_type": "update"},
        ):
            with self.subTest(variant=variant):
                self.assertFalse(
                    set(keys[:-1]) & set(service.event_identity_keys(variant)[:-1])
                )
        update = {**event, "msg_type": "update"}
        self.assertEqual(
            service.event_fingerprint(event), service.event_fingerprint(update)
        )
        self.assertFalse(set(keys[:-1]) & set(service.event_identity_keys(update)[:-1]))

    def test_cold_warning_content_key_tracks_rendered_content(self) -> None:
        event = {
            "source": "api",
            "dataset_id": "W-C0033-004",
            "category": "cold",
            "title": "低溫特報",
            "description": "26日、27日寒流影響，中部以北天氣非常寒冷。",
            "areas": ["臺中市", "彰化縣"],
            "published_at": "2026-12-26T04:34:38+08:00",
            "official_id": "cold-1",
            "official_id_kind": "api",
        }
        later = {
            **event,
            "published_at": "2026-12-26T06:53:36+08:00",
            "official_id": "cold-2",
            "msg_type": "update",
            "areas": ["彰化縣", "臺中市"],
        }
        key = service.cold_warning_content_key(event)
        self.assertTrue(key)
        self.assertEqual(service.cold_warning_content_key(later), key)
        for change in (
            {"description": "26日、27日寒流影響，東部天氣非常寒冷。"},
            {"bulletin_no": "2"},
            {"is_cancellation": True},
        ):
            with self.subTest(change=change):
                self.assertNotEqual(
                    service.cold_warning_content_key({**later, **change}), key
                )
        for change in (
            {"areas": ["彰化縣"]},
            {"display_areas": ["臺中市山區", "彰化縣"]},
        ):
            with self.subTest(unchanged_render=change):
                self.assertEqual(
                    service.cold_warning_content_key({**later, **change}), key
                )
        self.assertEqual(service.cold_warning_content_key({**event, "source": "rss"}), "")
        self.assertEqual(
            service.cold_warning_content_key({**event, "dataset_id": "W-C0033-002"}), ""
        )

    def test_generic_page_and_same_county_never_identify_unrelated_events(self) -> None:
        event = {
            "source": "api",
            "category": "thunderstorm",
            "official_id_kind": "cap",
            "official_id": "cwa-cap-envelope-123",
            "title": "大雷雨即時訊息",
            "published_at": "2026-07-12T08:30:00+08:00",
            "areas": ["新北市"],
            "description": "請小心。",
            "display_areas": ["新北市烏來區"],
        }
        other_area = {**event, "display_areas": ["新北市坪林區"]}
        self.assertEqual(
            service.event_fingerprint(event), service.event_fingerprint(other_area)
        )
        self.assertFalse(
            set(service.event_identity_keys(event)[:-1])
            & set(service.event_identity_keys(other_area)[:-1])
        )
        page = {
            **event,
            "source": "rss",
            "official_id_kind": "url",
            "official_id": "https://www.cwa.gov.tw/V8/C/P/Warning/",
        }
        self.assertFalse(
            set(service.event_identity_keys(page)[:-1])
            & set(
                service.event_identity_keys({**page, "description": "不同報文。"})[:-1]
            )
        )

    def test_issued_time_and_structured_reports_disambiguate_same_source_ids(
        self,
    ) -> None:
        for category, field, report, next_report in (
            ("tsunami", "tsunami_report", "11500802", "11500803"),
            ("significant_earthquake", "earthquake_report", "115081", "115082"),
            ("local_earthquake", "earthquake_report", "115000", "115001"),
        ):
            event = {
                "category": category,
                "source": "api",
                "official_id": "provider-id",
                "issue_at": "2026-07-12T08:30:00+08:00",
                "description": "完整正文。",
                field: report,
            }
            keys = set(service.event_identity_keys(event)[:-1])
            for variant in (
                {**event, field: ""},
                {**event, field: next_report},
                {**event, "issue_at": "2026-07-12T08:30:01+08:00"},
            ):
                with self.subTest(category=category, variant=variant):
                    self.assertTrue(
                        keys.isdisjoint(service.event_identity_keys(variant)[:-1])
                    )

    def test_unnumbered_quakes_with_different_origins_are_not_merged(self) -> None:
        event = {
            "category": "local_earthquake",
            "source": "api",
            "official_id": "115000",
            "earthquake_report": "115000",
            "issue_at": "2026-07-12T08:30:00+08:00",
            "origin_at": "2026-07-12T08:28:31+08:00",
            "location": "花蓮縣近海",
        }
        keys = set(service.event_identity_keys(event)[:-1])
        self.assertEqual(len(keys), 1)
        for variant in (
            {**event, "origin_at": "2026-07-12T08:28:32+08:00"},
            {**event, "location": "臺東縣近海"},
        ):
            self.assertTrue(keys.isdisjoint(service.event_identity_keys(variant)[:-1]))

    def test_exact_official_report_keys_bridge_api_and_rss_summaries(self) -> None:
        for category, field, number, next_number in (
            ("tsunami", "tsunami_report", "11500802", "11500803"),
            ("significant_earthquake", "earthquake_report", "81", "82"),
        ):
            with self.subTest(category=category):
                api = {
                    "category": category,
                    "source": "api",
                    field: number,
                    "issue_at": "2026-07-12T08:30:00+08:00",
                    "description": "完整正文。",
                }
                rss = {
                    **api,
                    "source": "rss",
                    "issue_at": "2026-07-12T00:30:00Z",
                    "description": "不同的短摘要。",
                }
                self.assertEqual(
                    service.event_identity_keys(api)[0],
                    service.event_identity_keys(rss)[0],
                )
                self.assertNotEqual(
                    service.event_identity_keys(api)[0],
                    service.event_identity_keys({**rss, field: next_number})[0],
                )
                self.assertNotEqual(
                    service.event_identity_keys(api)[0],
                    service.event_identity_keys({**rss, "is_cancellation": True})[0],
                )

    def test_api_earthquake_report_with_matching_roc_year_shares_annual_number(
        self,
    ) -> None:
        api = {
            "category": "significant_earthquake",
            "source": "api",
            "earthquake_report": "115081",
            "issue_at": "2026-07-12T08:30:00+08:00",
            "description": "完整正文。",
        }
        rss = {
            **api,
            "source": "rss",
            "earthquake_report": "081",
            "description": "短摘要。",
        }
        self.assertEqual(
            service.event_identity_keys(api)[0], service.event_identity_keys(rss)[0]
        )
        for invalid in ("114081", "115000", "000"):
            with self.subTest(invalid=invalid):
                no_report_key = service.event_identity_keys(
                    {**api, "earthquake_report": invalid}
                )
                self.assertEqual(len(no_report_key), 2)
                self.assertNotEqual(
                    no_report_key[0], service.event_identity_keys(rss)[0]
                )

    def test_national_alert_ignores_city_but_local_alert_uses_intersection(
        self,
    ) -> None:
        self.assertTrue(
            service.subscription_accepts_event(
                self.subscription,
                {"category": "typhoon", "areas": ["高雄市"]},
            )
        )
        self.assertFalse(
            service.subscription_accepts_event(
                self.subscription,
                {"category": "rain", "areas": ["高雄市、屏東縣"]},
            )
        )
        self.assertTrue(
            service.subscription_accepts_event(
                self.subscription,
                {"category": "rain", "areas": ["新北市及臺北市"]},
            )
        )

    def test_unknown_local_area_is_delivered_to_avoid_missing_warning(self) -> None:
        self.assertTrue(
            service.subscription_accepts_event(
                self.subscription,
                {"category": "fog", "areas": ["西半部地區"]},
            )
        )

    def test_unselected_category_and_disabled_rule_are_rejected(self) -> None:
        self.assertFalse(
            service.subscription_accepts_event(
                self.subscription, {"category": "heat", "areas": ["臺北市"]}
            )
        )
        disabled = dict(self.subscription, enabled=False)
        self.assertFalse(
            service.subscription_accepts_event(
                disabled, {"category": "typhoon", "areas": []}
            )
        )

    def test_alert_formatter_uses_traditional_chinese_and_cleans_query(self) -> None:
        text = service.format_alert_event(
            {
                "category": "typhoon",
                "title": "海上陸上颱風警報",
                "bulletin_no": "第 9 報",
                "published_at": "2026-07-12T00:30:00Z",
                "effective_at": "2026-07-12T00:30:00Z",
                "expires_at": "2026-07-12T04:30:00Z",
                "areas": ["臺北市", "新北市"],
                "description": "請嚴加戒備。",
                "link": "https://www.cwa.gov.tw/warning?id=secret#top",
            }
        )

        self.assertTrue(text.startswith("【中央氣象署｜海上陸上颱風警報】"))
        self.assertIn("2026/07/12 08:30", text)
        self.assertNotIn("影響區域：", text)
        self.assertIn("https://www.cwa.gov.tw/warning", text)
        self.assertEqual(text.splitlines()[-1], "https://www.cwa.gov.tw/warning")
        self.assertNotIn("官方連結：", text)
        self.assertNotIn("secret", text)
        self.assertNotIn("生效時間：", text)
        self.assertNotIn("到期時間：", text)
        self.assertNotIn("資料來源：", text)

    def test_weather_card_generates_valid_png_without_locale_fonts(self) -> None:
        import tempfile

        from PIL import Image

        forecast = ForecastFixture(
            city="臺北市",
            periods=[
                PeriodFixture(
                    "2026-12-21 06:00",
                    "2026-12-21 18:00",
                    "多雲",
                    20,
                    18,
                    24,
                    "舒適",
                )
            ],
            issued_at="2026-12-21T05:30:00+08:00",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "weather.png"
            service.save_weather_card([forecast], path)
            with Image.open(path) as image:
                self.assertEqual(image.format, "PNG")
                self.assertEqual(image.size[0], 1120)
                self.assertGreater(image.size[1], 146)

    def test_alert_formatter_omits_redundant_category_title(self) -> None:
        text = service.format_alert_event({"category": "typhoon", "title": "颱風"})

        self.assertEqual(text, "【中央氣象署｜颱風】")

    def test_cancellation_formatter_is_explicit(self) -> None:
        text = service.format_alert_event(
            {
                "category": "typhoon",
                "title": "解除颱風警報",
                "is_cancellation": True,
            }
        )
        self.assertEqual(text, "【中央氣象署｜解除颱風警報】")
        generated = service.format_alert_event(
            {"category": "tsunami", "title": "海嘯警報", "is_cancellation": True}
        )
        self.assertEqual(generated, "【中央氣象署｜海嘯警報（解除）】")

    def test_cancellation_keeps_verb_when_removing_matching_rss_time(self) -> None:
        alert = {
            "category": "typhoon",
            "title": "07/12 06:00 解除海上陸上颱風警報",
            "issue_at": "2026-07-12T06:00:00+08:00",
            "is_cancellation": True,
        }
        text = service.format_alert_event(alert)
        self.assertEqual(text.splitlines()[0], "【中央氣象署｜解除海上陸上颱風警報】")
        self.assertEqual(text.count("06:00"), 1)
        changed_issue = service.format_alert_event(
            {**alert, "issue_at": "2026-07-12T06:05:00+08:00"}
        )
        self.assertIn("07/12 06:00 解除海上陸上颱風警報", changed_issue)

    def test_short_warning_omits_scope_and_instruction_for_concise_output(
        self,
    ) -> None:
        text = service.format_alert_event(
            {
                "category": "thunderstorm",
                "title": "07/12 08:30 發布：大雷雨即時訊息",
                "issue_at": "2026-07-12T08:30:00+08:00",
                "expires_at": "2026-07-12T09:00:00+08:00",
                "areas": ["新北市"],
                "display_areas": ["新北市烏來區、坪林區"],
                "description": "對流發展旺盛。\n二、注意(警戒)事項\n黃色燈號：請小心強風。",
                "instruction": "請勿前往河邊。",
            }
        )
        self.assertTrue(text.startswith("【中央氣象署｜大雷雨即時訊息】"))
        self.assertIn("對流發展旺盛。", text)
        self.assertNotIn("新北市烏來區", text)
        self.assertNotIn("警示至：", text)
        self.assertNotIn("官方指引：", text)
        self.assertNotIn("請小心強風", text)
        self.assertNotIn("請勿前往河邊", text)

    def test_earthquake_origin_is_not_relabeled_as_issue_time(self) -> None:
        text = service.format_alert_event(
            {
                "category": "significant_earthquake",
                "title": "第081號顯著有感地震報告",
                "issue_at": "2026-07-12T08:30:00+08:00",
                "origin_at": "2026-07-12T08:29:00+08:00",
                "magnitude": "5.2",
                "location": "臺東縣近海",
                "depth_km": "12.6",
                "max_intensity": "5弱",
                "description": "發布後請留意餘震。",
            }
        )
        self.assertIn("發震時間：2026/07/12 08:29:00", text)
        self.assertIn("規模：5.2｜震央：臺東縣近海", text)
        self.assertIn("深度：12.6 公里｜最大震度：5弱", text)
        self.assertNotIn("發布時間：", text)

    def test_known_missing_issue_time_does_not_display_a_fallback_as_published(
        self,
    ) -> None:
        event = {
            "category": "rain",
            "title": "大雨特報",
            "published_at": "2026-07-12T08:30:00+08:00",
        }
        legacy = service.format_alert_event({**event, "issue_at": None})
        missing = service.format_alert_event({**event, "issue_at": ""})
        self.assertIn("發布時間：2026/07/12 08:30", legacy)
        self.assertNotIn("發布時間：", missing)

    def test_earthquake_adds_only_structured_details_missing_from_prose(self) -> None:
        event = {
            "category": "significant_earthquake",
            "title": "第081號顯著有感地震報告",
            "origin_at": "2026-07-12T08:29:57+08:00",
            "magnitude": "5.2",
            "location": "臺東縣近海",
            "depth_km": "12.6",
            "max_intensity": "5弱",
            "description": "地震規模為5.2，震央位於臺東縣近海。",
        }
        text = service.format_alert_event(event)
        self.assertIn("發震時間：2026/07/12 08:29:57", text)
        self.assertIn("深度：12.6 公里｜最大震度：5弱", text)
        self.assertNotIn("規模：", text)
        self.assertNotIn("震央：", text)
        different = service.format_alert_event({**event, "description": "規模5.21。"})
        self.assertIn("規模：5.2", different)

    def test_link_keeps_only_the_known_tsunami_archive_parameter(self) -> None:
        report = "https://scweb.cwa.gov.tw/zh-tw/tsunami/details"
        for link, expected in (
            (
                report + "?Authorization=secret&fileString=11500802&tracking=42#top",
                report + "?fileString=11500802",
            ),
            (report + "?fileString=private", report),
            (report + "?fileString=11500802&fileString=11500803", report),
            (
                "https://example.test/zh-tw/tsunami/details?fileString=11500802",
                "https://example.test/zh-tw/tsunami/details",
            ),
        ):
            with self.subTest(link=link):
                text = service.format_alert_event(
                    {"category": "tsunami", "title": "海嘯消息", "link": link}
                )
                self.assertTrue(text.startswith("【中央氣象署｜海嘯消息】"))
                self.assertEqual(text.splitlines()[-1], expected)

    def test_typhoon_bulletin_requires_active_sea_warning(self) -> None:
        self.assertTrue(
            service.should_download_typhoon_bulletin(
                {"category": "typhoon", "title": "海上陸上颱風警報"}
            )
        )
        self.assertFalse(
            service.should_download_typhoon_bulletin(
                {
                    "category": "typhoon",
                    "title": "解除海上颱風警報",
                    "is_cancellation": True,
                }
            )
        )
        self.assertFalse(
            service.should_download_typhoon_bulletin(
                {"category": "typhoon", "title": "颱風消息"}
            )
        )

    def test_event_freshness_handles_age_clock_skew_and_missing_time(self) -> None:
        now = datetime(2026, 7, 12, 8, 0, tzinfo=service.TAIPEI_TIMEZONE)
        self.assertTrue(
            service.event_is_recent(
                {"published_at": "2026-07-12T07:55:00+08:00"}, now=now
            )
        )
        self.assertTrue(
            service.event_is_recent(
                {"published_at": "2026-07-12T08:03:00+08:00"}, now=now
            )
        )
        self.assertFalse(
            service.event_is_recent(
                {"published_at": "2026-07-12T07:54:59+08:00"}, now=now
            )
        )
        self.assertFalse(service.event_is_recent({}, now=now))


class FormattingAndScheduleTests(unittest.TestCase):
    """Validate weather output, text splitting, and due-slot calculation."""

    def test_weather_formatter_accepts_dataclasses_and_limits_periods(self) -> None:
        periods = [
            PeriodFixture(
                f"2026-07-1{day}T08:00:00+08:00",
                f"2026-07-1{day}T20:00:00+08:00",
                "多雲短暫雨",
                40,
                26,
                31,
                "悶熱",
            )
            for day in (2, 3, 4, 5)
        ]
        forecast = ForecastFixture(
            city="台北市",
            periods=periods,
            issued_at="2026-07-12T07:00:00+08:00",
        )

        text = service.format_weather_forecast(forecast)

        self.assertIn("【臺北市 36 小時天氣預報】", text)
        self.assertIn("降雨 40%", text)
        self.assertIn("26～31 °C", text)
        self.assertIn("3. ", text)
        self.assertNotIn("4. ", text)
        self.assertNotIn("資料來源：", text)

    def test_weather_formatter_handles_rss_label_without_end_time(self) -> None:
        forecast = {
            "source": "rss",
            "city": "臺北市",
            "published_at": "2026-07-12T07:00:00+08:00",
            "periods": [
                {
                    "start_time": "今日白天",
                    "end_time": "",
                    "weather": "晴時多雲",
                    "rain_probability": "10",
                    "min_temperature": "28",
                    "max_temperature": "35",
                    "comfort": "",
                }
            ],
        }

        text = service.format_weather_forecast(forecast)

        self.assertIn("1. 今日白天", text)
        self.assertNotIn("今日白天－未提供", text)

    def test_weather_range_shows_the_day_only_when_it_changes(self) -> None:
        text = service.format_weather_forecast(
            {
                "city": "臺北市",
                "periods": [
                    {
                        "start": "2026-12-30T06:00:00+08:00",
                        "end": "2026-12-30T18:00:00+08:00",
                    },
                    {
                        "start": "2026-12-30T18:00:00+08:00",
                        "end": "2026-12-31T06:00:00+08:00",
                    },
                    {
                        "start": "2026-12-31T18:00:00+08:00",
                        "end": "2027-01-01T06:00:00+08:00",
                    },
                ],
            }
        )
        self.assertIn("12/30 06:00－18:00", text)
        self.assertIn("12/30 18:00－12/31 06:00", text)
        self.assertIn("2026/12/31 18:00－2027/01/01 06:00", text)

    def test_split_message_preserves_content_and_limit(self) -> None:
        text = "標題\n\n" + "甲" * 25 + "。" + "乙" * 25 + "\n\n結尾"
        chunks = service.split_message(text, limit=20)

        self.assertGreater(len(chunks), 2)
        self.assertTrue(all(0 < len(chunk) <= 20 for chunk in chunks))
        self.assertEqual("".join(chunks).replace("\n", ""), text.replace("\n", ""))

    def test_due_slot_is_inclusive_and_deduplicated(self) -> None:
        subscription = service.normalize_subscription(
            {
                "target_umo": "qq:group:123",
                "cities": ["臺北市"],
                "forecast_times": ["07:30", "18:30"],
            }
        )
        now = datetime(2026, 7, 12, 8, 0, tzinfo=service.TAIPEI_TIMEZONE)
        slots = service.due_forecast_slots(subscription, set(), now=now)

        self.assertEqual(
            [(slot.date, slot.time) for slot in slots],
            [("2026-07-12", "07:30")],
        )
        self.assertEqual(
            service.due_forecast_slots(subscription, {slots[0].key}, now=now), []
        )

    def test_due_slot_handles_cross_midnight_window(self) -> None:
        subscription = service.normalize_subscription(
            {
                "target_umo": "qq:group:123",
                "cities": ["臺北市"],
                "forecast_times": ["23:50"],
            }
        )
        now = datetime(2026, 7, 13, 0, 10, tzinfo=service.TAIPEI_TIMEZONE)

        slots = service.due_forecast_slots(subscription, {}, now=now)

        self.assertEqual(
            [(slot.date, slot.time) for slot in slots],
            [("2026-07-12", "23:50")],
        )

    def test_due_slot_rejects_old_or_disabled_schedule(self) -> None:
        subscription = service.normalize_subscription(
            {
                "target_umo": "qq:group:123",
                "cities": ["臺北市"],
                "forecast_times": ["07:30"],
            }
        )
        now = datetime(2026, 7, 12, 8, 1, tzinfo=service.TAIPEI_TIMEZONE)
        self.assertEqual(service.due_forecast_slots(subscription, {}, now=now), [])
        self.assertEqual(
            service.due_forecast_slots(dict(subscription, enabled=False), {}, now=now),
            [],
        )


class StateTests(unittest.TestCase):
    """Validate seen-event and per-target delivery state."""

    def setUp(self) -> None:
        """Create deterministic timestamps and a reusable event."""
        self.now = datetime(2026, 7, 12, 8, 0, tzinfo=service.TAIPEI_TIMEZONE)
        self.event = {
            "category": "rain",
            "title": "豪雨特報",
            "published_at": self.now.isoformat(),
            "areas": ["臺北市"],
        }

    def test_seen_event_round_trip(self) -> None:
        state = service.mark_event_seen({}, self.event, now=self.now)

        self.assertTrue(service.event_was_seen(state, self.event))
        record = next(iter(state.values()))
        self.assertEqual(record["category"], "rain")

    def test_seen_event_update_preserves_integration_metadata(self) -> None:
        fingerprint = service.event_fingerprint(self.event)
        state = {
            fingerprint: {
                "fingerprint": fingerprint,
                "category": "rain",
                "first_seen_at": self.now.isoformat(),
                "last_seen_at": self.now.isoformat(),
                "dispatchable": True,
            }
        }

        updated = service.mark_event_seen(
            state,
            self.event,
            now=self.now + timedelta(minutes=1),
        )

        self.assertTrue(updated[fingerprint]["dispatchable"])
        self.assertEqual(
            updated[fingerprint]["first_seen_at"],
            self.now.isoformat(),
        )

    def test_seen_event_resolved_identity_preserves_existing_record(self) -> None:
        name = service.event_identity_keys(self.event)[0]
        state = service.mark_event_seen({}, self.event, fingerprint=name, now=self.now)
        state[name]["dispatchable"] = True

        updated = service.mark_event_seen(
            state,
            self.event,
            fingerprint=name,
            now=self.now + timedelta(minutes=1),
        )

        self.assertEqual(list(updated), [name])
        self.assertTrue(updated[name]["dispatchable"])
        self.assertEqual(updated[name]["first_seen_at"], self.now.isoformat())

    def test_seen_pruning_applies_age_and_count(self) -> None:
        records = {
            "old": {
                "last_seen_at": (self.now - timedelta(days=31)).isoformat(),
            },
            "newer": {"last_seen_at": self.now.isoformat()},
            "newest": {"last_seen_at": (self.now + timedelta(seconds=1)).isoformat()},
            "malformed": {"last_seen_at": "not-a-date"},
        }

        result = service.prune_seen_events(records, now=self.now, max_entries=1)

        self.assertEqual(list(result), ["newest"])

    def test_delivery_tracks_text_and_image_independently(self) -> None:
        fingerprint = service.event_fingerprint(self.event)
        state = service.mark_delivery_status(
            {},
            event_fingerprint_value=fingerprint,
            target_umo="qq:group:123",
            part="text",
            succeeded=True,
            source="rss",
            now=self.now,
        )
        state = service.mark_delivery_status(
            state,
            event_fingerprint_value=fingerprint,
            target_umo="qq:group:123",
            part="image",
            succeeded=False,
            error="圖片尚未更新",
            now=self.now,
        )

        self.assertTrue(
            service.delivery_succeeded(state, fingerprint, "qq:group:123", "text")
        )
        text_key = service.delivery_key(fingerprint, "qq:group:123", "text")
        self.assertEqual(state[text_key]["source"], "rss")
        self.assertNotIn("dataset_id", state[text_key])
        self.assertFalse(
            service.delivery_succeeded(state, fingerprint, "qq:group:123", "image")
        )
        image_key = service.delivery_key(fingerprint, "qq:group:123", "image")
        self.assertEqual(state[image_key]["attempts"], 1)
        self.assertEqual(state[image_key]["error"], "圖片尚未更新")

    def test_failed_delivery_attempts_increment_and_success_clears_error(self) -> None:
        fingerprint = service.event_fingerprint(self.event)
        state: dict[str, object] = {}
        for succeeded in (False, False, True):
            state = service.mark_delivery_status(
                state,
                event_fingerprint_value=fingerprint,
                target_umo="qq:group:123",
                part="image",
                succeeded=succeeded,
                error="失敗",
                now=self.now,
            )
        key = service.delivery_key(fingerprint, "qq:group:123", "image")

        self.assertEqual(state[key]["attempts"], 3)
        self.assertEqual(state[key]["status"], "success")
        self.assertIsNone(state[key]["error"])
        self.assertIsNotNone(state[key]["delivered_at"])

    def test_unconfirmed_delivery_is_not_reported_as_success(self) -> None:
        fp = service.event_fingerprint(self.event)
        umo = "qq:group:123"
        state = service.mark_delivery_status(
            {},
            event_fingerprint_value=fp,
            target_umo=umo,
            part="text",
            succeeded=False,
            unconfirmed=True,
            now=self.now,
        )

        record = state[service.delivery_key(fp, umo, "text")]
        self.assertEqual(record["status"], "unconfirmed")
        self.assertEqual(record["error"], "平台未確認是否送達。")
        self.assertIsNone(record["delivered_at"])
        self.assertFalse(service.delivery_succeeded(state, fp, umo, "text"))

    def test_prune_delivery_rejects_invalid_limits(self) -> None:
        with self.assertRaises(ValueError):
            service.prune_delivery_status({}, retention_days=-1)
        with self.assertRaises(ValueError):
            service.prune_delivery_status({}, max_entries=-1)


if __name__ == "__main__":
    unittest.main()
