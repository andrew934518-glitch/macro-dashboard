"""
Daily 1-Page Institutional Macro Report Generator -> Notion (Quant Portfolio DB)
- macro-dashboard 최신 JSON + HTML 위젯 내장 JS(const RAW) 완전 추출 (sector_rs periods 포함)
- 시계열 지표 1D / 5D / 20D / 60D 변화폭(Delta) 사전 계산
- 무료 Google News RSS(미국 거시·환율/원자재 + 한국 증시/환율) 72시간 뉴스 촉매 자동 수집
- 본인 API 키의 가용 모델(Flash -> Pro -> Flash-Lite) 자동 탐색 및 순수 JSON 안정 호출
- 노션 Quant Portfolio '데일리 매크로 리포트' DB에 당일 페이지 자동 Upsert
"""

import json
import os
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import requests

KST = timezone(timedelta(hours=9))
NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL_OVERRIDE = os.getenv("GEMINI_MODEL", "").strip()

NOTION_TOKEN = os.getenv("NOTION_TOKEN", "").strip()
RAW_DB_ID = os.getenv("NOTION_MACRO_REPORT_DB_ID", "").strip()


def normalize_notion_db_id(raw: str) -> str:
    text = raw.strip().split("?")[0]
    cleaned = text.replace("-", "")
    matches = re.findall(r"[0-9a-fA-F]{32}", cleaned)
    return matches[-1] if matches else raw.strip()


DB_ID = normalize_notion_db_id(RAW_DB_ID)


def notion_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


# ---------------------------------------------------------------------------
# 1. 대시보드 정량 데이터 수집 + embedded JS(const RAW) 추출 + 변화폭(Delta) 계산
# ---------------------------------------------------------------------------
class VisibleTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in ("script", "style", "svg", "noscript"):
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style", "svg", "noscript") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            txt = " ".join(data.split())
            if txt:
                self.parts.append(txt)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def summarize_numeric_array(arr: list[Any]) -> dict[str, Any]:
    valid = [(i, float(v)) for i, v in enumerate(arr) if _is_num(v)]
    if not valid:
        return {"latest": None}

    last_idx, last_val = valid[-1]
    out: dict[str, Any] = {"latest": round(last_val, 4)}

    def find_ago(steps: int) -> float | None:
        target = last_idx - steps
        for i, val in reversed(valid[:-1]):
            if i <= target:
                return val
        return None

    for label, steps in (("1d", 1), ("5d", 5), ("20d", 20), ("60d", 60)):
        prev_val = valid[-2][1] if (steps == 1 and len(valid) >= 2) else find_ago(steps)
        if prev_val is not None:
            out[f"chg_{label}"] = round(last_val - prev_val, 4)
            if abs(prev_val) > 1e-9:
                out[f"chg_{label}_pct"] = round((last_val / prev_val - 1.0) * 100.0, 2)

    recent_20 = [v for _, v in valid[-20:]]
    if len(recent_20) >= 5:
        out["min_20d"] = round(min(recent_20), 4)
        out["max_20d"] = round(max(recent_20), 4)
    return out


