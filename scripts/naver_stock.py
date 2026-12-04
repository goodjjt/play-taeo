#!/usr/bin/env python3
"""네이버 증권에서 종목 투자 지표를 가져옵니다(기본: 삼성전자 005930).

가져오는 지표: 시가총액, PER, PBR, 배당수익률, 52주 최고·최저.
표준 라이브러리만 씁니다. 네이버의 비공식 엔드포인트를 쓰므로 예고 없이 바뀔 수 있습니다.

사용법:
    python3 scripts/naver_stock.py [--code 005930] [--json] [--out DIR]
"""

import argparse
import csv
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

JSON_URL = "https://m.stock.naver.com/api/stock/{code}/integration"
HTML_URL = "https://finance.naver.com/item/main.naver?code={code}"
USER_AGENT = "Mozilla/5.0 (compatible; naver-stock-script/1.0)"
TIMEOUT = 10
KST = timezone(timedelta(hours=9))

# (키, 표시 이름, 모바일 JSON code, PC 페이지 em id)
FIELDS = [
    ("market_cap", "시가총액", "marketValue", "_market_sum"),
    ("per", "PER", "per", "_per"),
    ("pbr", "PBR", "pbr", "_pbr"),
    ("dividend_yield", "배당수익률", "dividendYieldRatio", "_dvr"),
    ("high_52w", "52주 최고", "highPriceOf52Weeks", None),
    ("low_52w", "52주 최저", "lowPriceOf52Weeks", None),
]
LABELS = {key: label for key, label, _, _ in FIELDS}


class IndicatorError(Exception):
    """지표를 가져오지 못했을 때 냅니다."""


def parse_number(s):
    """'1,234조 5,678억', '12.34배', '1.23%', '88,800원' 같은 문자열을 숫자로 바꿉니다.

    조/억 단위는 원 단위 정수로 바꿉니다. 숫자가 없으면(N/A, '-', 빈 값) None을 돌려줍니다.
    """
    if s is None:
        return None
    text = str(s).replace(",", "").strip()
    if not re.search(r"\d", text):
        return None
    if "조" in text or "억" in text:
        total = 0
        for num, unit in re.findall(r"(-?\d+(?:\.\d+)?)\s*(조|억)", text):
            total += float(num) * (10 ** 12 if unit == "조" else 10 ** 8)
        return int(round(total))
    m = re.search(r"-?\d+(?:\.\d+)?", text)
    value = float(m.group())
    return int(value) if value.is_integer() and "." not in m.group() else value


def _entry(key, raw):
    return {"label": LABELS[key], "raw": raw, "value": parse_number(raw)}


def parse_json(data):
    """모바일 증권 integration JSON(dict)에서 지표를 뽑습니다."""
    infos = {}
    for item in data.get("totalInfos") or []:
        if isinstance(item, dict) and item.get("code"):
            infos[item["code"]] = item.get("value")
    indicators = {}
    for key, _, json_code, _ in FIELDS:
        if json_code in infos and infos[json_code] is not None:
            indicators[key] = _entry(key, str(infos[json_code]).strip())
    return {"name": data.get("stockName"), "indicators": indicators}


