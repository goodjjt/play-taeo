"""naver_stock.py 단위 테스트. 네트워크를 쓰지 않습니다.

fixtures/ 의 샘플 파일은 실제 응답이 아니라, 알려진 응답 구조를 따라 직접 만든 것입니다.
실행: python3 -m unittest discover -s scripts
"""

import csv
import json
import os
import tempfile
import unittest
from unittest import mock

import naver_stock as ns

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE_JSON = os.path.join(HERE, "fixtures", "integration_sample.json")
SAMPLE_HTML = os.path.join(HERE, "fixtures", "main_sample.html")

EXPECTED_VALUES = {
    "market_cap": 420 * 10 ** 12 + 1234 * 10 ** 8,
    "per": 15.2,
    "pbr": 1.35,
    "dividend_yield": 2.06,
    "high_52w": 88800,
    "low_52w": 49900,
}


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def fake_get(json_ok=True, html_ok=True):
    """URL에 따라 샘플 파일을 돌려주거나 실패하는 _http_get 대역."""
    def get(url):
        if "m.stock.naver.com" in url:
            if not json_ok:
                raise OSError("json down")
            return read_bytes(SAMPLE_JSON)
        if "finance.naver.com" in url:
            if not html_ok:
                raise OSError("html down")
            # 실제 페이지처럼 EUC-KR(cp949)로 인코딩해서 돌려줍니다.
            return read_bytes(SAMPLE_HTML).decode("utf-8").encode("cp949")
        raise AssertionError(f"unexpected url {url}")
    return get


class ParseNumberTest(unittest.TestCase):
    def test_trillion_and_hundred_million(self):
        self.assertEqual(ns.parse_number("1,234조 5,678억"), 1234 * 10 ** 12 + 5678 * 10 ** 8)

    def test_hundred_million_only(self):
        self.assertEqual(ns.parse_number("9,876억"), 9876 * 10 ** 8)

    def test_ratio_and_percent(self):
        self.assertEqual(ns.parse_number("12.34배"), 12.34)
        self.assertEqual(ns.parse_number("1.23%"), 1.23)

    def test_plain_price(self):
        self.assertEqual(ns.parse_number("88,800"), 88800)
        self.assertIsInstance(ns.parse_number("88,800"), int)

    def test_negative(self):
        self.assertEqual(ns.parse_number("-3.5배"), -3.5)

    def test_missing(self):
        for s in (None, "", "N/A", "-", "  "):
            self.assertIsNone(ns.parse_number(s), s)


class ParseJsonTest(unittest.TestCase):
    def test_sample(self):
        with open(SAMPLE_JSON, encoding="utf-8") as f:
            result = ns.parse_json(json.load(f))
        self.assertEqual(result["name"], "삼성전자")
        self.assertEqual(set(result["indicators"]), set(EXPECTED_VALUES))
        for key, expected in EXPECTED_VALUES.items():
            self.assertAlmostEqual(result["indicators"][key]["value"], expected, msg=key)
        self.assertEqual(result["indicators"]["per"]["raw"], "15.20배")
        self.assertEqual(result["indicators"]["per"]["label"], "PER")

    def test_missing_fields_are_left_out(self):
        result = ns.parse_json({"stockName": "X", "totalInfos": [{"code": "per", "value": "3배"}]})
        self.assertEqual(list(result["indicators"]), ["per"])

    def test_empty(self):
        self.assertEqual(ns.parse_json({}), {"name": None, "indicators": {}})


class ParseHtmlTest(unittest.TestCase):
    def test_sample(self):
        with open(SAMPLE_HTML, encoding="utf-8") as f:
            result = ns.parse_html(f.read())
        self.assertEqual(result["name"], "삼성전자")
        self.assertEqual(set(result["indicators"]), set(EXPECTED_VALUES))
        for key, expected in EXPECTED_VALUES.items():
            self.assertAlmostEqual(result["indicators"][key]["value"], expected, msg=key)
        self.assertEqual(result["indicators"]["market_cap"]["raw"], "420조 1,234억")

    def test_52week_row_not_confused_with_target_price(self):
        with open(SAMPLE_HTML, encoding="utf-8") as f:
            result = ns.parse_html(f.read())
        self.assertNotEqual(result["indicators"]["high_52w"]["value"], 95000)