def summarize_dict_timeseries(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    latest = rows[-1]
    deltas: dict[str, Any] = {}
    for k, v in latest.items():
        if _is_num(v):
            deltas[k] = summarize_numeric_array([r.get(k) for r in rows])
    return {
        "_rows": n,
        "_latest_date": latest.get("date") or latest.get("Date"),
        "_latest_row": latest,
        "_deltas": deltas,
    }


def compact_with_deltas(obj: Any, depth: int = 0) -> Any:
    if depth > 7:
        return "..."

    if isinstance(obj, list):
        n = len(obj)
        if n == 0:
            return []
        sample = [x for x in obj[-30:] if x is not None]
        if n >= 8 and sample and all(_is_num(x) for x in sample):
            return summarize_numeric_array(obj)
        if n >= 8 and all(isinstance(x, str) for x in obj[:5]) and re.match(r"^\d{4}-\d{2}", str(obj[-1])):
            return {
                "start": obj[0],
                "prev_1d": obj[-2] if n >= 2 else None,
                "latest": obj[-1],
                "count": n,
            }
        if n > 20 and isinstance(obj[-1], dict):
            return summarize_dict_timeseries(obj)
        return [compact_with_deltas(x, depth + 1) for x in obj[:20]]

    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k.lower() in ("svg", "html", "colors", "palette"):
                continue
            out[k] = compact_with_deltas(v, depth + 1)
        return out

    return obj


def extract_embedded_js_json(html_text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    for pat in (
        r"\bconst\s+RAW\s*=\s*",
        r"\bconst\s+DATA\s*=\s*",
        r"\bconst\s+DATASET\s*=\s*",
        r"\bvar\s+RAW\s*=\s*",
    ):
        m = re.search(pat, html_text)
        if not m:
            continue
        try:
            obj, _ = decoder.raw_decode(html_text[m.end():])
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return None


def summarize_sector_raw(raw_obj: dict[str, Any]) -> dict[str, Any]:
    """sector_rs.html의 periods 구조에서 3M/6M/1Y 강세 TOP 3, 약세 BOTTOM 3, 로테이션 스프레드 추출."""
    periods = raw_obj.get("periods")
    if isinstance(periods, dict):
        out_periods: dict[str, Any] = {}
        for code in ("3M", "6M", "1Y"):
            p = periods.get(code)
            if not isinstance(p, dict):
                continue
            ranking = p.get("ranking") or []
            fmt = lambda r: {
                "ticker": r.get("ticker"),
                "name": r.get("name"),
                "group": r.get("group"),
                "rs": r.get("rs"),
                "excess_pt": r.get("excess"),
                "abs_ret_pct": r.get("abs_ret"),
            }
            out_periods[code] = {
                "label": p.get("label"),
                "spy_ret_pct": p.get("spy_ret"),
                "cyc_def_spread_pt": p.get("cyc_def_spread"),
                "top3": [fmt(r) for r in ranking[:3]],
                "bottom3": [fmt(r) for r in ranking[-3:]],
            }
        return {
            "as_of": raw_obj.get("as_of"),
            "updated_kst": raw_obj.get("updated_kst"),
            "periods": out_periods,
        }
    return compact_with_deltas(raw_obj)


def load_json_snapshot(path_str: str) -> Any | None:
    p = Path(path_str)
    if not p.exists():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return compact_with_deltas(raw)
    except Exception as e:
        print(f"[WARN] JSON 로드 실패 ({path_str}): {e}")
        return None


def extract_html_widget(
    path_str: str, is_sector: bool = False, keep_visible_if_embedded: bool = False, max_chars: int = 2200
) -> dict[str, Any] | None:
    p = Path(path_str)
    if not p.exists():
        return None
    try:
        html_text = p.read_text(encoding="utf-8", errors="ignore")
        result: dict[str, Any] = {}

        embedded = extract_embedded_js_json(html_text)
        if embedded is not None:
            result["embedded_data"] = (
                summarize_sector_raw(embedded) if is_sector else compact_with_deltas(embedded)
            )

        if embedded is None or keep_visible_if_embedded:
            parser = VisibleTextExtractor()
            parser.feed(html_text)
            visible = re.sub(r"\s+", " ", " | ".join(parser.parts)).strip()
            if visible:
                result["visible_text"] = visible[:max_chars] + (" ..." if len(visible) > max_chars else "")

        return result if result else None
    except Exception as e:
        print(f"[WARN] HTML 위젯 파싱 실패 ({path_str}): {e}")
        return None


# ---------------------------------------------------------------------------
# 2. 무료 실시간 매크로 뉴스 수집기 (Google News RSS · 할당량 0 소모)
# ---------------------------------------------------------------------------
def fetch_google_news_rss(query: str, hl: str, gl: str, ceid: str, limit: int = 5) -> list[dict[str, str]]:
    url = (
        "https://news.google.com/rss/search?"
        + urllib.parse.urlencode({"q": query, "hl": hl, "gl": gl, "ceid": ceid})
    )
    items: list[dict[str, str]] = []
    try:
        res = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; MacroDashboardBot/1.0)"},
            timeout=10,
        )
        if res.status_code != 200:
            return []
        root = ET.fromstring(res.text)
        for item in root.findall("./channel/item"):
            title = (item.findtext("title") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            source_el = item.find("source")
            src = (source_el.text or "").strip() if source_el is not None else ""
            if title:
                items.append({"title": title, "source": src, "pub_date": pub[:22]})
            if len(items) >= limit:
                break
    except Exception as e:
        print(f"[WARN] 뉴스 RSS 수집 실패 ({gl}): {e}")
    return items


def collect_recent_macro_news() -> list[dict[str, str]]:
    feeds = [
        ('(Fed OR "Treasury yield" OR inflation OR payrolls OR "S&P 500") when:3d', "en-US", "US", "US:en", 5),
        ('(dollar DXY OR "WTI crude" OR "gold price" OR copper) when:3d', "en-US", "US", "US:en", 4),
        ('(코스피 OR "원달러 환율" OR 한국은행 OR "미국 국채금리" OR VKOSPI) when:3d', "ko", "KR", "KR:ko", 6),
    ]
    seen_titles = set()
    news: list[dict[str, str]] = []
    for q, hl, gl, ceid, lim in feeds:
        for row in fetch_google_news_rss(q, hl, gl, ceid, limit=lim):
            key = row["title"][:45].lower()
            if key not in seen_titles:
                seen_titles.add(key)
                news.append(row)
    print(f"[NEWS] 최근 72시간 매크로 뉴스 {len(news)}건 수집 완료 (무료 RSS)")
    return news


def collect_dashboard_context() -> dict[str, Any]:
    json_sources = {
        "macro_core": "macro_data.json",
        "institutional_macro": "docs/data/institutional_macro.json",
        "fedwatch": "fedwatch_latest.json",
        "macro_tracker": "macro_tracker_latest.json",
        "fx_commodities": "docs/data/fx_commodities.json",
        "cot_positioning": "docs/data/cot_positioning.json",
        "kr_volatility_json": "docs/data/kr_volatility.json",
    }
    html_sources = {
        "next_session_brief": ("docs/next_session_brief.html", False),
        "volatility_regime": ("docs/volatility_regime.html", False),
        "kr_volatility": ("docs/kr_volatility.html", False),
        "sector_rs": ("docs/sector_rs.html", True),
        "derivatives_calendar": ("docs/derivatives_calendar.html", False),
    }

    ctx: dict[str, Any] = {
        "report_date_kst": datetime.now(KST).strftime("%Y-%m-%d"),
        "generated_at_kst": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "json_data": {},
        "html_widgets": {},
        "recent_news": collect_recent_macro_news(),
    }

    for key, path_str in json_sources.items():
        data = load_json_snapshot(path_str)
        if data is not None:
            ctx["json_data"][key] = data

    for key, (path_str, is_sector) in html_sources.items():
        w = extract_html_widget(path_str, is_sector=is_sector, keep_visible_if_embedded=False)
        if w:
            ctx["html_widgets"][key] = w

    embedded_cnt = sum(1 for v in ctx["html_widgets"].values() if "embedded_data" in v)
    print(
        f"[COLLECT] JSON {len(ctx['json_data'])}종 | HTML 위젯 {len(ctx['html_widgets'])}종 (내장 RAW {embedded_cnt}종) 로드 완료"
    )
    return ctx


# ---------------------------------------------------------------------------
# 3. 가용 Gemini 모델 전 계층 탐색 (Flash -> Pro -> Flash-Lite) & 순수 JSON 호출
# ---------------------------------------------------------------------------
def discover_gemini_models() -> list[str]:
    preferred: list[str] = []
    if GEMINI_MODEL_OVERRIDE:
        preferred.append(GEMINI_MODEL_OVERRIDE)

    flash_bucket: list[tuple[tuple[float, int], str]] = []
    pro_bucket: list[tuple[tuple[float, int], str]] = []
    lite_bucket: list[tuple[tuple[float, int], str]] = []

    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}&pageSize=100"
        res = requests.get(url, timeout=15)
        res.raise_for_status()
        models = res.json().get("models", [])

        skip_words = (
            "embedding", "imagen", "veo", "tts", "audio", "image",
            "robotics", "computer-use", "deep-research", "aqa", "vision", "live",
        )
        for m in models:
            if "generateContent" not in (m.get("supportedGenerationMethods") or []):
                continue
            name = (m.get("name") or "").replace("models/", "").strip()
            low = name.lower()
            if not low.startswith("gemini-") or any(w in low for w in skip_words):
                continue

            ver_m = re.search(r"gemini-(\d+(?:\.\d+)?)", low)
            ver = float(ver_m.group(1)) if ver_m else 0.0
            stable = 0 if any(t in low for t in ("exp", "preview", "latest")) else 1

            if "lite" in low:
                lite_bucket.append(((ver, stable), name))
            elif "flash" in low:
                flash_bucket.append(((ver, stable), name))
            elif "pro" in low:
                pro_bucket.append(((ver, stable), name))

        flash_bucket.sort(key=lambda x: x[0], reverse=True)
        pro_bucket.sort(key=lambda x: x[0], reverse=True)
        lite_bucket.sort(key=lambda x: x[0], reverse=True)

        for _, name in flash_bucket[:3] + pro_bucket[:2] + lite_bucket[:4]:
            if name not in preferred:
                preferred.append(name)
        print(f"[GEMINI] 탐색된 계층별 후보 모델: {preferred}")
    except Exception as e:
        print(f"[WARN] 모델 목록 탐색 실패({e}) — 기본 폴백 사용")

    for fb in ("gemini-3.8-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.0-flash-lite"):
        if fb not in preferred:
            preferred.append(fb)
    return preferred[:10]