class _MainPageParser(HTMLParser):
    """PC 종목 메인 페이지에서 em#_per 같은 값과 52주 최고·최저 행을 읽습니다."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.em_ids = {em_id for _, _, _, em_id in FIELDS if em_id}
        self.values = {}
        self.title = ""
        self._in_title = False
        self._em_id = None
        self._em_buf = []
        self._th_buf = None
        self._want_52 = False
        self._in_52_td = False
        self._em_52 = None
        self.week52 = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "title":
            self._in_title = True
        elif tag == "em":
            if attrs.get("id") in self.em_ids:
                self._em_id = attrs["id"]
                self._em_buf = []
            elif self._in_52_td:
                self._em_52 = []
        elif tag == "th":
            self._th_buf = []
        elif tag == "td" and self._want_52:
            self._in_52_td = True
            self._want_52 = False

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "em":
            if self._em_id:
                self.values[self._em_id] = " ".join("".join(self._em_buf).split())
                self._em_id = None
            elif self._em_52 is not None:
                self.week52.append("".join(self._em_52).strip())
                self._em_52 = None
        elif tag == "th" and self._th_buf is not None:
            if "52주최고" in re.sub(r"\s", "", "".join(self._th_buf)):
                self._want_52 = True
            self._th_buf = None
        elif tag == "td":
            self._in_52_td = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._em_id:
            self._em_buf.append(data)
        if self._em_52 is not None:
            self._em_52.append(data)
        if self._th_buf is not None:
            self._th_buf.append(data)


def parse_html(text):
    """PC 종목 메인 페이지 HTML(문자열)에서 지표를 뽑습니다."""
    p = _MainPageParser()
    p.feed(text)
    p.close()
    indicators = {}
    for key, _, _, em_id in FIELDS:
        if em_id and p.values.get(em_id):
            raw = p.values[em_id]
            # 시가총액 em에는 '억원' 단위가 em 밖에 있어서 마지막 숫자에 억을 붙여 줍니다.
            if key == "market_cap" and not raw.endswith("억"):
                raw += "억"
            indicators[key] = _entry(key, raw)
    if len(p.week52) >= 2:
        indicators["high_52w"] = _entry("high_52w", p.week52[0])
        indicators["low_52w"] = _entry("low_52w", p.week52[1])
    name = p.title.split(":")[0].strip() or None
    return {"name": name, "indicators": indicators}


def _http_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def fetch_indicators(code="005930"):
    """모바일 JSON을 먼저 쓰고, 실패하거나 빠진 지표가 있으면 PC 페이지 HTML로 채웁니다."""
    errors = []
    result = {"name": None, "indicators": {}}
    sources = []
    try:
        data = json.loads(_http_get(JSON_URL.format(code=code)).decode("utf-8"))
        result = parse_json(data)
        sources.append("json")
    except Exception as e:  # 네트워크, JSON 형식 오류 모두 HTML로 대체
        errors.append(f"JSON: {e}")

    missing = [k for k, _, _, _ in FIELDS if k not in result["indicators"]]
    if missing:
        try:
            html = _http_get(HTML_URL.format(code=code)).decode("cp949", errors="replace")
            fallback = parse_html(html)
            for k in missing:
                if k in fallback["indicators"]:
                    result["indicators"][k] = fallback["indicators"][k]
            result["name"] = result["name"] or fallback["name"]
            sources.append("html")
        except Exception as e:
            errors.append(f"HTML: {e}")

    missing = [LABELS[k] for k, _, _, _ in FIELDS if k not in result["indicators"]]
    if missing:
        detail = f" ({'; '.join(errors)})" if errors else ""
        raise IndicatorError(f"{code}: 다음 지표를 가져오지 못했습니다: {', '.join(missing)}{detail}")

    result["code"] = code
    result["source"] = "+".join(sources)
    result["fetched_at"] = datetime.now(KST).isoformat(timespec="seconds")
    # FIELDS 순서로 정렬
    result["indicators"] = {k: result["indicators"][k] for k, _, _, _ in FIELDS}
    return result


def format_table(result):
    lines = [f"{result.get('name') or ''} ({result['code']})  조회: {result['fetched_at']} KST"]
    width = max(len(v["label"]) for v in result["indicators"].values())
    for v in result["indicators"].values():
        lines.append(f"  {v['label'].ljust(width)}  {v['raw']}")
    return "\n".join(lines)


CSV_COLUMNS = ["fetched_at", "code", "name", "source"] + [k for k, _, _, _ in FIELDS]


def save_output(result, out_dir):
    """out_dir에 조회 시각별 JSON을 쓰고, {code}.csv에 한 줄을 덧붙입니다. 쓴 경로들을 돌려줍니다."""
    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.fromisoformat(result["fetched_at"]).strftime("%Y%m%d_%H%M%S")
    json_path = os.path.join(out_dir, f"{result['code']}_{stamp}.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    csv_path = os.path.join(out_dir, f"{result['code']}.csv")
    new_file = not os.path.exists(csv_path) or os.path.getsize(csv_path) == 0
    row = {c: result.get(c) for c in CSV_COLUMNS[:4]}
    for k, v in result["indicators"].items():
        row[k] = v["value"]
    with open(csv_path, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        if new_file:
            w.writeheader()
        w.writerow(row)
    return json_path, csv_path


def main(argv=None):
    ap = argparse.ArgumentParser(description="네이버 증권 투자 지표 조회")
    ap.add_argument("--code", default="005930", help="종목코드 (기본: 005930 삼성전자)")
    ap.add_argument("--json", action="store_true", help="JSON으로 출력")
    ap.add_argument("--out", metavar="DIR", help="결과를 JSON 파일과 CSV로 저장할 폴더")
    args = ap.parse_args(argv)

    try:
        result = fetch_indicators(args.code)
    except IndicatorError as e:
        print(f"오류: {e}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_table(result))
    if args.out:
        json_path, csv_path = save_output(result, args.out)
        print(f"저장: {json_path}, {csv_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
