"""Offline tests for the CWA transport and normalization layer."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import ssl
import sys
import tempfile
import unittest
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from PIL import Image

MODULE_PATH = Path(__file__).parents[1] / "cwa_client.py"
SPEC = importlib.util.spec_from_file_location("cwa_client_under_test", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
cwa = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = cwa
SPEC.loader.exec_module(cwa)


WARNING_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>中央氣象署警報、特報</title>
    <item>
      <pubDate>Sat, 11 Jul 2026 21:30:00 GMT</pubDate>
      <title><![CDATA[07/12 05:30 發布海上颱風警報]]></title>
      <link>https://www.cwa.gov.tw/V8/C/P/Typhoon/TY_WARN.html?T=1</link>
      <guid>typhoon-22</guid>
      <description><![CDATA[中度颱風巴威(第22報)。臺北市、高雄市請注意。<br>請留意最新消息。]]></description>
    </item>
    <item>
      <pubDate>Sat, 11 Jul 2026 22:00:00 GMT</pubDate>
      <title>07/12 06:00 解除颱風警報</title>
      <link>https://www.cwa.gov.tw/V8/C/P/Typhoon/TY_WARN.html?T=2</link>
      <description><![CDATA[颱風警報解除。]]></description>
    </item>
  </channel>
</rss>
""".encode()


FORECAST_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <item>
      <pubDate>Sat, 11 Jul 2026 22:17:42 GMT</pubDate>
      <title><![CDATA[臺北市07/12 今日白天 陰短暫陣雨 溫度: 27 ~ 35 降雨機率: 30% (07/12 05:00發布)]]></title>
      <link>https://www.cwa.gov.tw/V8/C/W/County/County.html?CID=63</link>
      <guid>weather-taipei-20260712</guid>
      <description><![CDATA[
        今晚明晨 多雲時陰短暫陣雨 溫度: 28 ~ 32 降雨機率: 30% <br>
        明日白天 多雲午後短暫雷陣雨 溫度: 28 ~ 34 降雨機率: 80%
      ]]></description>
    </item>
    <item>
      <title>臺北市 一週天氣預報</title>
      <description>不應選取此項目</description>
    </item>
  </channel>