SYSTEM_INSTRUCTION = """당신은 글로벌 자산운용사 매크로 리서치 데스크의 수석 애널리스트입니다.
사용자의 개인 매크로 대시보드(macro-dashboard) 최신 정량 데이터(1D/5D/20D/60D 변화폭 포함)와 최근 72시간 실제 미국·한국 매크로 뉴스(recent_news)를 결합해,
매일 아침 3분 만에 "무엇이 얼마나 변했고, 왜 변했으며, 내 포트폴리오에 어떤 의미인가"를 명쾌하게 이해할 수 있는 '1장 심층 데일리 매크로 리포트'를 한국어로 작성합니다.

[절대 작성 규칙]
1. 단순 나열 금지: "~는 X를 기록했습니다" 같은 단답 문장을 쓰지 마세요. 모든 항목은 **최신 수치·변화폭 → 변화의 구체적 원인(지표 분해·뉴스 촉매·지표 간 인과) → 시장/자산군 파급 의미** 순서로 2~3문장 분량으로 밀도 있게 서술하세요.
2. 금지 표기(매우 중요): 문장 끝에 "(2문장)", "(3문장)", "(1~2문장)" 같은 분량 메모를 절대 붙이지 마세요. 또한 JSON 키 이름(`satellite_stance`, `cyc_def_spread`, `quadrant`, `guardrail` 등)을 본문에 그대로 쓰지 말고 자연스러운 한국어 용어로 풀어 쓰세요.
3. 수치 정확성 엄수: 제공된 JSON/HTML 데이터에 실제로 존재하는 수치·날짜·티커만 인용하세요. 없는 숫자는 절대 추측하지 마세요.
4. 필수 원인 해부 포인트 5가지:
   - [금리·커브 원인] 명목 10Y = 실질금리(TIPS) + 기대물가(BEI)로 분해해 금리 움직임이 긴축/실질금리 요인인지 물가 기대 요인인지 명시하고, 수익률 곡선(Bull/Bear 스팁·플랫) 변화의 원인을 설명하세요.
   - [지표 엇갈림 해부] 예) NFP 급감 vs 실업률 하락 vs ISM 호조처럼 지표가 충돌할 때 왜 괴리가 생겼는지, 그리고 FedWatch가 어느 쪽을 더 반영하고 있는지 해설하세요.
   - [환율 탈동조화 원인] DXY와 USD/KRW의 변화폭 및 20일 상관계수를 바탕으로 글로벌 달러 요인 vs 한국 고유 요인(경상수지·외환당국·한은 금리·외국인 수급·최근 뉴스)을 구분해 설명하세요.
   - [변동성·섹터 실제 수치 인용] 미국 변동성(VIX/VIX3M·VRP·SKEW·5년 백분위), 국내 변동성(VKOSPI·KR VRP·KR-US RV20 격차), 섹터 상대강도(3M·6M 강세 TOP 3 / 약세 BOTTOM 3 실제 티커와 초과수익·경기민감 대비 방어 스프레드)를 직접 인용해 자금 흐름의 이유를 설명하세요.
   - [최근 뉴스 연결] recent_news에 관련 뉴스가 있다면 변화의 배경 촉매로 자연스럽게 연결하세요.
5. 포트폴리오 맞춤 연결:
   - 코어 퀀트: TAA v2.2 + Macro v1.1 + DBMF/CTA (월말 1회 기계적 리밸런싱 → 일간 뉴스로 임의 매매 금지 원칙 유지, 환노출 원화 계좌의 환율 효과도 짚어줌).
   - 위성 개별주: SEC Innovation · KR SmallMid 등 → 거시 가드레일과 변동성 상태에 따른 진입 강도(정상 100% / 분할 50% / 신규 보류 0%)와 구체적 임계치 제시.
6. 출력 형식: 순수 JSON 객체 1개만 출력하세요.
"""


