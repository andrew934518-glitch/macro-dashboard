"""
Daily 1-Page Institutional Macro Report Generator -> Notion (Quant Portfolio DB)
- macro-dashboard 최신 JSON + HTML 위젯 내장 JS(const RAW) 완전 추출
- 시계열 지표 1D / 5D / 20D / 60D 변화폭(Delta) 사전 계산
- 무료 Google News RSS(미국 거시·환율/원자재 + 한국 증시/환율) 72시간 뉴스 촉매 자동 수집
- 노션 DB에서 직전 발행 리포트를 자동 조회하여 '어제 대비 실제 변화(Delta)' 중심 작성 (반복 재탕 방지)
- 월요일 07:30 KST 자동 '주간 프리뷰(Weekly Preview)' 모드 전환 / 화~토 '데일리 변동 브리프' 모드
- 본인 API 키의 가용 모델(Flash -> Pro -> Flash-Lite) 자동 탐색 및 순수 JSON 안정 호출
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
        ('(Fed OR "Treasury yield" OR inflation OR payrolls OR "S&P 500") when:2d', "en-US", "US", "US:en", 5),
        ('(dollar DXY OR "WTI crude" OR "gold price" OR copper) when:2d', "en-US", "US", "US:en", 4),
        ('(코스피 OR "원달러 환율" OR 한국은행 OR "미국 국채금리" OR VKOSPI) when:2d', "ko", "KR", "KR:ko", 6),
    ]
    seen_titles = set()
    news: list[dict[str, str]] = []
    for q, hl, gl, ceid, lim in feeds:
        for row in fetch_google_news_rss(q, hl, gl, ceid, limit=lim):
            key = row["title"][:45].lower()
            if key not in seen_titles:
                seen_titles.add(key)
                news.append(row)
    print(f"[NEWS] 최근 48시간 매크로 뉴스 {len(news)}건 수집 완료 (무료 RSS)")
    return news


# ---------------------------------------------------------------------------
# 3. 노션 직전 리포트 자동 조회 (어제 대비 달라진 점 비교 & 재탕 방지용)
# ---------------------------------------------------------------------------
def _plain_from_prop(prop: dict[str, Any] | None) -> str:
    if not prop:
        return ""
    ptype = prop.get("type")
    if ptype in ("title", "rich_text"):
        return "".join(t.get("plain_text", "") for t in prop.get(ptype, [])).strip()
    if ptype == "select":
        return (prop.get("select") or {}).get("name", "")
    if ptype == "date":
        return (prop.get("date") or {}).get("start", "")
    if ptype == "number":
        v = prop.get("number")
        return "" if v is None else str(v)
    return ""


def fetch_previous_report_summary(today_str: str) -> dict[str, Any] | None:
    """노션 DB에서 오늘 이전 가장 최근 리포트 1건의 메타 + 핵심 요약을 조회."""
    try:
        url = f"{NOTION_API}/databases/{DB_ID}/query"
        payload = {
            "filter": {"property": "날짜", "date": {"before": today_str}},
            "sorts": [{"property": "날짜", "direction": "descending"}],
            "page_size": 1,
        }
        res = requests.post(url, headers=notion_headers(), json=payload, timeout=15)
        if res.status_code != 200:
            return None
        results = res.json().get("results", [])
        if not results:
            return None

        page = results[0]
        props = page.get("properties", {})
        title_val = ""
        for p in props.values():
            if p.get("type") == "title":
                title_val = _plain_from_prop(p)
                break

        # 상단 콜아웃과 핵심 변화 블록만 가볍게 추출 (최대 10개 블록)
        blk_res = requests.get(
            f"{NOTION_API}/blocks/{page['id']}/children?page_size=12",
            headers=notion_headers(),
            timeout=15,
        )
        excerpt_lines: list[str] = []
        if blk_res.status_code == 200:
            for b in blk_res.json().get("results", []):
                btype = b.get("type")
                if btype in ("callout", "bulleted_list_item", "heading_2"):
                    rt_arr = (b.get(btype) or {}).get("rich_text", [])
                    txt = "".join(t.get("plain_text", "") for t in rt_arr).strip()
                    if txt:
                        excerpt_lines.append(txt[:280])
                if len(excerpt_lines) >= 6:
                    break

        prev = {
            "date": _plain_from_prop(props.get("날짜")),
            "title": title_val,
            "quadrant": _plain_from_prop(props.get("거시 사분면")),
            "guardrail": _plain_from_prop(props.get("가드레일")),
            "us_score": _plain_from_prop(props.get("US 점수")),
            "kr_score": _plain_from_prop(props.get("KR 점수")),
            "satellite_stance": _plain_from_prop(props.get("위성 진입 강도")),
            "keywords": _plain_from_prop(props.get("핵심 키워드")),
            "excerpt": " / ".join(excerpt_lines)[:1300],
        }
        print(f"[MEMORY] 직전 리포트 로드 완료: {prev['date']} ({prev['title'][:40]})")
        return prev
    except Exception as e:
        print(f"[WARN] 직전 리포트 조회 건너뜀: {e}")
        return None


def collect_dashboard_context() -> dict[str, Any]:
    now_kst = datetime.now(KST)
    today_str = now_kst.strftime("%Y-%m-%d")
    is_monday = now_kst.weekday() == 0  # 월요일 아침: 주간 프리뷰 모드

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
        "report_date_kst": today_str,
        "weekday_kst": ["월", "화", "수", "목", "금", "토", "일"][now_kst.weekday()],
        "report_mode": "WEEKLY_PREVIEW" if is_monday else "DAILY_DELTA",
        "generated_at_kst": now_kst.strftime("%Y-%m-%d %H:%M KST"),
        "previous_report": fetch_previous_report_summary(today_str),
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
        f"[COLLECT] mode={ctx['report_mode']} | JSON {len(ctx['json_data'])}종 | "
        f"HTML 위젯 {len(ctx['html_widgets'])}종 (내장 RAW {embedded_cnt}종) 로드 완료"
    )
    return ctx


# ---------------------------------------------------------------------------
# 4. 가용 Gemini 모델 전 계층 탐색 (Flash -> Pro -> Flash-Lite) & 순수 JSON 호출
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
사용자의 개인 매크로 대시보드(macro-dashboard) 최신 정량 데이터(1D/5D/20D/60D 변화폭 포함)와 최근 48시간 실제 미국·한국 매크로 뉴스(recent_news), 그리고 직전 발행 리포트(previous_report)를 결합해
매일 아침 3분 만에 "어제 대비 무엇이 새로 변했고, 왜 변했으며, 내 포트폴리오에 어떤 의미인가"를 명쾌하게 이해할 수 있는 '1장 심층 매크로 리포트'를 한국어로 작성합니다.

[절대 준수 규칙 — 정확성 & 반복 방지]
1. 반복 재탕 방지 (가장 중요):
   - previous_report가 존재하면, 어제 이미 설명한 정적인 배경(예: 며칠 전 FOMC 의사록, 바뀌지 않은 4사분면 위치, 기존 발표치)을 길게 반복하지 말고 "기존 기조 유지" 수준으로 짧게 짚은 뒤, **어제 대비 실제로 달라진 1일 변화폭(chg_1d)과 오늘자 신규 뉴스·점수 변화**를 맨 앞(sec0_key_drivers)에 집중 배치하세요.
   - 만약 미국 휴장일 등으로 시장 종가가 직전 리포트와 거의 동일하다면, 억지로 어제 문장을 되풀이하지 말고 제목·요약에 "휴장·기조 유지" 성격을 밝히며 휴장 중 신규 뉴스와 다음 개장일 핵심 체크포인트에 집중하세요.
   - report_mode가 WEEKLY_PREVIEW(월요일 아침)인 경우, 토요일 마감치 단순 재탕 대신 지난 1주(5D) 누적 변화 결산 + 이번 주 핵심 일정 및 양방향 시나리오 중심으로 작성하세요.
2. 금융 논리 엄수 (오류 절대 금지):
   - [수익률 곡선] 20일 추세 라벨(예: 베어 플래트닝)과 1일 스프레드 변화(예: +5bp 확대)가 반대 방향일 때 한 문장에 모순되게 합치지 마세요. 반드시 "20일 추세는 베어 플래트닝이나, 당일은 단기 되돌림으로 스프레드가 5bp 확대"처럼 기간을 명확히 분리해 서술하세요.
   - [연준 순유동성 분해] `순유동성 = 연준 총자산(WALCL) − 재무부 일반계정(TGA) − 역레포(RRP)`입니다. TGA나 RRP의 **현재 잔고 수준(예: 0.73조 달러)**을 '감소폭/증가폭'으로 절대 혼동해 쓰지 마세요. 증감은 오직 변화량(chg)이 주어졌을 때만 쓰세요.
   - [환노출 계좌 손익 방향] 사용자의 한투 ISA·미국 직투 코어 계좌는 **달러 환노출(USD)** 구조입니다. 따라서 **원/달러 환율 하락(원화 강세)은 원화 환산 수익률에 단기 환차손(역풍)**으로, **원/달러 상승(원화 약세)은 환차익(위기 시 자연 완충)**으로 작용합니다. 방향을 반대로 쓰지 마세요.
   - [이상치·노이즈 경계] 구리/금 비율·원유·환율 등이 하루 ±5% 이상 비정상적으로 급변동한 경우(특히 연말·연휴·만기 전후), 실물 펀더멘털 급변으로 단정하지 말고 **선물 롤오버 또는 저유동성 데이터 노이즈 가능성**을 반드시 함께 언급하세요.
3. 자연스러운 한국어 & 금지 표기:
   - "국산 변동성"(→ "국내 변동성"), "실효 변동성"(→ "실현 변동성") 같은 오역을 쓰지 말고, 본문에 `traditional`, `defensive` 같은 영단어나 `satellite_stance`, `cyc_def_spread` 같은 코드 변수명을 섞지 마세요.
   - 문장 끝에 "(2문장)", "(3문장)" 같은 분량 메모를 절대 붙이지 마세요.
4. 서술 밀도: 단순 수치 나열 금지. 모든 항목은 **최신 수치·변화폭 → 변화의 구체적 원인(지표 분해·뉴스·수급) → 시장/포트폴리오 의미**가 자연스럽게 이어지게 2~3문장으로 서술하세요.
5. 출력 형식: 순수 JSON 객체 1개만 출력하세요.
"""