</rss>
""".encode()


API_WEATHER = {
    "success": "true",
    "records": {
        "publishTime": "2026-07-12T05:00:00+08:00",
        "location": [
            {
                "locationName": "臺北市",
                "weatherElement": [
                    {
                        "elementName": "Wx",
                        "time": [
                            {
                                "startTime": "2026-07-12 06:00:00",
                                "endTime": "2026-07-12 18:00:00",
                                "parameter": {"parameterName": "多雲"},
                            }
                        ],
                    },
                    {
                        "elementName": "PoP",
                        "time": [
                            {
                                "startTime": "2026-07-12 06:00:00",
                                "endTime": "2026-07-12 18:00:00",
                                "parameter": {"parameterName": "40"},
                            }
                        ],
                    },
                    {
                        "elementName": "MinT",
                        "time": [
                            {
                                "startTime": "2026-07-12 06:00:00",
                                "endTime": "2026-07-12 18:00:00",
                                "parameter": {"parameterName": "27"},
                            }
                        ],
                    },
                    {
                        "elementName": "MaxT",
                        "time": [
                            {
                                "startTime": "2026-07-12 06:00:00",
                                "endTime": "2026-07-12 18:00:00",
                                "parameter": {"parameterName": "35"},
                            }
                        ],
                    },
                    {
                        "elementName": "CI",
                        "time": [
                            {
                                "startTime": "2026-07-12 06:00:00",
                                "endTime": "2026-07-12 18:00:00",
                                "parameter": {"parameterName": "悶熱"},
                            }
                        ],
                    },
                ],
            },
            {"locationName": "不存在市", "weatherElement": []},
        ],
    },
}


API_ALERT_CASES = {
    "significant_earthquake": (
        "significant_earthquake",
        {
            "records": {
                "Earthquake": [
                    {
                        "ReportType": "顯著有感地震報告",
                        "ReportContent": "臺東縣發生有感地震。",
                        "ReportTime": "2026-07-12 08:00:00",
                    }
                ]
            }
        },
    ),
    "local_earthquake": (
        "local_earthquake",
        {
            "records": {
                "Earthquake": [
                    {
                        "ReportType": "小區域有感地震報告",
                        "ReportContent": "花蓮縣發生小區域有感地震。",
                        "ReportTime": "2026-07-12 08:01:00",
                    }
                ]
            }
        },
    ),
    "tsunami": (
        "tsunami",
        {
            "records": {
                "Tsunami": [
                    {
                        "headline": "海嘯警報",
                        "description": "臺東縣沿海請注意海嘯。",
                        "sent": "2026-07-12T08:02:00+08:00",
                    }
                ]
            }
        },
    ),
    "weather_warning": (
        "rain",
        {
            "records": {
                "record": [
                    {
                        "headline": "豪雨特報",
                        "description": "高雄市有局部豪雨。",
                        "sent": "2026-07-12T08:03:00+08:00",
                    }
                ]
            }
        },
    ),
    "cold": (
        "cold",
        {
            "records": {
                "record": [
                    {
                        "headline": "低溫特報",
                        "description": "新北市有持續低溫。",
                        "sent": "2026-07-12T08:04:00+08:00",
                    }
                ]
            }
        },
    ),
    "heat": (
        "heat",
        {
            "records": {
                "record": [
                    {
                        "headline": "高溫資訊",
                        "description": "臺北市有連續高溫。",
                        "sent": "2026-07-12T08:05:00+08:00",
                    }
                ]
            }
        },
    ),
    "typhoon": (
        "typhoon",
        {
            "records": {
                "tropicalCyclone": [
                    {
                        "headline": "海上颱風警報",
                        "description": "第 3 報，請注意最新颱風動態。",
                        "sent": "2026-07-12T08:06:00+08:00",
                    }
                ]
            }
        },
    ),
}


class FakeContent:
    """Minimal aiohttp stream double."""

    def __init__(self, data: bytes, *, chunk_size: int | None = None) -> None:
        self.data = data
        self.chunk_size = chunk_size or max(1, len(data))

    async def iter_chunked(self, requested_size: int):
        del requested_size
        for index in range(0, len(self.data), self.chunk_size):
            yield self.data[index : index + self.chunk_size]


class FakeResponse:
    """Minimal async context manager matching aiohttp.ClientResponse."""

    def __init__(
        self,
        data: bytes = b"",
        *,
        status: int = 200,
        content_type: str = "application/json",
        url: str = cwa.TYPHOON_BULLETIN_URL,
        headers: dict[str, str] | None = None,
        content_length: int | None = None,
        chunk_size: int | None = None,
    ) -> None:
        self.status = status
        self.url = url
        self.headers = {"Content-Type": content_type, **(headers or {})}
        self.content_length = len(data) if content_length is None else content_length
        self.content = FakeContent(data, chunk_size=chunk_size)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        del exc_type, exc, traceback


class FakeSession:
    """Queue-backed session double used to verify requests and redirects."""

    def __init__(self, responses: list[FakeResponse | BaseException]) -> None:
        self.responses = responses
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.requests.append((url, kwargs))
        if not self.responses:
            raise AssertionError("測試回應佇列已用完")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    async def close(self) -> None:
        self.closed = True


class CityAndClassificationTests(unittest.TestCase):
    def test_rss_titles_distinguish_the_three_new_local_alerts(self) -> None:
        for title, category in (
            ("發布大雷雨即時訊息", "thunderstorm"),
            ("發布颱風強風告警訊息", "typhoon_wind"),
            ("發布山區暴雨警示訊息", "mountain_rain"),
        ):
            with self.subTest(title=title):
                self.assertEqual(cwa.classify_alert(f"12/02 15:15 {title}"), category)

    def test_city_map_contains_exactly_22_unique_codes(self) -> None:
        self.assertEqual(len(cwa.CITY_RSS_CODES), 22)
        self.assertEqual(len(set(cwa.CITY_RSS_CODES.values())), 22)
        self.assertEqual(cwa.normalize_city("台北市"), "臺北市")
        self.assertEqual(cwa.normalize_city(" 台中市 "), "臺中市")

    def test_invalid_city_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "不支援的縣市"):
            cwa.normalize_city("上海市")

    def test_category_order_and_unknown_fallback(self) -> None:
        self.assertEqual(cwa.classify_alert("小區域有感地震報告"), "local_earthquake")
        self.assertEqual(cwa.classify_alert("海嘯警報", "由地震造成"), "tsunami")
        self.assertEqual(cwa.classify_alert("大雨特報"), "rain")
        self.assertEqual(cwa.classify_alert("未分類測試"), "other")

    def test_explicit_headlines_override_incidental_hazards_in_body(self) -> None:
        for headline, description, expected in (
            ("豪雨特報", "受颱風外圍環流影響，臺東縣有局部豪雨。", "rain"),
            ("海嘯消息", "以下為地震資訊。", "tsunami"),
            ("低溫特報", "低溫期間部分地區將有濃霧。", "cold"),
            ("海上颱風警報", "另發布豪雨特報。", "typhoon"),
            ("陸上強風特報", "受颱風影響。", "wind"),
            ("霜害預警", "低溫特報另行發布。", "other"),
            ("12/02 12:34 發布天氣警特報", "發布大雷雨即時訊息。", "thunderstorm"),
            ("綜合警特報", "高溫特報", "heat"),
            ("中央氣象署發布綜合天氣警特報", "豪雨特報", "rain"),
            ("警報/特報", "發布大雷雨即時訊息。", "thunderstorm"),
        ):
            with self.subTest(headline=headline):
                self.assertEqual(cwa.classify_alert(headline, description), expected)


class RSSTests(unittest.TestCase):
    def test_cancelled_only_for_explicit_release_headlines(self) -> None:
        for title, expected in (
            ("海上颱風警報", False),
            ("颱風警報解除前應注意事項", False),
            ("海上颱風警報尚未解除", False),
            ("颱風警報預計解除", False),
            ("預計解除颱風警報", False),
            ("07/12 06:00 解除海上陸上颱風警報", True),
            ("解除大雨特報", True),
            ("海嘯警報解除", True),
            ("濃霧特報（解除）", True),
            ("取消高溫資訊", True),
        ):
            with self.subTest(title=title):
                item = cwa.RSSItem(title, "警報解除前請持續留意。", "", "", "")
                (event,) = cwa.normalize_rss_alerts([item])
                self.assertEqual(event.is_cancellation, expected)

    def test_report_identity_only_uses_explicit_numbers_or_trusted_paths(self) -> None:
        base = "https://scweb.cwa.gov.tw/zh-tw/earthquake/details/"
        for title, link, expected in (
            ("第 082 號有感地震報告", "", "082"),
            ("顯著有感地震報告", base + "2026082", "082"),
            ("顯著有感地震報告", base + "2026120212321945082", "082"),
            ("顯著有感地震報告", base + "202612021232194508", ""),
            ("顯著有感地震報告", base + "2026120212321945000", ""),
            ("第 000 號有感地震報告", "", ""),
            ("小區域有感地震報告", base + "2026082", ""),
            (
                "顯著有感地震報告",
                base.replace("scweb.cwa.gov.tw", "example.com") + "2026082",
                "",
            ),
        ):
            with self.subTest(title=title, link=link):
                item = cwa.RSSItem(title, "", link, "", "2026-12-02T08:00:00+08:00")
                (event,) = cwa.normalize_rss_alerts([item])
                self.assertEqual(event.earthquake_report, expected)
                self.assertEqual(event.official_id_kind, "url" if link else "")
                self.assertEqual(event.issue_at, item.published_at)

    def test_warning_rss_normalizes_html_dates_areas_and_bulletin(self) -> None:
        items = cwa.parse_rss_items(WARNING_RSS)
        self.assertEqual(len(items), 2)
        self.assertIn("\n", items[0].description)
        self.assertEqual(items[0].published_at, "2026-07-11T21:30:00+00:00")

        events = cwa.normalize_rss_alerts(items)
        self.assertEqual(events[0].category, "typhoon")
        self.assertEqual(events[0].areas, ("臺北市", "高雄市"))
        self.assertEqual(events[0].bulletin_no, "22")
        self.assertFalse(events[0].is_cancellation)
        self.assertTrue(events[1].is_cancellation)

    def test_forecast_rss_returns_three_periods(self) -> None:
        forecast = cwa.normalize_rss_weather(
            "台北市",
            cwa.parse_rss_items(FORECAST_RSS),
        )
        self.assertEqual(forecast.city, "臺北市")
        self.assertEqual(len(forecast.periods), 3)
        self.assertEqual(forecast.periods[0].rain_probability, "30")
        self.assertEqual(forecast.periods[2].weather, "多雲午後短暫雷陣雨")

    def test_dtd_and_entity_declarations_are_rejected(self) -> None:
        samples = (
            b'<?xml version="1.0"?><!DOCTYPE rss><rss/>',
            b'<?xml version="1.0"?><!ENTITY x "y"><rss/>',
        )
        for sample in samples:
            with self.subTest(sample=sample):
                with self.assertRaises(cwa.CWASecurityError):
                    cwa.parse_rss_items(sample)

    def test_xml_size_and_malformed_xml_are_rejected(self) -> None:
        with self.assertRaises(cwa.CWAResponseTooLargeError):
            cwa.parse_rss_items(b"<rss></rss>", max_bytes=5)
        with self.assertRaises(cwa.CWAParseError):
            cwa.parse_rss_items(b"<rss>")

    def test_default_namespace_elements_are_parsed_by_local_name(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss xmlns="https://example.test/rss" version="2.0">
          <channel>
            <item>
              <title>濃霧特報</title>
              <description>金門縣能見度偏低。</description>
              <link>https://www.cwa.gov.tw/warning/fog</link>
              <guid>fog-1</guid>
              <pubDate>Sat, 11 Jul 2026 23:00:00 GMT</pubDate>
            </item>
          </channel>
        </rss>
        """.encode()

        items = cwa.parse_rss_items(xml)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "濃霧特報")
        self.assertEqual(items[0].guid, "fog-1")
        self.assertEqual(items[0].published_at, "2026-07-11T23:00:00+00:00")

    def test_missing_guid_and_pub_date_use_documented_fallbacks(self) -> None:
        xml = """<rss version="2.0"><channel><item>
          <title>大雨特報</title>
          <link>https://www.cwa.gov.tw/warning/rain</link>
          <description>宜蘭縣請注意大雨。</description>
        </item></channel></rss>""".encode()

        items = cwa.parse_rss_items(xml)
        events = cwa.normalize_rss_alerts(items)

        self.assertEqual(items[0].guid, "")
        self.assertEqual(items[0].published_at, "")
        self.assertEqual(events[0].official_id, items[0].link)
        self.assertEqual(events[0].published_at, "")

    def test_empty_channel_returns_no_items_or_alerts(self) -> None:
        items = cwa.parse_rss_items(b'<rss version="2.0"><channel /></rss>')

        self.assertEqual(items, ())
        self.assertEqual(cwa.normalize_rss_alerts(items), ())