def build_user_prompt(ctx: dict[str, Any]) -> str:
    payload_str = json.dumps(ctx, ensure_ascii=False)
    if len(payload_str) > 42000:
        payload_str = payload_str[:42000] + " ...(truncated)"

    return f"""오늘({ctx['report_date_kst']}) 최신 macro-dashboard 스냅샷 데이터와 최근 72시간 매크로 뉴스(recent_news)입니다.
아래 JSON 스키마에 맞춰 모든 항목을 '변화 → 원인 → 시장/포트폴리오 의미' 흐름으로 깊이 있게 작성해 주세요.
(주의: 본문에 "(2문장)", "(3문장)" 같은 분량 표시나 영문 코드 변수명을 절대 적지 마세요.)

[출력 JSON 스키마]
{{
  "headline": "오늘 거시 시장의 핵심 원인과 국면을 담은 30자 이내 제목 (날짜 제외)",
  "quadrant": "골디락스 | 리플레이션 | 스태그플레이션 | 침체 | 혼조/전환 중 정확히 1개",
  "guardrail": "정상 | 경계 | 위기 중 정확히 1개",
  "us_score": 0~100 정수 또는 null,
  "kr_score": 0~100 정수 또는 null,
  "satellite_stance": "정상 (100%) | 분할 (50%) | 신규 보류 (0%) 중 정확히 1개",
  "keywords": "핵심 키워드 3개 (예: 베어 플래트닝 · 원화 탈동조화 · VKOSPI 41 경계)",
  "story_3lines": [
    "[원인 · 거시 촉매] 오늘 시장을 움직인 가장 결정적인 거시·지표·뉴스 원인",
    "[반응 · 금리/유동성/환율] 그 원인이 국채 커브·실질금리·유동성·달러/원화에 반영된 경로",
    "[위험도 · 수급/대응] 변동성·섹터 수급 경보기 상태와 오늘의 전체 톤"
  ],
  "sec0_key_drivers": [
    "[핵심 변화 1 · 원인 해부] 가장 두드러진 변화의 수치·변화폭과 배경 원인 심층 해설",
    "[핵심 변화 2 · 원인 해부] 두 번째 핵심 변화의 수치·변화폭과 배경 원인 심층 해설",
    "[핵심 변화 3 · 원인 해부] 세 번째 핵심 변화의 수치·변화폭과 시장 의미 심층 해설"
  ],
  "sec1_macro": [
    "[4사분면 & 수익률 곡선 원인] 현재 거시 4사분면 위치·이동 배경과 수익률 곡선 변화폭 및 발생 원인",
    "[거시 트래커 & FedWatch 해석] 주요 지표 서프라이즈와 지표 간 엇갈림 원인, FedWatch 금리 경로 영향",
    "[금리 분해 & 유동성 배관] 명목 10Y = TIPS + BEI 분해로 본 금리 변화 원인 및 순유동성·SOFR-IORB·텀 프리미엄 점검",
    "[신용·시스템 스트레스] HY 스프레드·MOVE·NFCI·SPY-TLT 60일 상관계수 추이와 채권 방패 작동 여부"
  ],
  "sec2_fx_comm": [
    "[달러(DXY) & 원/달러(USD/KRW)] 최신값·변화폭과 20일 상관계수를 바탕으로 글로벌 달러 요인 vs 한국 고유 수급 요인 분해 해설",
    "[구리/금 비율 & WTI 유가] 최근 변화 방향과 배경 및 자산군 시사점"
  ],
  "sec3_vol_flow": [
    "[미국 옵션 변동성] VIX/VIX3M · VIX · VRP · SKEW 수치(5년 백분위 포함)와 조합 레짐의 원인·의미",
    "[국내 변동성 & 파생/수급] VKOSPI · KR VRP · KR-US RV20 격차 확대 배경 및 파생 만기·COT 점검",
    "[섹터 로테이션] 3M·6M 강세 TOP 3와 약세 BOTTOM 3 실제 티커·초과수익·경기민감 대 방어 스프레드로 본 자금 이동 원인"
  ],
  "sec4_portfolio": [
    "[코어 퀀트 (TAA + Macro + DBMF/CTA)] 현재 거시 국면이 코어 자산군과 환노출 원화 계좌에 미치는 영향 및 월말 기계적 리밸런싱 유지 근거",
    "[위성 개별주 진입 전략] 선택한 진입 강도의 정량 근거, 당장 피해야 할 행동 및 가드레일 임계치",
    "[핵심 이벤트 양방향 시나리오] 다가오는 가장 중요한 발표 1~2건이 예상치를 상회할 때 vs 하회할 때의 자산별 반응 시나리오"
  ],
  "upcoming_events": [
    "날짜(KST) · 지표/이벤트명 · 예상치 및 주목 포인트 (최대 5개)"
  ]
}}

[대시보드 최신 데이터 + 최근 72시간 매크로 뉴스]
{payload_str}
"""