def build_user_prompt(ctx: dict[str, Any]) -> str:
    payload_str = json.dumps(ctx, ensure_ascii=False)
    if len(payload_str) > 42000:
        payload_str = payload_str[:42000] + " ...(truncated)"

    is_weekly = ctx.get("report_mode") == "WEEKLY_PREVIEW"
    mode_instruction = (
        "오늘은 월요일 아침(WEEKLY_PREVIEW 모드)입니다. 토요일 리포트의 반복 대신, 지난주(5D) 핵심 변화 결산과 이번 주 예정된 지표·이벤트 시나리오에 초점을 맞추세요. headline 앞에 '[주간 프리뷰] '를 붙이세요."
        if is_weekly
        else "오늘은 데일리 변동 브리프(DAILY_DELTA 모드)입니다. previous_report가 있다면 어제 대비 실제로 새로 변한 지표(1D 변화)·신규 뉴스·점수/가드레일 변화를 최우선으로 다루고, 어제와 동일한 배경은 짧게 압축해 중복 피로도를 없애세요."
    )

    return f"""오늘({ctx['report_date_kst']}, {ctx['weekday_kst']}요일) 최신 macro-dashboard 스냅샷 데이터, 직전 리포트 요약(previous_report), 최근 48시간 뉴스(recent_news)입니다.
{mode_instruction}

아래 JSON 스키마에 맞춰 순수 한국어로 깊이 있게 작성하세요.

[출력 JSON 스키마]
{{
  "headline": "오늘의 핵심 변화 또는 주간 포인트를 담은 32자 이내 자연스러운 한국어 제목 (날짜 제외)",
  "quadrant": "골디락스 | 리플레이션 | 스태그플레이션 | 침체 | 혼조/전환 중 정확히 1개",
  "guardrail": "정상 | 경계 | 위기 중 정확히 1개",
  "us_score": 0~100 정수 또는 null,
  "kr_score": 0~100 정수 또는 null,
  "satellite_stance": "정상 (100%) | 분할 (50%) | 신규 보류 (0%) 중 정확히 1개",
  "keywords": "핵심 키워드 3개 (예: 어제 대비 변화 · 핵심 촉매 · 경계 지표)",
  "story_3lines": [
    "[어제 대비 핵심 변화 · 촉매] 지난 24시간(또는 주간) 가장 새로워진 변화와 배경 원인 (변동 미미 시 기조 유지·신규 뉴스 명시)",
    "[금리·유동성·환율 반응] 그 변화가 국채 커브·실질금리·유동성·달러/원화에 반영된 경로",
    "[위험도 · 오늘의 톤] 변동성·섹터 수급 경보기 상태와 오늘의 전체 대응 기조"
  ],
  "sec0_key_drivers": [
    "[어제 대비 변화 1 · 원인 해부] 가장 눈에 띄는 신규 변화(또는 핵심 이슈)의 수치·변화폭과 발생 원인 심층 해설",
    "[어제 대비 변화 2 · 원인 해부] 두 번째 핵심 변화의 수치·변화폭과 배경 원인 심층 해설",
    "[어제 대비 변화 3 · 원인 해부] 세 번째 핵심 변화(또는 신규 뉴스·수급 변화)와 시장 의미 심층 해설"
  ],
  "sec1_macro": [
    "[거시 4사분면 & 수익률 곡선] 4사분면 위치와 커브의 20일 추세 라벨 vs 1일 스프레드 변화를 기간별로 구분해 원인 설명",
    "[거시 트래커 & FedWatch] 주요 지표 서프라이즈 및 엇갈림 해석과 차기 FOMC 금리 확률 변화",
    "[금리 분해 & 유동성 배관] 명목 10Y = TIPS + BEI 분해 해석 및 연준 순유동성(총자산·TGA·RRP 현재 잔고와 4주 증감 명확 구분)·SOFR-IORB 점검",
    "[신용·시스템 스트레스] HY 스프레드·MOVE·NFCI·SPY-TLT 60일 상관계수 추이와 전통적 채권 방패 작동 여부"
  ],
  "sec2_fx_comm": [
    "[달러(DXY) & 원/달러(USD/KRW)] 최신값·변화폭과 20일 상관계수로 본 글로벌 달러 요인 vs 한국 고유 수급 요인 분해 해설",
    "[구리/금 비율 & WTI 유가] 최근 변화 방향과 배경 (1일 ±5% 이상 급변동 시 롤오버·저유동성 노이즈 가능성 병기)"
  ],
  "sec3_vol_flow": [
    "[미국 옵션 변동성] VIX/VIX3M · VIX · VRP · SKEW 수치(5년 백분위 포함)와 조합 레짐의 원인·의미",
    "[국내 변동성 & 파생/수급] VKOSPI · KR VRP · 한·미 20일 실현 변동성 격차 배경 및 파생 만기·COT 점검",
    "[섹터 로테이션] 3M·6M 강세 TOP 3와 약세 BOTTOM 3 실제 티커·초과수익·경기민감 대 방어주 스프레드로 본 자금 이동 원인"
  ],
  "sec4_portfolio": [
    "[코어 퀀트 (TAA + Macro + DBMF/CTA)] 현재 거시 국면이 코어 자산군과 달러 환노출 원화 계좌(원/달러 하락 시 단기 환차손, 상승 시 환차익)에 미치는 영향 및 월말 기계적 리밸런싱 유지 근거",
    "[위성 개별주 진입 전략] 선택한 진입 강도의 정량 근거, 당장 피해야 할 행동 및 가드레일 임계치",
    "[핵심 이벤트 양방향 시나리오] 다가오는 가장 중요한 발표 1~2건이 예상치를 상회할 때 vs 하회할 때의 자산별 반응 시나리오"
  ],
  "upcoming_events": [
    "날짜(KST) · 지표/이벤트명 · 예상치 및 주목 포인트 (최대 5개)"
  ]
}}

[대시보드 최신 데이터 + 직전 리포트 + 최근 48시간 뉴스]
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
# 5. 텍스트 정제 + 노션 DB 스키마 자동 구성 & 심층 1장 리포트 블록 빌드
# ---------------------------------------------------------------------------
TERM_FIXES = [
    (r"국산\s*변동성", "국내 변동성"),
    (r"실효\s*변동성", "실현 변동성"),
    (r"\btraditional\b", "전통적"),
    (r"\bdefensive\b", "방어주"),
    (r"\bcyclical\b", "경기민감"),
]


def clean_text(text: Any) -> str:
    s = str(text or "").strip().replace("**", "")
    # (2문장), (2~3문장) 등 분량 꼬리표 제거
    s = re.sub(r"\s*\(\s*\d+(?:\s*[~\-–]\s*\d+)?\s*문장\s*\)", "", s)
    # 내부 코드 변수명 괄호 제거
    s = re.sub(
        r"\s*\(\s*(?:cyc_def_spread|satellite_stance|quadrant|guardrail|embedded_data|recent_news|previous_report)\s*\)",
        "",
        s,
        flags=re.IGNORECASE,
    )
    # 어색한 오역·영단어 혼용 자동 교정
    for pat, repl in TERM_FIXES:
        s = re.sub(pat, repl, s, flags=re.IGNORECASE)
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
    mode_badge = "주간 프리뷰" if ctx.get("report_mode") == "WEEKLY_PREVIEW" else "데일리 변동 브리프"
    score_line = (
        f"[{mode_badge}] 거시 사분면: {report.get('quadrant', '혼조/전환')}  |  "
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
        sec0_title = (
            "0. 지난주 핵심 변화 & 이번 주 관전 포인트"
            if ctx.get("report_mode") == "WEEKLY_PREVIEW"
            else "0. 어제 대비 달라진 점 & 핵심 원인 해부 (What Changed?)"
        )
        blocks.append(heading2(sec0_title))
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
                    "rich_text": rt(f"🗞️ 분석에 참고한 최근 48시간 매크로 뉴스 ({len(news_list)}건)", bold=True),
                    "children": [
                        bullet(f"[{n.get('source') or 'News'}] {n.get('title')}")
                        for n in news_list[:10]
                    ],
                },
            }
        )

    blocks.append({"object": "block", "type": "divider", "divider": {}})
    prev_tag = (
        f"직전 리포트({ctx['previous_report']['date']}) 대비 분석"
        if ctx.get("previous_report")
        else "최초 기준일 스냅샷"
    )
    footer = (
        f"자동 생성: {ctx['generated_at_kst']} | 모델: {report.get('_model_used', '-')} ({prev_tag} + RSS 뉴스) | "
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
        print(f"[NOTION] 기존 당일 리포트 덮어쓰기 완료: {page_title}")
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
        print(f"[NOTION] 신규 데일리 리포트 생성 완료: {page_title}")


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