class APINormalizationTests(unittest.TestCase):
    def test_fixed_dataset_ids_are_locked(self) -> None:
        self.assertEqual(
            cwa.API_DATASETS,
            {
                "weather": "F-C0032-001",
                "significant_earthquake": "E-A0015-001",
                "local_earthquake": "E-A0016-001",
                "tsunami": "E-A0014-001",
                "weather_warning": "W-C0033-002",
                "cold": "W-C0033-004",
                "heat": "W-C0033-005",
                "typhoon": "W-C0034-001",
                "wind": "W-C0033-006",
                "thunderstorm": "W-C0033-007",
                "typhoon_wind": "W-C0033-008",
                "mountain_rain": "W-C0033-009",
                "fog": "W-C0033-010",
            },
        )
        self.assertEqual(
            set(cwa.ALERT_DATASET_IDS),
            set(cwa.API_DATASETS.values()) - {cwa.API_DATASETS["weather"]},
        )

    def test_weather_elements_are_joined_by_time(self) -> None:
        forecasts = cwa.normalize_api_weather(API_WEATHER)
        self.assertEqual(len(forecasts), 1)
        forecast = forecasts[0]
        self.assertEqual(forecast.city, "臺北市")
        self.assertEqual(forecast.periods[0].weather, "多雲")
        self.assertEqual(forecast.periods[0].rain_probability, "40")
        self.assertEqual(forecast.periods[0].comfort, "悶熱")

    def test_earthquake_event_uses_documented_fields(self) -> None:
        payload = {
            "success": True,
            "records": {
                "Earthquake": [
                    {
                        "EarthquakeNo": 123,
                        "ReportType": "顯著有感地震報告",
                        "ReportContent": "07月12日臺東縣發生規模5.1地震。",
                        "ReportTime": "2026-07-12 08:00:00",
                        "Web": "https://www.cwa.gov.tw/V8/C/E/EQ/EQ.html",
                        "ReportImageURI": "https://scweb.cwa.gov.tw/webdata/OLDEQ/202611/EE2026112516471755081_H.png",
                        "Intensity": {
                            "ShakemapImageURI": "https://scweb.cwa.gov.tw/webdata/drawTrace/plotContour/2026/2026081i.png",
                        },
                        "EarthquakeInfo": {"OriginTime": "2026-07-12 07:58:00"},
                    }
                ]
            },
        }
        events = cwa.normalize_api_alerts(
            cwa.API_DATASETS["significant_earthquake"], payload
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].official_id, "123")
        self.assertEqual(events[0].category, "significant_earthquake")
        self.assertEqual(events[0].areas, ("臺東縣",))
        self.assertEqual(events[0].effective_at, "2026-07-12 07:58:00")
        self.assertTrue(events[0].report_image.endswith("EE2026112516471755081_H.png"))
        self.assertTrue(events[0].shakemap_image.endswith("2026081i.png"))

    def test_quake_structured_fields_do_not_invent_an_issue_time(self) -> None:
        quake = {
            "EarthquakeNo": 115082,
            "ReportType": "顯著有感地震報告",
            "EarthquakeInfo": {
                "OriginTime": "2026-12-02 08:00:01",
                "FocalDepth": 12.6,
                "Epicenter": {"Location": "臺東縣近海"},
                "EarthquakeMagnitude": {"MagnitudeValue": 5.2},
            },
            "Intensity": {
                "ShakingArea": [
                    {"AreaIntensity": "5弱"},
                    {"AreaIntensity": "5強"},
                    {"AreaIntensity": "4級"},
                ]
            },
        }
        for category in ("significant_earthquake", "local_earthquake"):
            with self.subTest(category=category):
                (event,) = cwa.normalize_api_alerts(
                    cwa.API_DATASETS[category], {"records": {"Earthquake": [quake]}}
                )
                self.assertEqual(event.origin_at, "2026-12-02 08:00:01")
                self.assertEqual(event.issue_at, "")
                self.assertEqual(event.magnitude, "5.2")
                self.assertEqual(event.location, "臺東縣近海")
                self.assertEqual(event.depth_km, "12.6")
                self.assertEqual(event.max_intensity, "5強")
                self.assertEqual(event.earthquake_report, "115082")
                self.assertEqual(event.official_id_kind, "earthquake")

    def test_quake_issue_time_is_independent_of_origin_and_legacy_default(self) -> None:
        quake = {
            "ReportType": "顯著有感地震報告",
            "IssueTime": "2026-12-02 12:36:01",
            "EarthquakeInfo": {"OriginTime": "2026-12-02 12:32:19"},
        }
        (event,) = cwa.normalize_api_alerts(
            "E-A0015-001", {"records": {"Earthquake": [quake]}}
        )
        self.assertEqual(event.issue_at, quake["IssueTime"])
        self.assertEqual(event.origin_at, quake["EarthquakeInfo"]["OriginTime"])
        self.assertIsNone(cwa.AlertEvent.__dataclass_fields__["issue_at"].default)

    def test_cap_instructions_areas_and_reference_ids_survive_parsing(self) -> None:
        source = """<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2">
          <identifier>event-b</identifier><sender>unit</sender>
          <sent>2026-12-02T09:00:00+08:00</sent>
          <msgType>Update</msgType><status>Actual</status><scope>Public</scope>
          <references>unit,event-a,2026-12-02T08:16:00+08:00 invalid
            other,event-a,2026-12-02T08:16:00+08:00
            unit,event-a,2026-12-02T07:16:00+08:00
            unit,invalid,not-a-date unit,event-a,2026-12-02T08:16:00+08:00
            unit,invalid,2026-12-02T08:16:00</references>
          <info><headline>大雷雨即時訊息</headline>
          <description>對流雲系發展旺盛。警報解除前請持續留意。</description>
          <instruction>請勿前往河邊。</instruction>
          <area><areaDesc>新北市烏來區、坪林區</areaDesc></area>
          <area><areaDesc>宜蘭縣大同鄉</areaDesc></area></info></alert>"""
        (event,) = cwa._parse_cap_file(source.encode(), "W-C0033-007")
        self.assertEqual(event.official_id_kind, "cap")
        self.assertEqual(
            event.references,
            (
                ("unit", "event-a", "2026-12-02T08:16:00+08:00"),
                ("other", "event-a", "2026-12-02T08:16:00+08:00"),
                ("unit", "event-a", "2026-12-02T07:16:00+08:00"),
            ),
        )
        self.assertEqual(event.cap_sender, "unit")
        self.assertFalse(event.reference_only)
        self.assertFalse(event.is_cancellation)
        self.assertEqual(event.msg_type, "update")
        self.assertEqual(event.display_areas, ("新北市烏來區、坪林區", "宜蘭縣大同鄉"))
        self.assertEqual(event.areas, ("新北市", "宜蘭縣"))
        self.assertEqual(event.instruction, "請勿前往河邊。")
        self.assertNotIn("請勿前往河邊", event.description)

    def test_public_cap_cancel_without_info_keeps_only_the_reference(self) -> None:
        source = """<alerts xmlns="urn:oasis:names:tc:emergency:cap:1.2">
          <alert>
            <identifier>warning</identifier><sender>unit</sender>
            <sent>2026-12-02T08:16:00+08:00</sent><msgType>Alert</msgType>
            <status>Actual</status><scope>Public</scope>
            <info><headline>大雷雨即時訊息</headline></info>
          </alert>
          <alert>
            <identifier>cancel</identifier><sender>unit</sender>
            <sent>2026-12-02T09:00:00+08:00</sent><msgType>Cancel</msgType>
            <status>Actual</status><scope>Public</scope>
            <references>unit,warning,2026-12-02T08:16:00+08:00</references>
          </alert>
        </alerts>"""
        for dataset_id in ("W-C0033-007", "W-C0033-002"):
            with self.subTest(dataset_id=dataset_id):
                initial, cancel = cwa._parse_cap_file(source.encode(), dataset_id)
                self.assertEqual(initial.title, "大雷雨即時訊息")
                self.assertEqual(cancel.official_id, "cancel")
                self.assertTrue(cancel.is_cancellation)
                self.assertTrue(cancel.reference_only)
                self.assertEqual(cancel.title, "")
                self.assertEqual(cancel.description, "")
                self.assertEqual(
                    cancel.references, (("unit", "warning", initial.issue_at),)
                )

    def test_cap_ignores_test_private_ack_and_unusable_messages(self) -> None:
        base = {
            "identifier": "notice",
            "sender": "unit",
            "sent": "2026-12-02T09:00:00+08:00",
            "status": "Actual",
            "scope": "Public",
            "msgType": "Cancel",
            "references": "unit,warning,2026-12-02T08:16:00+08:00",
        }
        cases = (
            {"msgType": "Ack", "info": {"headline": "大雷雨即時訊息"}},
            {"msgType": "Error", "info": {"headline": "大雷雨即時訊息"}},
            {"msgType": "Update"},
            {"scope": "Private"},
            {"status": "Test", "info": {"headline": "解除大雷雨即時訊息"}},
            {"status": ""},
            {"sender": ""},
            {"references": "unusable"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self.assertEqual(
                    cwa.normalize_api_alerts(
                        "W-C0033-007", {"records": [{**base, **overrides}]}
                    ),
                    (),
                )

    def test_structured_message_type_overrides_cancellation_language(self) -> None:
        for msg_type, title, expected in (
            ("Alert", "解除颱風警報", False),
            ("Update", "海上颱風警報解除", False),
            ("Cancel", "海上颱風警報", True),
            ("", "海上颱風警報解除", True),
        ):
            with self.subTest(msg_type=msg_type):
                (event,) = cwa.normalize_api_alerts(
                    "W-C0034-001",
                    {
                        "records": {
                            "tropicalCyclone": [
                                {
                                    "headline": title,
                                    "msgType": msg_type,
                                    "description": "警報解除前請持續留意。",
                                    "areaDesc": "臺灣東北部海面、巴士海峽",
                                }
                            ]
                        }
                    },
                )
                self.assertIs(event.is_cancellation, expected)
                self.assertEqual(event.areas, ())
                self.assertEqual(event.display_areas, ("臺灣東北部海面、巴士海峽",))

    def test_integrated_content_preserves_each_record_and_its_own_title(self) -> None:
        records = [
            {
                "datasetInfo": {"datasetDescription": "大雨特報"},
                "contents": {
                    "content": [
                        {"contentText": "臺南市有局部大雨。"},
                        {"contentText": "請留意。"},
                    ]
                },
            },
            {
                "datasetInfo": {"datasetDescription": "低溫特報"},
                "contents": {"content": {"contentText": "金門縣部分地區將有濃霧。"}},
            },
        ]
        rain, cold = cwa.normalize_api_alerts(
            "W-C0033-002", {"records": {"record": records}}
        )
        self.assertEqual(rain.category, "rain")
        self.assertEqual(rain.description, "臺南市有局部大雨。\n請留意。")
        self.assertEqual(cold.category, "cold")
        self.assertEqual(cold.description, "金門縣部分地區將有濃霧。")

    def test_warning_event_is_classified_and_extracts_areas(self) -> None:
        payload = {
            "records": {
                "record": [
                    {
                        "headline": "豪雨特報",
                        "description": "臺南市及高雄市有局部豪雨。",
                        "sent": "2026-07-12T08:00:00+08:00",
                        "identifier": "rain-1",
                        "area": {
                            "location": [
                                {"locationName": "臺南市"},
                                {"locationName": "高雄市"},
                            ]
                        },
                    }
                ]
            }
        }
        events = cwa.normalize_api_alerts(cwa.API_DATASETS["weather_warning"], payload)
        self.assertEqual(events[0].category, "rain")
        self.assertEqual(events[0].areas, ("臺南市", "高雄市"))

    def test_all_seven_alert_datasets_normalize_minimal_fixtures(self) -> None:
        for name, (expected_category, payload) in API_ALERT_CASES.items():
            with self.subTest(dataset=name):
                events = cwa.normalize_api_alerts(cwa.API_DATASETS[name], payload)
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].category, expected_category)
                self.assertEqual(events[0].dataset_id, cwa.API_DATASETS[name])
                self.assertTrue(events[0].title)

    def test_all_eight_datasets_accept_empty_results(self) -> None:
        self.assertEqual(cwa.normalize_api_weather({"records": {}}), ())
        for name, dataset_id in cwa.API_DATASETS.items():
            if name == "weather":
                continue
            with self.subTest(dataset=name):
                self.assertEqual(
                    cwa.normalize_api_alerts(dataset_id, {"records": {}}),
                    (),
                )

    def test_all_eight_datasets_ignore_records_missing_required_content(self) -> None:
        weather_missing_elements = {
            "records": {"location": [{"locationName": "臺北市"}]}
        }
        self.assertEqual(cwa.normalize_api_weather(weather_missing_elements), ())

        missing_alert_content = {
            "records": {"record": [{"identifier": "missing-content"}]}
        }
        for name, dataset_id in cwa.API_DATASETS.items():
            if name == "weather":
                continue
            with self.subTest(dataset=name):
                self.assertEqual(
                    cwa.normalize_api_alerts(dataset_id, missing_alert_content),
                    (),
                )

    def test_json_bounds_shape_and_success_flag(self) -> None:
        self.assertEqual(
            cwa.parse_json_document(b'{"success":"true"}')["success"], "true"
        )
        with self.assertRaises(cwa.CWAResponseTooLargeError):
            cwa.parse_json_document(b"{}", max_bytes=1)
        with self.assertRaises(cwa.CWAParseError):
            cwa.parse_json_document(b"[]")
        with self.assertRaises(cwa.CWAParseError):
            cwa.parse_json_document(b'{"success":"false"}')

    def test_malformed_and_non_utf8_json_are_rejected(self) -> None:
        samples = (b"{", b'{"success": tru}', b"\xff\xfe\x00")
        for sample in samples:
            with self.subTest(sample=sample):
                with self.assertRaises(cwa.CWAParseError):
                    cwa.parse_json_document(sample)