def extract_json_object(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    if start == -1:
        raise ValueError("응답에서 JSON 시작('{')을 찾지 못했습니다.")
    decoder = json.JSONDecoder()
    obj, _ = decoder.raw_decode(text[start:])
    if not isinstance(obj, dict):
        raise ValueError("파싱된 JSON 최상위가 dict가 아닙니다.")
    return obj


def extract_response_text(data: dict[str, Any]) -> str:
    cand = (data.get("candidates") or [{}])[0]
    parts = (cand.get("content") or {}).get("parts") or []
    texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text") and not p.get("thought")]
    if not texts:
        texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")]
    return "\n".join(texts).strip()


def call_gemini(ctx: dict[str, Any]) -> dict[str, Any]:
    models_to_try = discover_gemini_models()
    prompt = build_user_prompt(ctx)
    last_err: Exception | None = None

    for model in models_to_try:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={GEMINI_API_KEY}"
        )
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "maxOutputTokens": 8192,
            },
        }
        try:
            res = requests.post(url, json=body, timeout=90)
            if res.status_code >= 400:
                snippet = res.text.replace("\n", " ")[:220]
                raise requests.HTTPError(f"HTTP {res.status_code}: {snippet}")

            data = res.json()
            raw_text = extract_response_text(data)
            parsed = extract_json_object(raw_text)
            parsed["_model_used"] = model
            print(f"[GEMINI] 심층 리포트 생성 완료 (model={model}, prompt_chars={len(prompt)})")
            return parsed
        except Exception as e:
            last_err = e
            print(f"[WARN] Gemini 호출 실패 ({model}): {e}")
            time.sleep(1.0)

    raise RuntimeError(f"모든 Gemini 모델 호출 실패: {last_err}")