class FetchIndicatorsTest(unittest.TestCase):
    def test_json_path(self):
        with mock.patch.object(ns, "_http_get", side_effect=fake_get()) as get:
            result = ns.fetch_indicators("005930")
        self.assertEqual(result["source"], "json")
        self.assertEqual(get.call_count, 1)
        self.assertEqual(result["code"], "005930")
        self.assertEqual(list(result["indicators"]), [k for k, _, _, _ in ns.FIELDS])
        self.assertTrue(result["fetched_at"].endswith("+09:00"))

    def test_falls_back_to_html_when_json_fails(self):
        with mock.patch.object(ns, "_http_get", side_effect=fake_get(json_ok=False)):
            result = ns.fetch_indicators("005930")
        self.assertEqual(result["source"], "html")
        self.assertEqual(result["name"], "삼성전자")
        for key, expected in EXPECTED_VALUES.items():
            self.assertAlmostEqual(result["indicators"][key]["value"], expected, msg=key)

    def test_html_fills_fields_missing_from_json(self):
        partial = {"stockName": "삼성전자", "totalInfos": [{"code": "per", "value": "99.99배"}]}

        def get(url):
            if "m.stock.naver.com" in url:
                return json.dumps(partial).encode("utf-8")
            return fake_get()(url)

        with mock.patch.object(ns, "_http_get", side_effect=get):
            result = ns.fetch_indicators("005930")
        self.assertEqual(result["source"], "json+html")
        self.assertEqual(result["indicators"]["per"]["value"], 99.99)  # JSON 값을 유지
        self.assertEqual(result["indicators"]["pbr"]["value"], 1.35)  # HTML에서 채움

    def test_error_lists_missing_fields_when_both_fail(self):
        with mock.patch.object(ns, "_http_get", side_effect=fake_get(json_ok=False, html_ok=False)):
            with self.assertRaises(ns.IndicatorError) as ctx:
                ns.fetch_indicators("005930")
        msg = str(ctx.exception)
        for label in ("시가총액", "PER", "PBR", "배당수익률", "52주 최고", "52주 최저"):
            self.assertIn(label, msg)
        self.assertIn("json down", msg)
        self.assertIn("html down", msg)


class SaveOutputTest(unittest.TestCase):
    def _result(self, fetched_at):
        with mock.patch.object(ns, "_http_get", side_effect=fake_get()):
            result = ns.fetch_indicators("005930")
        result["fetched_at"] = fetched_at
        return result

    def test_writes_json_and_appends_csv(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "data")
            j1, c1 = ns.save_output(self._result("2026-12-04T15:40:00+09:00"), out)
            j2, c2 = ns.save_output(self._result("2026-12-05T15:40:00+09:00"), out)

            self.assertTrue(j1.endswith("005930_20261204_154000.json"))
            self.assertTrue(j2.endswith("005930_20261205_154000.json"))
            self.assertEqual(c1, c2)
            with open(j1, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["name"], "삼성전자")

            with open(c1, encoding="utf-8", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 2)  # 헤더는 한 번만
            self.assertEqual(rows[0]["code"], "005930")
            self.assertEqual(rows[0]["per"], "15.2")
            self.assertEqual(rows[1]["fetched_at"], "2026-12-05T15:40:00+09:00")


class MainTest(unittest.TestCase):
    def test_returns_1_on_error(self):
        with mock.patch.object(ns, "_http_get", side_effect=fake_get(json_ok=False, html_ok=False)), \
                mock.patch("sys.stderr"):
            self.assertEqual(ns.main(["--code", "005930"]), 1)

    def test_json_output(self):
        with mock.patch.object(ns, "_http_get", side_effect=fake_get()), \
                mock.patch("builtins.print") as p:
            self.assertEqual(ns.main(["--json"]), 0)
        printed = json.loads(p.call_args_list[0].args[0])
        self.assertEqual(printed["indicators"]["pbr"]["value"], 1.35)


if __name__ == "__main__":
    unittest.main()