class ImageSecurityTests(unittest.TestCase):
    @staticmethod
    def make_png() -> bytes:
        buffer = BytesIO()
        Image.new("RGBA", (2, 2), (255, 255, 255, 255)).save(buffer, format="PNG")
        return buffer.getvalue()

    def test_png_signature_decode_and_hash(self) -> None:
        data = self.make_png()
        digest = cwa.validate_typhoon_png(data)
        self.assertEqual(len(digest), 64)
        with self.assertRaises(cwa.CWASecurityError):
            cwa.validate_typhoon_png(b"not-png")

    def test_url_allowlist_rejects_scheme_host_port_and_path(self) -> None:
        self.assertEqual(
            cwa.validate_typhoon_url("https://www.cwa.gov.tw/Data/typhoon/I10.png?_=1"),
            "https://www.cwa.gov.tw/Data/typhoon/I10.png?_=1",
        )
        invalid = (
            "http://www.cwa.gov.tw/Data/typhoon/I10.png",
            "https://example.com/Data/typhoon/I10.png",
            "https://www.cwa.gov.tw:444/Data/typhoon/I10.png",
            "https://www.cwa.gov.tw/Data/typhoon/B20.png",
        )
        for url in invalid:
            with self.subTest(url=url):
                with self.assertRaises(cwa.CWASecurityError):
                    cwa.validate_typhoon_url(url)

    def test_cwa_tls_context_retains_certificate_and_hostname_checks(self) -> None:
        context = cwa.build_cwa_ssl_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        strict_flag = getattr(ssl, "VERIFY_X509_STRICT", 0)
        if strict_flag:
            self.assertFalse(context.verify_flags & strict_flag)