# ---------------------------------------------------------------------------
# 4. 텍스트 정제 + 노션 DB 스키마 자동 구성 & 심층 1장 리포트 블록 빌드
# ---------------------------------------------------------------------------
def clean_text(text: Any) -> str:
    """모델이 실수로 남긴 (2문장)/(3문장)/(1~2문장), 마크다운 별표, 영문 코드 변수명을 깨끗하게 제거."""
    s = str(text or "").strip().replace("**", "")
    # (1문장), (2문장), (1~2문장), (2-3문장) 등 모든 분량 꼬리표 제거
    s = re.sub(r"\s*\(\s*\d+(?:\s*[~\-–]\s*\d+)?\s*문장\s*\)", "", s)
    # 본문에 노출된 내부 영문 키명 괄호 제거
    s = re.sub(
        r"\s*\(\s*(?:cyc_def_spread|satellite_stance|quadrant|guardrail|embedded_data|recent_news)\s*\)",
        "",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"[ \t]{2,}", " ", s).strip()
    return s


def ensure_report_db_schema() -> str:
    url = f"{NOTION_API}/databases/{DB_ID}"
    res = requests.get(url, headers=notion_headers(), timeout=20)
    res.raise_for_status()
    props = res.json().get("properties", {})

    title_key = next((k for k, v in props.items() if v.get("type") == "title"), None)
    if not title_key:
        raise RuntimeError("노션 DB에서 Title 속성을 찾지 못했습니다.")

    desired_cols: dict[str, Any] = {
        "날짜": {"date": {}},
        "거시 사분면": {
            "select": {
                "options": [
                    {"name": "골디락스", "color": "green"},
                    {"name": "리플레이션", "color": "blue"},
                    {"name": "스태그플레이션", "color": "orange"},
                    {"name": "침체", "color": "red"},
                    {"name": "혼조/전환", "color": "gray"},
                ]
            }
        },
        "가드레일": {
            "select": {
                "options": [
                    {"name": "정상", "color": "green"},
                    {"name": "경계", "color": "yellow"},
                    {"name": "위기", "color": "red"},
                ]
            }
        },
        "US 점수": {"number": {"format": "number"}},
        "KR 점수": {"number": {"format": "number"}},
        "위성 진입 강도": {
            "select": {
                "options": [
                    {"name": "정상 (100%)", "color": "green"},
                    {"name": "분할 (50%)", "color": "yellow"},
                    {"name": "신규 보류 (0%)", "color": "red"},
                ]
            }
        },
        "핵심 키워드": {"rich_text": {}},
        "업데이트": {"rich_text": {}},
    }

    patch_props: dict[str, Any] = {}
    final_title_key = title_key
    if title_key in ("이름", "Name"):
        patch_props[title_key] = {"name": "제목"}
        final_title_key = "제목"

    for col, spec in desired_cols.items():
        if col not in props:
            patch_props[col] = spec

    if patch_props:
        p_res = requests.patch(
            url, headers=notion_headers(), json={"properties": patch_props}, timeout=20
        )
        p_res.raise_for_status()
        print(f"[NOTION] DB 컬럼 자동 세팅 완료 ({len(patch_props)}개)")

    return final_title_key


def rt(text: str, bold: bool = False) -> list[dict[str, Any]]:
    s = str(text or "").strip()
    if not s:
        return [{"type": "text", "text": {"content": "-"}}]
    chunks = [s[i : i + 1800] for i in range(0, len(s), 1800)]
    out = []
    for c in chunks:
        obj: dict[str, Any] = {"type": "text", "text": {"content": c}}
        if bold:
            obj["annotations"] = {"bold": True}
        out.append(obj)
    return out


def heading2(text: str) -> dict[str, Any]:
    return {"object": "block", "type": "heading_2", "heading_2": {"rich_text": rt(text)}}


def bullet(text: str) -> dict[str, Any]:
    cleaned = clean_text(text)
    m = re.match(r"^(\[[^\]]+\]|[^:：]{2,32}[:：])\s*(.+)$", cleaned)
    if m:
        rich = rt(m.group(1) + " ", bold=True) + rt(m.group(2))
    else:
        rich = rt(cleaned)
    return {
        "object": "block",
        "type": "bulleted_list_item",
        "bulleted_list_item": {"rich_text": rich},
    }


def callout(text: str, emoji: str = "🧭", color: str = "gray_background") -> dict[str, Any]:
    return {
        "object": "block",
        "type": "callout",
        "callout": {
            "rich_text": rt(text),
            "icon": {"type": "emoji", "emoji": emoji},
            "color": color,
        },
    }


def build_report_blocks(report: dict[str, Any], ctx: dict[str, Any]) -> list[dict[str, Any]]:
    guard = report.get("guardrail", "경계")
    callout_color = (
        "green_background"
        if guard == "정상"
        else ("red_background" if guard == "위기" else "yellow_background")
    )

    story_lines = [clean_text(x) for x in (report.get("story_3lines") or []) if clean_text(x)]
    story_text = "\n".join(f"• {line}" for line in story_lines) or "요약 데이터 없음"

    us_s = report.get("us_score")
    kr_s = report.get("kr_score")
    score_line = (
        f"거시 사분면: {report.get('quadrant', '혼조/전환')}  |  "
        f"가드레일: {guard}  |  "
        f"US {us_s if us_s is not None else '-'}점 · KR {kr_s if kr_s is not None else '-'}점  |  "
        f"위성 진입: {report.get('satellite_stance', '분할 (50%)')}"
    )

    blocks: list[dict[str, Any]] = [
        callout(f"{score_line}\n\n{story_text}", emoji="🧭", color=callout_color),
        {"object": "block", "type": "divider", "divider": {}},
    ]

    key_drivers = report.get("sec0_key_drivers") or []
    if key_drivers:
        blocks.append(heading2("0. 오늘의 핵심 변화 & 원인 해부 (Why Did It Move?)"))
        for item in key_drivers:
            blocks.append(bullet(item))

    blocks.append(heading2("1. 거시 경제 위치 · 금리 분해 · 유동성 · 신용"))
    for item in report.get("sec1_macro") or ["데이터 없음"]:
        blocks.append(bullet(item))

    blocks.append(heading2("2. 환율 · 원자재 · 글로벌 자금 흐름"))
    for item in report.get("sec2_fx_comm") or ["데이터 없음"]:
        blocks.append(bullet(item))

    blocks.append(heading2("3. 변동성 · 파생 수급 · 섹터 로테이션"))
    for item in report.get("sec3_vol_flow") or ["데이터 없음"]:
        blocks.append(bullet(item))

    blocks.append(heading2("4. 포트폴리오 체크포인트 & 양방향 시나리오"))
    for item in report.get("sec4_portfolio") or ["데이터 없음"]:
        blocks.append(bullet(item))

    upcoming = report.get("upcoming_events") or []
    if upcoming:
        blocks.append(
            {
                "object": "block",
                "type": "heading_3",
                "heading_3": {"rich_text": rt("📅 향후 주요 일정 & 체크포인트")},
            }
        )
        for ev in upcoming[:5]:
            blocks.append(bullet(ev))

    news_list = ctx.get("recent_news") or []
    if news_list:
        blocks.append(
            {
                "object": "block",
                "type": "toggle",
                "toggle": {
                    "rich_text": rt(f"🗞️ 분석에 참고한 최근 72시간 매크로 뉴스 ({len(news_list)}건)", bold=True),
                    "children": [
                        bullet(f"[{n.get('source') or 'News'}] {n.get('title')}")
                        for n in news_list[:10]
                    ],
                },
            }
        )

    blocks.append({"object": "block", "type": "divider", "divider": {}})
    footer = (
        f"자동 생성: {ctx['generated_at_kst']} | 모델: {report.get('_model_used', '-')} (정량 변화폭 + RSS 뉴스 결합) | "
        "본 리포트는 macro-dashboard 정량 데이터 및 공개 뉴스 요약 참고 자료이며 최종 투자 판단과 책임은 본인에게 있습니다."
    )
    blocks.append(
        {
            "object": "block",
            "type": "paragraph",
            "paragraph": {"rich_text": rt(footer)},
        }
    )
    return blocks