class APIAlertBatchTests(unittest.IsolatedAsyncioTestCase):
    """Validate concurrent API alert aggregation and partial failures."""

    @staticmethod
    def make_event(dataset_id: str, index: int = 0) -> cwa.AlertEvent:
        """Create one deterministic normalized event.

        Args:
            dataset_id: Dataset ID embedded in the event identity.
            index: Event position within that dataset.

        Returns:
            Normalized alert event fixture.
        """

        return cwa.AlertEvent(
            source="api",
            category="other",
            title=f"{dataset_id}-{index}",
            description="測試警報",
            published_at="2026-07-12T08:00:00+08:00",
            effective_at="2026-07-12T08:00:00+08:00",
            expires_at="",
            areas=(),
            link="https://www.cwa.gov.tw/",
            official_id=f"{dataset_id}-{index}",
            bulletin_no="",
            is_cancellation=False,
        )

    async def test_one_failure_retains_other_events_and_original_error(self) -> None:
        selected = cwa.ALERT_DATASET_IDS
        failed_dataset_id = selected[3]
        secret = "CWA-BATCH-SECRET"
        raw_error = cwa.CWAAuthenticationError(
            401,
            "授權失敗：https://opendata.cwa.gov.tw/data?Authorization="
            f"{secret}&format=JSON",
        )
        client = cwa.CWAClient(session=FakeSession([]), api_key=secret)

        async def fetch(dataset_id: str) -> tuple[cwa.AlertEvent, ...]:
            if dataset_id == failed_dataset_id:
                raise raw_error
            return (self.make_event(dataset_id),)

        with patch.object(client, "fetch_api_alert_dataset", new=fetch):
            with self.assertRaises(cwa.CWAAlertBatchError) as caught:
                await client.fetch_api_alerts(selected)

        error = caught.exception
        self.assertEqual(
            [event.official_id for event in error.partial_events],
            [
                f"{dataset_id}-0"
                for dataset_id in selected
                if dataset_id != failed_dataset_id
            ],
        )
        self.assertEqual(error.failed_dataset_ids, (failed_dataset_id,))
        self.assertIs(error.dataset_errors[failed_dataset_id], raw_error)
        self.assertIsInstance(
            error.dataset_errors[failed_dataset_id],
            cwa.CWAAuthenticationError,
        )
        with self.assertRaises(TypeError):
            error.dataset_errors[failed_dataset_id] = RuntimeError("不可修改")
        self.assertNotIn(secret, str(error))
        self.assertNotIn("?", str(error))
        self.assertNotIn(secret, error.failure_summaries[failed_dataset_id])

    async def test_matching_specialized_warning_replaces_integrated_duplicate(
        self,
    ) -> None:
        combined = {
            "records": {
                "record": [
                    {
                        "datasetInfo": {
                            "datasetDescription": "陸上強風特報",
                            "issueTime": "2026-12-01 22:44:00",
                        },
                        "contents": {"content": {"contentText": "新北市風力偏強。"}},
                        "hazardConditions": {
                            "hazards": {
                                "hazard": [
                                    {
                                        "info": {
                                            "phenomena": "陸上強風",
                                            "language": "zh-TW",
                                        }
                                    }
                                ]
                            }
                        },
                    }
                ]
            }
        }
        specialized = {
            "records": {
                "info": [
                    {
                        "event": "強風",
                        "headline": "陸上強風特報(黃色燈號)",
                        "effective": "2026-12-01T22:44:00+08:00",
                        "area": [{"areaDesc": "新北市瑞芳區"}],
                    }
                ]
            }
        }
        selected = ("W-C0033-002", "W-C0033-006")
        original = cwa.normalize_api_alerts(selected[0], combined)
        dedicated = cwa.normalize_api_alerts(selected[1], specialized)
        client = cwa.CWAClient(session=FakeSession([]), api_key="test")
        with patch.object(
            client,
            "fetch_api_alert_dataset",
            AsyncMock(side_effect=[original, dedicated]),
        ):
            self.assertEqual(await client.fetch_api_alerts(selected), dedicated)
        with patch.object(
            client,
            "fetch_api_alert_dataset",
            AsyncMock(side_effect=[original, cwa.CWAClientError("資料集逾時")]),
        ):
            with self.assertRaises(cwa.CWAAlertBatchError) as caught:
                await client.fetch_api_alerts(selected)
            self.assertEqual(caught.exception.partial_events, original)

    async def test_all_success_preserves_dataset_and_event_order(self) -> None:
        selected = cwa.ALERT_DATASET_IDS
        releases = {dataset_id: asyncio.Event() for dataset_id in selected}
        all_started = asyncio.Event()
        started: list[str] = []
        client = cwa.CWAClient(session=FakeSession([]), api_key="test-key")

        async def fetch(dataset_id: str) -> tuple[cwa.AlertEvent, ...]:
            started.append(dataset_id)
            if len(started) == len(selected):
                all_started.set()
            await releases[dataset_id].wait()
            return (
                self.make_event(dataset_id, 0),
                self.make_event(dataset_id, 1),
            )

        with patch.object(client, "fetch_api_alert_dataset", new=fetch):
            task = asyncio.create_task(client.fetch_api_alerts(selected))
            await asyncio.wait_for(all_started.wait(), timeout=1)
            for dataset_id in reversed(selected):
                releases[dataset_id].set()
                await asyncio.sleep(0)
            events = await task

        self.assertEqual(started, list(selected))
        self.assertEqual(
            [event.official_id for event in events],
            [f"{dataset_id}-{index}" for dataset_id in selected for index in (0, 1)],
        )

    async def test_cancellation_is_not_wrapped_as_partial_failure(self) -> None:
        selected = cwa.ALERT_DATASET_IDS[:2]
        client = cwa.CWAClient(session=FakeSession([]), api_key="test-key")

        async def fetch(dataset_id: str) -> tuple[cwa.AlertEvent, ...]:
            await asyncio.sleep(0)
            if dataset_id == selected[0]:
                raise asyncio.CancelledError
            return (self.make_event(dataset_id),)

        with patch.object(client, "fetch_api_alert_dataset", new=fetch):
            with self.assertRaises(asyncio.CancelledError):
                await client.fetch_api_alerts(selected)


class TsunamiReportTests(unittest.TestCase):
    def test_api_and_rss_extract_same_report_without_guessing(self) -> None:
        records = {
            "Tsunami": [
                {"ReportType": "海嘯消息", "TsunamiNo": 115008, "ReportNo": 2},
                {"ReportType": "海嘯消息", "TsunamiNo": 115008},
            ],
        }
        api = cwa.normalize_api_alerts(
            cwa.API_DATASETS["tsunami"], {"records": records}
        )
        self.assertEqual([event.tsunami_report for event in api], ["11500802", ""])
        rss = cwa.normalize_rss_alerts(
            [
                cwa.RSSItem(
                    "海嘯消息",
                    "",
                    "https://scweb.cwa.gov.tw/zh-tw/tsunami/details?fileString=11500802",
                    "",
                    "",
                ),
                cwa.RSSItem(
                    "海嘯消息", "海嘯編號：115008\n報文編號：第2報", "", "", ""
                ),
                cwa.RSSItem("海嘯消息", "海嘯編號：115008", "", "", ""),
                cwa.RSSItem(
                    "海嘯消息",
                    "",
                    "https://example.org/zh-tw/tsunami/details?fileString=11500802",
                    "",
                    "",
                ),
            ]
        )
        self.assertEqual(
            [event.tsunami_report for event in rss], ["11500802", "11500802", "", ""]
        )


class AsyncTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_diagnostic_checks_all_datasets_and_sanitizes_errors(
        self,
    ) -> None:
        secret = "CWA-DIAGNOSTIC-SECRET"
        client = cwa.CWAClient(session=FakeSession([]), api_key=secret)
        forecast_id = cwa.API_DATASETS["weather"]
        failed = cwa.API_DATASETS["significant_earthquake"]
        fetch_weather = AsyncMock(
            side_effect=cwa.CWAClientError(
                "連線逾時 https://opendata.cwa.gov.tw/path?Authorization="
                f"{secret}&format=JSON"
            )
        )

        async def fetch_alert(dataset_id: str, **kwargs: Any):
            if dataset_id == failed:
                raise cwa.CWAAuthenticationError(401, f"授權失敗：{secret}")
            return (APIAlertBatchTests.make_event(dataset_id),)

        fetch_alerts = AsyncMock(side_effect=fetch_alert)
        with (
            patch.object(client, "fetch_api_weather", fetch_weather),
            patch.object(client, "fetch_api_alert_dataset", fetch_alerts),
        ):
            result = await client.test_api()

        self.assertTrue(result["ok"])
        self.assertTrue(result["partial"])
        self.assertEqual(result["count"], 0)
        self.assertIn("縣市預報：連線逾時", result["message"])
        rows = {row["id"]: row for row in result["datasets"]}
        self.assertEqual(tuple(rows), (forecast_id, *cwa.ALERT_DATASET_IDS))
        self.assertEqual(
            [call.args[0] for call in fetch_alerts.await_args_list],
            list(cwa.ALERT_DATASET_IDS),
        )
        self.assertEqual(rows[failed]["label"], "顯著有感地震")
        self.assertEqual(rows[failed]["status"], "error")
        self.assertIsNone(rows[failed]["count"])
        self.assertEqual(rows[forecast_id]["status"], "error")
        self.assertNotIn("?", rows[forecast_id]["error"])
        self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(rows[cwa.API_DATASETS["tsunami"]]["count"], 1)
        self.assertEqual(rows[cwa.API_DATASETS["tsunami"]]["status"], "ok")
        self.assertIsNone(rows[cwa.API_DATASETS["tsunami"]]["error"])
        for row in rows.values():
            self.assertIsNotNone(datetime.fromisoformat(row["checked_at"]).tzinfo)

    async def test_api_diagnostic_limits_concurrency(self) -> None:
        client = cwa.CWAClient(session=FakeSession([]), api_key="test")
        running = peak = 0

        async def fetch(*args: Any, **kwargs: Any):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            try:
                await asyncio.sleep(0)
                return ()
            finally:
                running -= 1

        with (
            patch.object(client, "fetch_api_weather", new=fetch),
            patch.object(client, "fetch_api_alert_dataset", new=fetch),
        ):
            result = await client.test_api()

        self.assertTrue(result["ok"])
        self.assertFalse(result["partial"])
        self.assertGreater(peak, 1)
        self.assertLessEqual(peak, cwa._API_DIAGNOSTIC_CONCURRENCY)
        self.assertTrue(all(row["count"] == 0 for row in result["datasets"]))

    async def test_api_diagnostic_all_probes_failing_is_unavailable(self) -> None:
        client = cwa.CWAClient(session=FakeSession([]), api_key="test")

        async def fetch(*args: Any, **kwargs: Any):
            await asyncio.Event().wait()

        with (
            patch.object(client, "fetch_api_weather", new=fetch),
            patch.object(client, "fetch_api_alert_dataset", new=fetch),
            patch.object(cwa, "_API_DIAGNOSTIC_TIMEOUT_SECONDS", 0.01),
        ):
            result = await asyncio.wait_for(client.test_api(), timeout=1)

        self.assertFalse(result["ok"])
        self.assertFalse(result["partial"])
        self.assertEqual(
            {row["error"] for row in result["datasets"]}, {"資料集診斷逾時。"}
        )

    async def test_new_alert_sources_use_official_formats_and_normalize(self) -> None:
        cap = """<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2">
          <identifier>test-warning</identifier><sent>2026-12-02T14:00:00+08:00</sent>
          <status>Actual</status><msgType>Cancel</msgType><scope>Public</scope>
          <info><language>en-US</language><headline>English</headline></info>
          <info><language>zh-TW</language><event>告警</event>
            <headline>官方警報</headline><description>請注意。</description>
            <expires>2026-12-02T16:00:00+08:00</expires>
            <area><areaDesc>臺北市信義區</areaDesc></area>
          </info></alert>"""
        packed = BytesIO()
        with ZipFile(packed, "w") as archive:
            archive.writestr("alerts/one.cap", cap)
            archive.writestr("alerts/two.xml", cap.replace("Actual", "Exercise"))
        datastore = json.dumps(
            {
                "records": {
                    "info": [
                        {
                            "event": "特報",
                            "headline": "第一筆特報",
                            "effective": "2026-12-02T14:00:00+08:00",
                            "area": [{"CountyName": "臺北市"}],
                        },
                        {
                            "event": "特報",
                            "headline": "第二筆特報",
                            "effective": "2026-12-02T14:00:00+08:00",
                            "area": [{"areaDesc": "花蓮縣"}],
                        },
                    ]
                }
            }
        ).encode()
        for category, number, format_name, content_type, body, count in (
            ("wind", "006", "JSON", "application/json", datastore, 2),
            ("thunderstorm", "007", "ZIP", "binary/octet-stream", packed.getvalue(), 1),
            ("typhoon_wind", "008", "CAP", "application/cap+xml", cap.encode(), 1),
            ("mountain_rain", "009", "CAP", "application/xml", cap.encode(), 1),
            ("fog", "010", "JSON", "application/json", datastore, 2),
        ):
            with self.subTest(category=category):
                code = f"W-C0033-{number}"
                responses = [FakeResponse(body, content_type=content_type)]
                storage = (
                    f"https://{cwa.FILE_API_STORAGE_HOST}/Warning/{code}"
                    f".{format_name.lower()}?X-Amz-Signature=ab%2F%2B%3D"
                )
                if format_name != "JSON":
                    responses.insert(
                        0, FakeResponse(status=302, headers={"Location": storage})
                    )
                session = FakeSession(responses)
                client = cwa.CWAClient(
                    session=session, api_key="test", request_attempts=1
                )
                events = await client.fetch_api_alert_dataset(code)
                self.assertEqual(len(events), count)
                self.assertEqual({event.category for event in events}, {category})
                event = events[0]
                self.assertEqual(event.areas, ("臺北市",))
                base = (
                    cwa.API_BASE_URL if format_name == "JSON" else cwa.FILE_API_BASE_URL
                )
                self.assertEqual(session.requests[0][0], f"{base}/{code}")
                self.assertEqual(
                    session.requests[0][1]["params"]["format"], format_name
                )
                if format_name != "JSON":
                    self.assertEqual(
                        session.requests[0][1]["params"]["downloadType"], "WEB"
                    )
                    self.assertEqual(
                        session.requests[0][1]["params"]["Authorization"], "test"
                    )
                    storage_url, options = session.requests[1]
                    self.assertEqual(str(storage_url), storage)
                    self.assertIsNone(options["params"])
                    self.assertEqual(event.title, "官方警報")
                    self.assertEqual(event.official_id, "test-warning")
                    self.assertTrue(event.is_cancellation)

    async def test_storage_rejects_other_paths_hosts_and_cwa_key(self) -> None:
        code = "W-C0033-008"
        storage = f"https://{cwa.FILE_API_STORAGE_HOST}/Warning/{code}.cap"
        for url in (
            storage.replace("008.cap", "009.cap"),
            storage.replace("/Warning/", "/Other/"),
            storage.replace(cwa.FILE_API_STORAGE_HOST, "untrusted.example"),
            storage.replace("https:", "http:"),
            storage.replace("/Warning", ":444/Warning"),
            storage + "?%41uthorization=other",
            storage + "?token=%43WA-PRIVATE",
        ):
            with self.subTest(url=url):
                session = FakeSession(
                    [FakeResponse(status=302, headers={"Location": url})]
                )
                client = cwa.CWAClient(
                    session=session, api_key="CWA-PRIVATE", request_attempts=1
                )
                with self.assertRaises(cwa.CWASecurityError):
                    await client.fetch_api_alert_dataset(code)
                self.assertEqual(len(session.requests), 1)

    async def test_storage_redirect_cannot_send_key_back_to_file_api(self) -> None:
        code = "W-C0033-008"
        storage = f"https://{cwa.FILE_API_STORAGE_HOST}/Warning/{code}.cap"
        session = FakeSession(
            [
                FakeResponse(status=302, headers={"Location": storage}),
                FakeResponse(
                    status=302, headers={"Location": f"{cwa.FILE_API_BASE_URL}/{code}"}
                ),
            ]
        )
        client = cwa.CWAClient(session=session, api_key="test", request_attempts=1)
        with self.assertRaises(cwa.CWASecurityError):
            await client.fetch_api_alert_dataset(code)
        self.assertEqual(len(session.requests), 2)

    async def test_missing_cap_is_reported_in_diagnostic_as_available(self) -> None:
        code = "W-C0033-008"
        storage = f"https://{cwa.FILE_API_STORAGE_HOST}/Warning/{code}.cap"
        session = FakeSession(
            [
                FakeResponse(status=302, headers={"Location": storage}),
                FakeResponse(
                    b"<Error><Code>NoSuchKey</Code></Error>",
                    status=404,
                    content_type="application/xml",
                ),
            ]
        )
        client = cwa.CWAClient(session=session, api_key="test", request_attempts=1)
        with (
            patch.object(client, "fetch_api_weather", AsyncMock(return_value=())),
            patch.object(cwa, "ALERT_DATASET_IDS", (code,)),
        ):
            result = await client.test_api()
        self.assertTrue(result["ok"])
        self.assertFalse(result["partial"])
        self.assertIn(f"暫無檔案：{code}", result["message"])
        self.assertEqual(result["datasets"][1]["status"], "missing")
        self.assertIsNone(result["datasets"][1]["count"])
        self.assertIsNone(result["datasets"][1]["error"])

    async def test_unverified_missing_file_responses_remain_errors(self) -> None:
        for code, extension, on_storage, status, body in (
            (
                "W-C0033-008",
                "cap",
                False,
                404,
                b"<Error><Code>NoSuchKey</Code></Error>",
            ),
            (
                "W-C0033-008",
                "cap",
                True,
                404,
                b"<Error><Code>NoSuchBucket</Code></Error>",
            ),
            ("W-C0033-008", "cap", True, 404, b"<not-xml"),
            (
                "W-C0033-008",
                "cap",
                True,
                403,
                b"<Error><Code>AccessDenied</Code></Error>",
            ),
            ("W-C0033-007", "zip", True, 404, b"<Error><Code>NoSuchKey</Code></Error>"),
        ):
            with self.subTest(
                code=code, on_storage=on_storage, status=status, body=body
            ):
                responses = [
                    FakeResponse(body, status=status, content_type="application/xml")
                ]
                if on_storage:
                    storage = f"https://{cwa.FILE_API_STORAGE_HOST}/Warning/{code}.{extension}"
                    responses.insert(
                        0, FakeResponse(status=302, headers={"Location": storage})
                    )
                session = FakeSession(responses)
                client = cwa.CWAClient(
                    session=session, api_key="test", request_attempts=1
                )
                with self.assertRaises(cwa.CWAHTTPError) as raised:
                    await client.fetch_api_alert_dataset(code)
                self.assertEqual(raised.exception.status, status)

    async def test_cap_and_zip_errors_are_bounded_and_redirect_is_rejected(
        self,
    ) -> None:
        for code, response, error in (
            (
                "W-C0033-007",
                FakeResponse(b"invalid", content_type="application/zip"),
                cwa.CWAParseError,
            ),
            (
                "W-C0033-008",
                FakeResponse(
                    '<!DOCTYPE alert [<!ENTITY x "data">]><alert/>'.encode("utf-16"),
                    content_type="text/xml",
                ),
                cwa.CWASecurityError,
            ),
            (
                "W-C0033-008",
                FakeResponse(
                    status=302,
                    headers={"Location": f"{cwa.FILE_API_BASE_URL}/W-C0033-009"},
                ),
                cwa.CWASecurityError,
            ),
        ):
            with self.subTest(code=code, error=error):
                session = FakeSession([response])
                client = cwa.CWAClient(
                    session=session, api_key="test", request_attempts=1
                )
                with self.assertRaises(error):
                    await client.fetch_api_alert_dataset(code)
                self.assertEqual(len(session.requests), 1)

    async def test_empty_warning_archive_and_cap_document_are_healthy(self) -> None:
        empty_archive = BytesIO()
        with ZipFile(empty_archive, "w"):
            pass
        session = FakeSession(
            [
                FakeResponse(empty_archive.getvalue(), content_type="application/zip"),
                FakeResponse(b"<alerts/>", content_type="application/cap+xml"),
            ]
        )
        client = cwa.CWAClient(session=session, api_key="test", request_attempts=1)
        self.assertEqual(await client.fetch_api_alert_dataset("W-C0033-007"), ())
        self.assertEqual(await client.fetch_api_alert_dataset("W-C0033-008"), ())

    async def test_cap_archive_rejects_oversized_uncompressed_member(self) -> None:
        packed = BytesIO()
        with ZipFile(packed, "w") as archive:
            archive.writestr("oversized.cap", b"0" * 128)
        session = FakeSession(
            [
                FakeResponse(packed.getvalue(), content_type="application/zip"),
            ]
        )
        client = cwa.CWAClient(session=session, api_key="test", request_attempts=1)
        with patch.object(cwa, "MAX_XML_BYTES", 100):
            with self.assertRaises(cwa.CWAResponseTooLargeError):
                await client.fetch_api_alert_dataset("W-C0033-007")

    async def test_injected_session_is_not_closed(self) -> None:
        session = FakeSession([])
        client = cwa.CWAClient(session=session)
        await client.close()
        self.assertFalse(session.closed)

    async def test_api_same_host_redirect_is_allowed_and_keeps_key(self) -> None:
        dataset_id = cwa.API_DATASETS["weather"]
        redirected_path = f"/api/v1/rest/datastore/{dataset_id}?canonical=1"
        session = FakeSession(
            [
                FakeResponse(status=302, headers={"Location": redirected_path}),
                FakeResponse(b'{"success":true,"records":{}}'),
            ]
        )
        secret = "CWA-REDIRECT-SECRET"
        client = cwa.CWAClient(
            session=session,
            api_key=secret,
            request_attempts=1,
        )

        payload = await client.fetch_api_dataset(dataset_id)

        self.assertEqual(payload["records"], {})
        self.assertEqual(len(session.requests), 2)
        self.assertTrue(
            session.requests[1][0].startswith("https://opendata.cwa.gov.tw/")
        )
        self.assertIn("canonical=1", session.requests[1][0])
        for _, kwargs in session.requests:
            self.assertFalse(kwargs["allow_redirects"])
            self.assertEqual(kwargs["params"]["Authorization"], secret)

    async def test_rss_same_host_allowed_feed_redirect_is_followed(self) -> None:
        session = FakeSession(
            [
                FakeResponse(
                    status=301,
                    headers={"Location": "/rss/forecast/36_01.xml"},
                ),
                FakeResponse(
                    b'<rss version="2.0"><channel /></rss>',
                    content_type="text/xml",
                ),
            ]
        )
        client = cwa.CWAClient(session=session, request_attempts=1)

        items = await client.fetch_rss_items(cwa.RSS_WARNING_URL)

        self.assertEqual(items, ())
        self.assertEqual(len(session.requests), 2)
        self.assertEqual(
            session.requests[1][0],
            "https://www.cwa.gov.tw/rss/forecast/36_01.xml",
        )
        self.assertEqual(session.requests[1][1]["params"], {})

    async def test_api_redirect_policy_rejects_before_key_can_leak(self) -> None:
        dataset_id = cwa.API_DATASETS["weather"]
        allowed_path = f"/api/v1/rest/datastore/{dataset_id}"
        secret = "CWA-NEVER-FORWARD"
        invalid_locations = (
            f"https://evil.example{allowed_path}",
            f"http://opendata.cwa.gov.tw{allowed_path}",
            f"https://opendata.cwa.gov.tw:444{allowed_path}",
            "https://opendata.cwa.gov.tw/not-an-allowed-dataset",
        )
        for location in invalid_locations:
            with self.subTest(location=location):
                session = FakeSession(
                    [FakeResponse(status=302, headers={"Location": location})]
                )
                client = cwa.CWAClient(
                    session=session,
                    api_key=secret,
                    request_attempts=1,
                )

                with self.assertRaises(cwa.CWASecurityError) as caught:
                    await client.fetch_api_dataset(dataset_id)

                self.assertEqual(len(session.requests), 1)
                self.assertNotIn("evil.example", session.requests[0][0])
                self.assertNotIn(secret, str(caught.exception))

    async def test_rss_bad_path_and_fourth_redirect_are_rejected(self) -> None:
        bad_path_session = FakeSession(
            [
                FakeResponse(
                    status=302,
                    headers={"Location": "/rss/forecast/36_99.xml"},
                )
            ]
        )
        bad_path_client = cwa.CWAClient(
            session=bad_path_session,
            request_attempts=1,
        )
        with self.assertRaises(cwa.CWASecurityError):
            await bad_path_client.fetch_rss_items(cwa.RSS_WARNING_URL)
        self.assertEqual(len(bad_path_session.requests), 1)

        redirect_responses = [
            FakeResponse(
                status=302,
                headers={"Location": "/rss/Data/cwa_warning.xml"},
            )
            for _ in range(4)
        ]
        redirect_session = FakeSession(redirect_responses)
        redirect_client = cwa.CWAClient(
            session=redirect_session,
            request_attempts=1,
        )
        with self.assertRaisesRegex(cwa.CWASecurityError, "超過 3 次"):
            await redirect_client.fetch_rss_items(cwa.RSS_WARNING_URL)
        self.assertEqual(len(redirect_session.requests), 4)

    async def test_streaming_limit_stops_oversized_body(self) -> None:
        response = FakeResponse(b"123456", chunk_size=2)
        client = cwa.CWAClient(session=FakeSession([]))
        with self.assertRaises(cwa.CWAResponseTooLargeError):
            await client._read_limited(response, 5)

    async def test_download_validates_and_atomically_writes_png(self) -> None:
        data = ImageSecurityTests.make_png()
        response = FakeResponse(
            data,
            content_type="image/png; charset=binary",
            url="https://www.cwa.gov.tw/Data/typhoon/I10.png?_=fixed",
        )
        session = FakeSession([response])
        client = cwa.CWAClient(session=session)
        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "bulletin.png"
            result = await client.download_typhoon_bulletin(
                destination,
                cache_token="fixed",
            )
            self.assertEqual(destination.read_bytes(), data)
            self.assertEqual(result.size, len(data))
            self.assertFalse(destination.with_name("bulletin.png.part").exists())
        self.assertEqual(len(session.requests), 1)
        self.assertFalse(session.requests[0][1]["allow_redirects"])

    async def test_official_media_accepts_real_path_shapes_and_omits_credentials(
        self,
    ) -> None:
        data = ImageSecurityTests.make_png()
        session = FakeSession([FakeResponse(data, content_type="image/png")])
        client = cwa.CWAClient(session=session, api_key="secret")
        url = (
            "https://scweb.cwa.gov.tw/webdata/OLDEQ/202611/EE2026112516471755081_H.png"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            saved = await client.download_official_media(
                url + "?Authorization=discard", Path(temp_dir), "report"
            )
            self.assertEqual(saved.read_bytes(), data)
        request_url, options = session.requests[0]
        self.assertEqual(request_url, url)
        self.assertEqual(set(options["params"]), {"_"})

    async def test_reads_public_archive_and_satellite_index(self) -> None:
        archive = b"""
        <script>const bad = '<a href="/zh-tw/tsunami/details?fileString=99999999">';</script>
        <a href="/zh-tw/tsunami/details?fileString=11500801">1</a>
        <a href="/zh-tw/tsunami/details?fileString=11500802">2</a>
        """
        satellite = b"""
        10:{"img":'LCC_IR1_CR_1000/LCC_IR1_CR_1000-2026-11-30-12-40.jpg'},
        0:{"img":'LCC_IR1_CR_1000/LCC_IR1_CR_1000-2026-11-30-12-20.jpg'},
        0:{"img":'LCC_IR1_CR_2750/LCC_IR1_CR_2750-2026-11-30-12-30.jpg'},
        """
        session = FakeSession(
            [
                FakeResponse(archive, content_type="text/html"),
                FakeResponse(satellite, content_type="application/javascript"),
            ]
        )
        client = cwa.CWAClient(session=session, api_key="not-used")
        self.assertEqual(await client.latest_tsunami_report(), "11500802")
        url, observed_at = await client.latest_satellite_image()
        self.assertEqual(observed_at, datetime(2026, 11, 30, 12, 20))
        self.assertEqual(
            url,
            f"https://www.cwa.gov.tw{cwa.SATELLITE_IMAGE_PREFIX}2026-11-30-12-20.jpg",
        )
        self.assertTrue(
            all(set(options["params"]) == {"_"} for _, options in session.requests)
        )

    async def test_tsunami_image_cannot_redirect_to_another_bulletin(self) -> None:
        url = cwa.tsunami_media_urls("11500802")["tsunami_bulletin"]
        session = FakeSession(
            [
                FakeResponse(
                    status=302,
                    headers={"Location": url.replace("11500802", "11500801")},
                )
            ]
        )
        client = cwa.CWAClient(session=session)
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaises(cwa.CWASecurityError):
                await client.download_official_media(url, Path(temp_dir), "report")
            self.assertFalse(list(Path(temp_dir).iterdir()))
        self.assertEqual(len(session.requests), 1)

    async def test_media_rejects_stale_or_invalid_pdfs_and_untrusted_redirects(
        self,
    ) -> None:
        published = datetime.fromisoformat("2026-11-25T12:00:00+08:00")
        url = cwa.STATIC_MEDIA["typhoon_pdf"]
        samples = (
            FakeResponse(
                b"%PDF-1.4\n%%EOF\n",
                content_type="application/pdf",
                headers={"Last-Modified": "Tue, 24 Nov 2026 00:00:00 GMT"},
            ),
            FakeResponse(
                b"not a pdf",
                content_type="application/pdf",
                headers={"Last-Modified": "Wed, 25 Nov 2026 04:00:00 GMT"},
            ),
            FakeResponse(
                status=302, headers={"Location": "https://example.com/file.pdf"}
            ),
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            for response in samples:
                session = FakeSession([response])
                client = cwa.CWAClient(session=session)
                with self.assertRaises(cwa.CWAClientError):
                    await client.download_official_media(
                        url, Path(temp_dir), "notice", modified_since=published
                    )
                self.assertEqual(len(session.requests), 1)
                self.assertEqual(list(Path(temp_dir).iterdir()), [])

    async def test_typhoon_metadata_treats_cancellation_as_inactive(self) -> None:
        data = b"var File_Time = '202610241200'; var TY_WARN_Lv = {'ID':'END'};"
        response = FakeResponse(data, content_type="application/javascript")
        client = cwa.CWAClient(session=FakeSession([response]))
        self.assertIsNone(await client.active_typhoon_issued_at())

    async def test_redirect_is_validated_before_second_request(self) -> None:
        redirect = FakeResponse(
            status=302,
            content_type="text/html",
            headers={"Location": "https://example.com/steal.png"},
        )
        session = FakeSession([redirect])
        client = cwa.CWAClient(session=session)
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaises(cwa.CWASecurityError):
                await client.download_typhoon_bulletin(Path(temp_dir) / "bulletin.png")
        self.assertEqual(len(session.requests), 1)

    async def test_api_key_is_not_in_error_message(self) -> None:
        secret = "CWA-SECRET-DO-NOT-LOG"
        for status in (401, 403):
            with self.subTest(status=status):
                response = FakeResponse(
                    b"unauthorized",
                    status=status,
                    content_type="text/plain",
                )
                session = FakeSession([response])
                client = cwa.CWAClient(
                    session=session,
                    api_key=secret,
                    request_attempts=1,
                )
                with self.assertRaises(cwa.CWAAuthenticationError) as caught:
                    await client.fetch_api_dataset(cwa.API_DATASETS["weather"])
                self.assertEqual(caught.exception.status, status)
                self.assertNotIn(secret, str(caught.exception))
                self.assertEqual(
                    session.requests[0][1]["params"]["Authorization"], secret
                )

    async def test_timeout_is_wrapped_after_bounded_attempts(self) -> None:
        session = FakeSession([asyncio.TimeoutError()])
        client = cwa.CWAClient(
            session=session,
            api_key="test-key",
            request_attempts=1,
        )

        with self.assertRaisesRegex(cwa.CWAClientError, "連線失敗或逾時"):
            await client.fetch_api_dataset(cwa.API_DATASETS["weather"])

        self.assertEqual(len(session.requests), 1)

    async def test_rate_limit_raises_specialized_error(self) -> None:
        session = FakeSession([FakeResponse(status=429)])
        client = cwa.CWAClient(
            session=session,
            api_key="test-key",
            request_attempts=1,
        )

        with self.assertRaises(cwa.CWARateLimitError) as caught:
            await client.fetch_api_dataset(cwa.API_DATASETS["weather"])

        self.assertEqual(caught.exception.status, 429)

    async def test_transient_5xx_retries_then_succeeds(self) -> None:
        response = FakeResponse(b'{"success":true,"records":{}}')
        session = FakeSession([FakeResponse(status=503), response])
        client = cwa.CWAClient(
            session=session,
            api_key="test-key",
            request_attempts=2,
        )

        with patch.object(cwa.asyncio, "sleep", new=AsyncMock()) as sleep:
            payload = await client.fetch_api_dataset(cwa.API_DATASETS["weather"])

        self.assertEqual(payload["records"], {})
        self.assertEqual(len(session.requests), 2)
        sleep.assert_awaited_once_with(0.5)

    async def test_exhausted_5xx_raises_http_error(self) -> None:
        for status in (500, 502, 503):
            with self.subTest(status=status):
                session = FakeSession([FakeResponse(status=status)])
                client = cwa.CWAClient(
                    session=session,
                    api_key="test-key",
                    request_attempts=1,
                )
                with self.assertRaises(cwa.CWAHTTPError) as caught:
                    await client.fetch_api_dataset(cwa.API_DATASETS["weather"])
                self.assertEqual(caught.exception.status, status)

    async def test_declared_api_body_over_size_limit_is_rejected(self) -> None:
        response = FakeResponse(
            b"{}",
            content_length=cwa.MAX_JSON_BYTES + 1,
        )
        client = cwa.CWAClient(
            session=FakeSession([response]),
            api_key="test-key",
            request_attempts=1,
        )

        with self.assertRaises(cwa.CWAResponseTooLargeError):
            await client.fetch_api_dataset(cwa.API_DATASETS["weather"])

    async def test_malformed_api_json_response_is_rejected(self) -> None:
        client = cwa.CWAClient(
            session=FakeSession([FakeResponse(b"{")]),
            api_key="test-key",
            request_attempts=1,
        )

        with self.assertRaises(cwa.CWAParseError):
            await client.fetch_api_dataset(cwa.API_DATASETS["weather"])


if __name__ == "__main__":
    unittest.main()