def find_existing_today_page(today_str: str) -> str | None:
    url = f"{NOTION_API}/databases/{DB_ID}/query"
    payload = {
        "filter": {"property": "날짜", "date": {"equals": today_str}},
        "page_size": 1,
    }
    res = requests.post(url, headers=notion_headers(), json=payload, timeout=20)
    res.raise_for_status()
    results = res.json().get("results", [])
    return results[0]["id"] if results else None


def clear_page_blocks(page_id: str) -> None:
    url = f"{NOTION_API}/blocks/{page_id}/children?page_size=100"
    res = requests.get(url, headers=notion_headers(), timeout=20)
    res.raise_for_status()
    for blk in res.json().get("results", []):
        del_res = requests.delete(
            f"{NOTION_API}/blocks/{blk['id']}", headers=notion_headers(), timeout=15
        )
        if del_res.status_code not in (200, 404):
            del_res.raise_for_status()


def normalize_select(val: Any, allowed: list[str], default: str) -> str:
    s = str(val or "").strip()
    for opt in allowed:
        if s == opt or opt in s:
            return opt
    return default


def safe_number(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return round(float(val), 1)
    except (ValueError, TypeError):
        return None


def publish_to_notion(report: dict[str, Any], ctx: dict[str, Any]) -> None:
    title_col = ensure_report_db_schema()
    today_str = ctx["report_date_kst"]

    headline = clean_text(report.get("headline", "데일리 매크로 브리프"))
    page_title = f"{today_str} | {headline}"

    quad = normalize_select(
        report.get("quadrant"),
        ["골디락스", "리플레이션", "스태그플레이션", "침체", "혼조/전환"],
        "혼조/전환",
    )
    guard = normalize_select(report.get("guardrail"), ["정상", "경계", "위기"], "경계")
    stance = normalize_select(
        report.get("satellite_stance"),
        ["정상 (100%)", "분할 (50%)", "신규 보류 (0%)"],
        "분할 (50%)",
    )
    report["quadrant"] = quad
    report["guardrail"] = guard
    report["satellite_stance"] = stance

    props: dict[str, Any] = {
        title_col: {"title": [{"text": {"content": page_title[:200]}}]},
        "날짜": {"date": {"start": today_str}},
        "거시 사분면": {"select": {"name": quad}},
        "가드레일": {"select": {"name": guard}},
        "위성 진입 강도": {"select": {"name": stance}},
        "핵심 키워드": {"rich_text": rt(clean_text(report.get("keywords", ""))[:300])},
        "업데이트": {"rich_text": rt(ctx["generated_at_kst"])},
    }

    us_num = safe_number(report.get("us_score"))
    kr_num = safe_number(report.get("kr_score"))
    if us_num is not None:
        props["US 점수"] = {"number": us_num}
    if kr_num is not None:
        props["KR 점수"] = {"number": kr_num}

    blocks = build_report_blocks(report, ctx)
    existing_id = find_existing_today_page(today_str)

    if existing_id:
        res = requests.patch(
            f"{NOTION_API}/pages/{existing_id}",
            headers=notion_headers(),
            json={"properties": props},
            timeout=20,
        )
        res.raise_for_status()
        clear_page_blocks(existing_id)
        app_res = requests.patch(
            f"{NOTION_API}/blocks/{existing_id}/children",
            headers=notion_headers(),
            json={"children": blocks[:100]},
            timeout=20,
        )
        app_res.raise_for_status()
        print(f"[NOTION] 기존 당일 리포트 심층 버전으로 덮어쓰기 완료: {page_title}")
    else:
        res = requests.post(
            f"{NOTION_API}/pages",
            headers=notion_headers(),
            json={
                "parent": {"database_id": DB_ID},
                "icon": {"type": "emoji", "emoji": "📰"},
                "properties": props,
                "children": blocks[:100],
            },
            timeout=20,
        )
        res.raise_for_status()
        print(f"[NOTION] 신규 심층 데일리 리포트 생성 완료: {page_title}")


def main() -> None:
    if not GEMINI_API_KEY or not NOTION_TOKEN or not DB_ID:
        missing = [
            name
            for name, val in [
                ("GEMINI_API_KEY", GEMINI_API_KEY),
                ("NOTION_TOKEN", NOTION_TOKEN),
                ("NOTION_MACRO_REPORT_DB_ID", DB_ID),
            ]
            if not val
        ]
        print(f"[SKIP] 필수 시크릿 미설정({', '.join(missing)}) — 데일리 리포트 생성을 건너뜁니다.")
        return

    ctx = collect_dashboard_context()
    report = call_gemini(ctx)
    publish_to_notion(report, ctx)


if __name__ == "__main__":
    main()
