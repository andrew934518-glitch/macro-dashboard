"""
Macro Research Center Generator (Daily / Monthly / Quarterly / Yearly)
- macro-dashboard 최신 정량 데이터(1D/5D/20D/60D 변화폭) + 무료 Google News RSS 결합
- 직전 Daily 리포트 메모리로 어제 대비 실제 변화 중심 작성 (반복 재탕 방지)
- 월말/분기말/연말(및 익월 초 미생성 시) Monthly · Quarterly · Yearly 자동 생성
- docs/data/macro_reports_archive.json 영구 누적 + docs/macro_research_center.html 다크 4탭 뷰어 생성
"""

import calendar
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
ARCHIVE_PATH = Path("docs/data/macro_reports_archive.json")
HTML_OUT_PATH = Path("docs/macro_research_center.html")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL_OVERRIDE = os.getenv("GEMINI_MODEL", "").strip()
FORCE_ALL_PERIODS = os.getenv("FORCE_ALL_PERIODS", "0").strip() == "1"

# (선택) 기존 노션 DB 백업 유지용 — DB 삭제 시에도 오류 없이 자동 건너뜀
NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
NOTION_TOKEN = os.getenv("NOTION_TOKEN", "").strip()
RAW_DB_ID = os.getenv("NOTION_MACRO_REPORT_DB_ID", "").strip()


def normalize_notion_db_id(raw: str) -> str:
    text = raw.strip().split("?")[0]
    cleaned = text.replace("-", "")
    matches = re.findall(r"[0-9a-fA-F]{32}", cleaned)
    return matches[-1] if matches else raw.strip()


DB_ID = normalize_notion_db_id(RAW_DB_ID)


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

    for label, steps in (("1d", 1), ("5d", 5), ("20d", 20), ("60d", 60), ("250d", 250)):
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


def extract_html_widget(path_str: str, is_sector: bool = False, max_chars: int = 2200) -> dict[str, Any] | None:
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
        else:
            parser = VisibleTextExtractor()
            parser.feed(html_text)
            visible = re.sub(r"\s+", " ", " | ".join(parser.parts)).strip()
            if visible:
                result["visible_text"] = visible[:max_chars] + (" ..." if len(visible) > max_chars else "")

        return result if result else None
    except Exception as e:
        print(f"[WARN] HTML 위젯 파싱 실패 ({path_str}): {e}")
        return None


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
    print(f"[NEWS] 최근 매크로 뉴스 {len(news)}건 수집 완료 (무료 RSS)")
    return news


def collect_base_context(now_kst: datetime) -> dict[str, Any]:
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
        "report_date_kst": now_kst.strftime("%Y-%m-%d"),
        "weekday_kst": ["월", "화", "수", "목", "금", "토", "일"][now_kst.weekday()],
        "generated_at_kst": now_kst.strftime("%Y-%m-%d %H:%M KST"),
        "json_data": {},
        "html_widgets": {},
        "recent_news": collect_recent_macro_news(),
    }

    for key, path_str in json_sources.items():
        data = load_json_snapshot(path_str)
        if data is not None:
            ctx["json_data"][key] = data

    for key, (path_str, is_sector) in html_sources.items():
        w = extract_html_widget(path_str, is_sector=is_sector)
        if w:
            ctx["html_widgets"][key] = w

    print(
        f"[COLLECT] JSON {len(ctx['json_data'])}종 | HTML 위젯 {len(ctx['html_widgets'])}종 로드 완료"
    )
    return ctx


# ---------------------------------------------------------------------------
# 2. 아카이브 로드/저장 & 발행 주기 자동 판정 (Daily / Monthly / Quarterly / Yearly)
# ---------------------------------------------------------------------------
def load_archive() -> dict[str, Any]:
    if ARCHIVE_PATH.exists():
        try:
            data = json.loads(ARCHIVE_PATH.read_text(encoding="utf-8"))
            for k in ("daily", "monthly", "quarterly", "yearly"):
                data.setdefault(k, [])
            return data
        except Exception as e:
            print(f"[WARN] 기존 아카이브 파싱 실패({e}) — 새로 생성")
    return {"updated_kst": "", "daily": [], "monthly": [], "quarterly": [], "yearly": []}


def has_period_key(archive: dict[str, Any], period_type: str, period_key: str) -> bool:
    return any(item.get("period_key") == period_key for item in archive.get(period_type, []))


def upsert_archive(archive: dict[str, Any], period_type: str, item: dict[str, Any]) -> None:
    limits = {"daily": 60, "monthly": 24, "quarterly": 16, "yearly": 10}
    arr = [x for x in archive.get(period_type, []) if x.get("period_key") != item["period_key"]]
    arr.append(item)
    arr.sort(key=lambda x: x.get("period_key", ""), reverse=True)
    archive[period_type] = arr[: limits[period_type]]


def determine_due_tasks(now_kst: datetime, archive: dict[str, Any]) -> list[tuple[str, str, str]]:
    """오늘 발행해야 할 (period_type, period_key, period_label) 목록 결정."""
    y, m, d = now_kst.year, now_kst.month, now_kst.day
    last_day = calendar.monthrange(y, m)[1]
    q = (m - 1) // 3 + 1

    # 1) Daily는 매 실행마다 최신화
    today_key = now_kst.strftime("%Y-%m-%d")
    is_monday = now_kst.weekday() == 0
    daily_label = f"{today_key} (주간 프리뷰)" if is_monday else f"{today_key} ({['월','화','수','목','금','토','일'][now_kst.weekday()]})"
    tasks: list[tuple[str, str, str]] = [("daily", today_key, daily_label)]

    # 2) Monthly: 월말(마지막날) 또는 월초(1~3일, 직전월 미생성 시) 또는 아카이브가 비어있을 때
    if d == last_day or FORCE_ALL_PERIODS or not archive.get("monthly"):
        m_key, m_lbl = f"{y}-{m:02d}", f"{y}년 {m}월 월간 리포트"
        if FORCE_ALL_PERIODS or not has_period_key(archive, "monthly", m_key):
            tasks.append(("monthly", m_key, m_lbl))
    elif d <= 3:
        py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
        m_key, m_lbl = f"{py}-{pm:02d}", f"{py}년 {pm}월 월간 리포트"
        if not has_period_key(archive, "monthly", m_key):
            tasks.append(("monthly", m_key, m_lbl))

    # 3) Quarterly: 분기말(3·6·9·12월 마지막날) 또는 분기초(1·4·7·10월 1~3일) 또는 아카이브 비어있을 때
    if (m in (3, 6, 9, 12) and d == last_day) or FORCE_ALL_PERIODS or not archive.get("quarterly"):
        q_key, q_lbl = f"{y}-Q{q}", f"{y}년 {q}분기 리포트"
        if FORCE_ALL_PERIODS or not has_period_key(archive, "quarterly", q_key):
            tasks.append(("quarterly", q_key, q_lbl))
    elif m in (1, 4, 7, 10) and d <= 3:
        py, pq = (y - 1, 4) if q == 1 else (y, q - 1)
        q_key, q_lbl = f"{py}-Q{pq}", f"{py}년 {pq}분기 리포트"
        if not has_period_key(archive, "quarterly", q_key):
            tasks.append(("quarterly", q_key, q_lbl))

    # 4) Yearly: 12월 31일 또는 1월 1~5일(직전년 미생성 시) 또는 아카이브 비어있을 때
    if (m == 12 and d == 31) or FORCE_ALL_PERIODS or not archive.get("yearly"):
        y_key, y_lbl = f"{y}", f"{y}년 연간 매크로 백서"
        if FORCE_ALL_PERIODS or not has_period_key(archive, "yearly", y_key):
            tasks.append(("yearly", y_key, y_lbl))
    elif m == 1 and d <= 5:
        y_key, y_lbl = f"{y - 1}", f"{y - 1}년 연간 매크로 백서"
        if not has_period_key(archive, "yearly", y_key):
            tasks.append(("yearly", y_key, y_lbl))

    print(f"[TASKS] 이번 실행 발행 대상 ({len(tasks)}건): {[f'{t}:{k}' for t, k, _ in tasks]}")
    return tasks


# ---------------------------------------------------------------------------
# 3. Gemini 모델 자동 탐색 (속도 최적화 · 45초 타임아웃) & 주기별 맞춤 리포트 생성
# ---------------------------------------------------------------------------
def discover_gemini_models() -> list[str]:
    preferred: list[str] = []
    if GEMINI_MODEL_OVERRIDE:
        preferred.append(GEMINI_MODEL_OVERRIDE)

    flash_bucket: list[tuple[tuple[float, int], str]] = []
    lite_bucket: list[tuple[tuple[float, int], str]] = []

    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}&pageSize=100"
        res = requests.get(url, timeout=12)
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

        flash_bucket.sort(key=lambda x: x[0], reverse=True)
        lite_bucket.sort(key=lambda x: x[0], reverse=True)

        # 검증된 고속 Flash 상위 3개 + Lite 상위 2개로 압축해 불필요한 대기 시간 제거
        for _, name in flash_bucket[:3] + lite_bucket[:2]:
            if name not in preferred:
                preferred.append(name)
        print(f"[GEMINI] 고속 후보 모델: {preferred}")
    except Exception as e:
        print(f"[WARN] 모델 탐색 실패({e}) — 기본 폴백 사용")

    for fb in ("gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"):
        if fb not in preferred:
            preferred.append(fb)
    return preferred[:5]


SYSTEM_INSTRUCTION = """당신은 글로벌 자산운용사 매크로 리서치 데스크의 수석 애널리스트입니다.
사용자의 macro-dashboard 정량 데이터(1D/5D/20D/60D/250D 변화폭 포함)와 최근 뉴스를 바탕으로,
요청된 주기(Daily / Monthly / Quarterly / Yearly)의 역할에 정확히 맞는 1장 심층 매크로 리포트를 순수 한국어로 작성합니다.

[절대 준수 규칙]
1. 금융 논리 엄수:
   - 수익률 곡선의 20일 추세 라벨(예: 베어 플래트닝)과 당일 1일 스프레드 변화(예: +5bp 확대)가 반대일 때 절대 한 문장에 모순되게 합치지 말고 기간을 명확히 분리해 서술하세요.
   - 연준 순유동성(`WALCL − TGA − RRP`)에서 TGA·RRP의 현재 잔고 수준을 증감폭으로 혼동하지 마세요.
   - 사용자의 코어 계좌(한투 ISA + 메리츠 Super365)는 달러 환노출 구조입니다. 원/달러 하락(원화 강세)은 단기 원화 환산 환차손(역풍), 원/달러 상승(원화 약세)은 환차익(자연 완충)으로 정확히 서술하세요.
   - 구리/금·원유 등이 1일 ±5% 이상 비정상 급변동 시 실물 급변으로 단정하지 말고 선물 롤오버·저유동성 노이즈 가능성을 함께 언급하세요.
2. 자연스러운 한국어 & 금지 표기:
   - "국산 변동성"(→"국내 변동성"), "실효 변동성"(→"실현 변동성") 오역 금지, `traditional`/`defensive` 같은 영단어나 코드 변수명(`cyc_def_spread`, `satellite_stance`) 본문 노출 금지.
   - "(2문장)", "(3문장)" 같은 분량 꼬리표 절대 금지.
3. 수치 정확성: 제공된 데이터에 존재하는 수치·날짜·티커만 인용하세요.
4. 출력 형식: 순수 JSON 객체 1개만 출력하세요.
"""


PERIOD_GUIDES = {
    "daily": (
        "데일리 변동 브리프(Daily): 직전 리포트(previous_daily) 대비 지난 24시간(1D) 동안 실제로 달라진 수치·신규 뉴스·점수 변화를 최우선으로 해부하세요. "
        "어제와 동일한 정적 배경은 짧게 압축하고, 월요일이라면 지난주(5D) 결산과 이번 주 일정 프리뷰 중심으로 쓰세요.",
        "0. 어제 대비 달라진 점 & 핵심 원인 해부",
    ),
    "monthly": (
        "월간 리서치 리포트(Monthly): 1일 노이즈를 걷어내고 지난 1개월(20D) 동안의 거시 4사분면 이동 궤적, 금리(TIPS/BEI)·유동성·달러/원화·섹터의 월간 변화, "
        "그리고 **이번 달 코어 포트폴리오(TAA v2.2 + Macro v1.1 + DBMF/CTA) 월말 리밸런싱 시그널의 거시적 배경**을 명확히 해설하세요.",
        "0. 이달의 핵심 거시 흐름 & 월간 변곡점 (Monthly Review)",
    ),
    "quarterly": (
        "분기 전략 리포트(Quarterly): 지난 1분기(60D) 동안 거시 국면이 어떻게 전환되었는지 평가하고, "
        "**주식-채권 상관관계(`SPY-TLT`) 기반 채권 방패 유효성**, 분기 주도/소외 섹터(3M) 승자·패자, **다음 분기 핵심 리스크 Top 3와 위성 전략 리스크 예산 점검**에 초점을 맞추세요.",
        "0. 분기 거시 국면 전환 & 핵심 리스크 Top 3 (Quarterly Review)",
    ),
    "yearly": (
        "연간 매크로 백서(Yearly): 최근 1년(250D)의 거시 대흐름(연준 금리 경로·실질금리·유동성·달러·원화·변동성 구조 변화)과 연간 섹터(1Y)·자산군 승자/패자를 복기하고, "
        "**내년 연간 거시 기본/강세/약세 시나리오와 퀀트 포트폴리오(코어+위성) 연간 운용 핵심 변수**를 정리하세요.",
        "0. 연간 거시 결산 & 내년 핵심 변수 (Yearly Outlook)",
    ),
}


def build_prompt(
    ctx: dict[str, Any], period_type: str, period_key: str, period_label: str, prev_daily: dict[str, Any] | None
) -> str:
    guide_text, _ = PERIOD_GUIDES[period_type]
    prompt_ctx = dict(ctx)
    if period_type == "daily" and prev_daily:
        prompt_ctx["previous_daily"] = {
            "period_key": prev_daily.get("period_key"),
            "headline": prev_daily.get("headline"),
            "quadrant": prev_daily.get("quadrant"),
            "guardrail": prev_daily.get("guardrail"),
            "us_score": prev_daily.get("us_score"),
            "kr_score": prev_daily.get("kr_score"),
            "story_3lines": prev_daily.get("story_3lines"),
        }

    payload_str = json.dumps(prompt_ctx, ensure_ascii=False)
    if len(payload_str) > 40000:
        payload_str = payload_str[:40000] + " ...(truncated)"

    return f"""작성 대상: [{period_type.upper()}] {period_label} (기준일 {ctx['report_date_kst']})
{guide_text}

아래 JSON 스키마에 맞춰 각 항목을 '핵심 수치·변화폭 → 구체적 원인 → 시장/포트폴리오 의미' 순서로 2~3문장씩 밀도 있게 작성하세요.

[출력 JSON 스키마]
{{
  "headline": "이 주기 리포트의 핵심을 담은 32자 이내 자연스러운 한국어 제목 (날짜 제외)",
  "quadrant": "골디락스 | 리플레이션 | 스태그플레이션 | 침체 | 혼조/전환 중 정확히 1개",
  "guardrail": "정상 | 경계 | 위기 중 정확히 1개",
  "us_score": 0~100 정수 또는 null,
  "kr_score": 0~100 정수 또는 null,
  "satellite_stance": "정상 (100%) | 분할 (50%) | 신규 보류 (0%) 중 정확히 1개",
  "keywords": "핵심 키워드 3개 (점 · 으로 구분)",
  "story_3lines": [
    "[핵심 원인] 이 기간 시장을 지배한 가장 결정적인 거시·정책·지표 배경",
    "[시장 반응] 채권 커브·실질금리·유동성·달러/원화에 반영된 경로",
    "[위험도 & 톤] 변동성·섹터 수급 상태와 현재 대응 기조"
  ],
  "sec0_key_drivers": [
    "[핵심 포인트 1] 첫 번째 핵심 변화/이슈의 수치·변화폭과 원인 심층 해설",
    "[핵심 포인트 2] 두 번째 핵심 변화/이슈의 수치·변화폭과 원인 심층 해설",
    "[핵심 포인트 3] 세 번째 핵심 변화/이슈의 수치·변화폭과 시장 의미"
  ],
  "sec1_macro": [
    "[거시 4사분면 & 수익률 곡선] 4사분면 위치와 수익률 곡선의 추세(20D/60D) vs 단기 변화 구분 해설",
    "[거시 트래커 & FedWatch] 주요 지표 서프라이즈·엇갈림 원인과 FOMC 금리 경로 반영",
    "[금리 분해 & 유동성 배관] 명목 10Y = TIPS + BEI 분해 및 연준 순유동성(총자산·TGA·RRP 잔고와 증감 구분)·SOFR-IORB 점검",
    "[신용·시스템 스트레스] HY 스프레드·MOVE·NFCI·SPY-TLT 60일 상관과 전통적 채권 방패 작동 여부"
  ],
  "sec2_fx_comm": [
    "[달러(DXY) & 원/달러(USD/KRW)] 최신값·변화폭과 20일 상관계수로 본 글로벌 달러 vs 한국 고유 수급 분해",
    "[구리/금 비율 & WTI 유가] 변화 방향·배경 및 급변동 시 롤오버·저유동성 노이즈 점검"
  ],
  "sec3_vol_flow": [
    "[미국 옵션 변동성] VIX/VIX3M · VIX · VRP · SKEW 수치(5년 백분위)와 조합 레짐 해석",
    "[국내 변동성 & 파생/수급] VKOSPI · KR VRP · 한·미 20일 실현 변동성 격차 배경 및 파생 만기·COT 점검",
    "[섹터 로테이션] 3M/6M/1Y 강세 TOP 3와 약세 BOTTOM 3 실제 티커·초과수익·경기민감 대 방어주 스프레드 해석"
  ],
  "sec4_portfolio": [
    "[코어 퀀트 (TAA + Macro + DBMF/CTA)] 현재 거시 국면이 코어 자산군과 달러 환노출 원화 계좌(원/달러 하락=환차손, 상승=환차익)에 주는 의미 및 월말 기계적 리밸런싱 원칙",
    "[위성 개별주 전략] 선택한 진입 강도의 정량 근거, 피해야 할 행동 및 가드레일 임계치",
    "[핵심 시나리오] 다음 주요 발표·분기/연간 분기점에서의 강세(상회) vs 약세(하회) 양방향 시나리오"
  ],
  "upcoming_events": [
    "날짜(KST) · 지표/이벤트명 · 예상치 및 주목 포인트 (최대 5개)"
  ]
}}

[대시보드 최신 데이터 + 뉴스]
{payload_str}
"""


TERM_FIXES = [
    (r"국산\s*변동성", "국내 변동성"),
    (r"실효\s*변동성", "실현 변동성"),
    (r"\btraditional\b", "전통적"),
    (r"\bdefensive\b", "방어주"),
    (r"\bcyclical\b", "경기민감"),
]


def clean_text(text: Any) -> str:
    s = str(text or "").strip().replace("**", "")
    s = re.sub(r"\s*\(\s*\d+(?:\s*[~\-–]\s*\d+)?\s*문장\s*\)", "", s)
    s = re.sub(
        r"\s*\(\s*(?:cyc_def_spread|satellite_stance|quadrant|guardrail|embedded_data|recent_news|previous_daily)\s*\)",
        "",
        s,
        flags=re.IGNORECASE,
    )
    for pat, repl in TERM_FIXES:
        s = re.sub(pat, repl, s, flags=re.IGNORECASE)
    return re.sub(r"[ \t]{2,}", " ", s).strip()


def extract_json_object(raw_text: str) -> dict[str, Any]:
    text = re.sub(r"^```(?:json)?\s*", "", raw_text.strip())
    text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    if start == -1:
        raise ValueError("응답에서 JSON 시작('{')을 찾지 못했습니다.")
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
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


def generate_period_report(
    models: list[str],
    ctx: dict[str, Any],
    period_type: str,
    period_key: str,
    period_label: str,
    prev_daily: dict[str, Any] | None,
) -> dict[str, Any]:
    prompt = build_prompt(ctx, period_type, period_key, period_label, prev_daily)
    last_err: Exception | None = None

    for model in models:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={GEMINI_API_KEY}"
        )
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "maxOutputTokens": 6144,
            },
        }
        try:
            res = requests.post(url, json=body, timeout=45)
            if res.status_code >= 400:
                raise requests.HTTPError(f"HTTP {res.status_code}: {res.text.replace(chr(10), ' ')[:200]}")
            parsed = extract_json_object(extract_response_text(res.json()))

            _, sec0_title = PERIOD_GUIDES[period_type]
            item = {
                "period_type": period_type,
                "period_key": period_key,
                "period_label": period_label,
                "as_of": ctx["report_date_kst"],
                "generated_at_kst": ctx["generated_at_kst"],
                "model_used": model,
                "headline": clean_text(parsed.get("headline", period_label)),
                "quadrant": normalize_select(
                    parsed.get("quadrant"),
                    ["골디락스", "리플레이션", "스태그플레이션", "침체", "혼조/전환"],
                    "혼조/전환",
                ),
                "guardrail": normalize_select(parsed.get("guardrail"), ["정상", "경계", "위기"], "경계"),
                "us_score": safe_number(parsed.get("us_score")),
                "kr_score": safe_number(parsed.get("kr_score")),
                "satellite_stance": normalize_select(
                    parsed.get("satellite_stance"),
                    ["정상 (100%)", "분할 (50%)", "신규 보류 (0%)"],
                    "분할 (50%)",
                ),
                "keywords": clean_text(parsed.get("keywords", "")),
                "sec0_title": sec0_title,
                "story_3lines": [clean_text(x) for x in (parsed.get("story_3lines") or []) if clean_text(x)],
                "sec0_key_drivers": [clean_text(x) for x in (parsed.get("sec0_key_drivers") or []) if clean_text(x)],
                "sec1_macro": [clean_text(x) for x in (parsed.get("sec1_macro") or []) if clean_text(x)],
                "sec2_fx_comm": [clean_text(x) for x in (parsed.get("sec2_fx_comm") or []) if clean_text(x)],
                "sec3_vol_flow": [clean_text(x) for x in (parsed.get("sec3_vol_flow") or []) if clean_text(x)],
                "sec4_portfolio": [clean_text(x) for x in (parsed.get("sec4_portfolio") or []) if clean_text(x)],
                "upcoming_events": [clean_text(x) for x in (parsed.get("upcoming_events") or []) if clean_text(x)][:5],
                "news_refs": [
                    f"[{n.get('source') or 'News'}] {n.get('title')}"
                    for n in (ctx.get("recent_news") or [])[:8]
                ],
            }
            print(f"[GEMINI] {period_type.upper()}({period_key}) 생성 완료 (model={model})")
            return item
        except Exception as e:
            last_err = e
            print(f"[WARN] {period_type.upper()}({period_key}) 실패 ({model}): {e}")
            time.sleep(0.8)

    raise RuntimeError(f"{period_type}({period_key}) 생성 실패: {last_err}")


# ---------------------------------------------------------------------------
# 4. 다크 터미널 4탭 통합 리서치 뷰어 HTML 렌더링 (8·9번 대시보드 100% 통일 디자인)
# ---------------------------------------------------------------------------
HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Quant Macro Research Center</title>
<style>
  :root {
    color-scheme: dark;
    --bg: #191919;
    --card: #202020;
    --sub: #181818;
    --border: #2e2e2e;
    --border-sub: #292929;
    --text: #e6e6e6;
    --muted: #8b949e;
    --cyan: #38bdf8;
    --green: #3fb950;
    --amber: #e3b341;
    --red: #ff7b72;
    --purple: #a78bfa;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body {
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Pretendard", "Segoe UI", Roboto, "Noto Sans KR", sans-serif;
    padding: 10px;
    font-size: 12.5px;
    line-height: 1.55;
    scrollbar-width: thin;
    scrollbar-color: #333333 #191919;
  }
  ::-webkit-scrollbar { width: 6px; height: 6px; }
  ::-webkit-scrollbar-track { background: #191919; }
  ::-webkit-scrollbar-thumb { background: #333333; border-radius: 3px; }
  ::-webkit-scrollbar-thumb:hover { background: #484848; }

  .shell {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px 12px 16px;
  }
  .top-bar {
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 10px;
    padding-bottom: 11px;
    border-bottom: 1px solid #2b2b2b;
    margin-bottom: 11px;
  }
  .brand h2 {
    font-size: 14.5px;
    font-weight: 700;
    color: #f3f4f6;
    letter-spacing: -0.2px;
  }
  .brand .sub-meta {
    font-size: 11px;
    color: var(--muted);
    margin-top: 2px;
  }
  .controls {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
  }
  .tabs {
    display: inline-flex;
    background: #151515;
    border: 1px solid #303030;
    border-radius: 7px;
    padding: 2px;
    gap: 2px;
  }
  .tab-btn {
    background: transparent;
    color: #9ca3af;
    border: none;
    border-radius: 5px;
    padding: 4px 10px;
    font-size: 11.5px;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.15s ease;
  }
  .tab-btn:hover { color: #f3f4f6; }
  .tab-btn.active {
    background: #3b6ea5;
    color: #ffffff;
  }
  .tab-btn .cnt {
    font-size: 10px;
    opacity: 0.78;
    margin-left: 3px;
  }
  .period-select {
    background: #151515;
    color: #e6e6e6;
    border: 1px solid #353b42;
    border-radius: 6px;
    padding: 4px 9px;
    font-size: 11.5px;
    font-family: ui-monospace, Menlo, monospace;
    cursor: pointer;
    outline: none;
  }
  .period-select:focus { border-color: var(--cyan); }

  .headline-row {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 8px;
    margin-bottom: 10px;
  }
  .headline-text {
    font-size: 15.5px;
    font-weight: 700;
    color: #ffffff;
    letter-spacing: -0.2px;
  }
  .kw-chips {
    display: flex;
    flex-wrap: wrap;
    gap: 5px;
  }
  .kw-chip {
    background: #171c22;
    border: 1px solid #2b3440;
    color: #9ecbff;
    border-radius: 999px;
    padding: 2px 8px;
    font-size: 10.5px;
    font-weight: 600;
  }

  .kpi-row {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 8px;
    margin-bottom: 11px;
  }
  .kpi {
    background: var(--sub);
    border: 1px solid var(--border-sub);
    border-radius: 8px;
    padding: 8px 10px;
  }
  .kpi-lbl { font-size: 10.5px; color: var(--muted); margin-bottom: 3px; }
  .kpi-val {
    font-size: 14px;
    font-weight: 700;
    font-family: ui-monospace, Menlo, monospace;
  }
  .c-ok { color: var(--green); }
  .c-cyan { color: var(--cyan); }
  .c-warn { color: var(--amber); }
  .c-danger { color: var(--red); }
  .c-purple { color: var(--purple); }

  .story-box {
    background: #171a1f;
    border: 1px solid #2a313b;
    border-left: 3px solid var(--amber);
    border-radius: 8px;
    padding: 10px 13px;
    margin-bottom: 12px;
  }
  .story-box.ok { border-left-color: var(--green); }
  .story-box.warn { border-left-color: var(--amber); }
  .story-box.danger { border-left-color: var(--red); }
  .story-title {
    font-size: 11.5px;
    font-weight: 700;
    color: #f3f4f6;
    margin-bottom: 6px;
  }
  .story-list { list-style: none; display: flex; flex-direction: column; gap: 5px; }
  .story-list li { font-size: 12px; color: #d6dde6; }

  .sec-card {
    background: var(--sub);
    border: 1px solid var(--border-sub);
    border-radius: 8px;
    padding: 11px 13px;
    margin-bottom: 10px;
  }
  .sec-card h3 {
    font-size: 12.5px;
    font-weight: 700;
    color: #f3f4f6;
    padding-bottom: 7px;
    margin-bottom: 8px;
    border-bottom: 1px solid #262626;
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .sec-dot {
    display: inline-block;
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--cyan);
  }
  .grid-2 {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px;
    margin-bottom: 10px;
  }
  .grid-2 .sec-card { margin-bottom: 0; }

  .bullet-list {
    list-style: none;
    display: flex;
    flex-direction: column;
    gap: 7px;
  }
  .bullet-list li {
    position: relative;
    padding-left: 11px;
    font-size: 12px;
    color: #cfd6de;
    word-break: keep-all;
  }
  .bullet-list li::before {
    content: "•";
    position: absolute;
    left: 0;
    color: #6b7280;
    font-weight: 700;
  }
  .lead { color: #f3f4f6; font-weight: 700; }

  .sub-divider {
    height: 1px;
    background: #262626;
    margin: 10px 0 8px 0;
  }
  .sub-head {
    font-size: 11.5px;
    font-weight: 700;
    color: #9ecbff;
    margin-bottom: 6px;
  }

  details.news-toggle {
    background: #161616;
    border: 1px solid #282828;
    border-radius: 7px;
    padding: 7px 11px;
    margin-bottom: 10px;
  }
  details.news-toggle summary {
    cursor: pointer;
    font-size: 11.5px;
    font-weight: 600;
    color: #9ca3af;
    user-select: none;
  }
  details.news-toggle summary:hover { color: #e5e7eb; }
  details.news-toggle ul {
    margin-top: 7px;
    padding-top: 7px;
    border-top: 1px solid #252525;
  }

  .empty-box {
    background: var(--sub);
    border: 1px dashed #353535;
    border-radius: 8px;
    padding: 28px 16px;
    text-align: center;
    color: var(--muted);
    font-size: 12.5px;
  }
  .footer {
    display: flex;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 6px;
    padding-top: 8px;
    border-top: 1px solid #2a2a2a;
    font-size: 10.5px;
    color: #7d8590;
  }

  @media (max-width: 780px) {
    .kpi-row { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .grid-2 { grid-template-columns: 1fr; }
  }
</style>
</head>
<body>
  <div class="shell">
    <div class="top-bar">
      <div class="brand">
        <h2>Quant Macro Research Center (Daily · Monthly · Quarterly · Yearly)</h2>
        <div class="sub-meta" id="topMeta">로딩 중...</div>
      </div>
      <div class="controls">
        <div class="tabs" id="periodTabs">
          <button class="tab-btn active" data-type="daily">Daily<span class="cnt" id="cnt-daily"></span></button>
          <button class="tab-btn" data-type="monthly">Monthly<span class="cnt" id="cnt-monthly"></span></button>
          <button class="tab-btn" data-type="quarterly">Quarterly<span class="cnt" id="cnt-quarterly"></span></button>
          <button class="tab-btn" data-type="yearly">Yearly<span class="cnt" id="cnt-yearly"></span></button>
        </div>
        <select class="period-select" id="periodSelect" aria-label="리포트 기간 선택"></select>
      </div>
    </div>

    <div id="reportRoot"></div>

    <div class="footer">
      <span id="footerLeft"></span>
      <span>※ 본 리포트는 macro-dashboard 정량 데이터 및 공개 뉴스 요약 참고 자료이며 최종 투자 판단과 책임은 본인에게 있습니다.</span>
    </div>
  </div>

<script>
const ARCHIVE = __ARCHIVE_JSON__;
let curType = 'daily';
let curIdx = 0;

function esc(s) {
  return String(s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function fmtBullet(text) {
  const safe = esc(text);
  const m = safe.match(/^(\[[^\]]+\]|[^:：]{2,34}[:：])\s*(.+)$/);
  if (m) {
    return `<li><span class="lead">${m[1]}</span> ${m[2]}</li>`;
  }
  return `<li>${safe}</li>`;
}

function quadClass(q) {
  if (q === '골디락스') return 'c-ok';
  if (q === '리플레이션') return 'c-cyan';
  if (q === '스태그플레이션') return 'c-warn';
  if (q === '침체') return 'c-danger';
  return 'c-purple';
}

function guardClass(g) {
  if (g === '정상') return ['c-ok', 'ok'];
  if (g === '위기') return ['c-danger', 'danger'];
  return ['c-warn', 'warn'];
}

function stanceClass(s) {
  if (String(s).includes('100')) return 'c-ok';
  if (String(s).includes('0%')) return 'c-danger';
  return 'c-warn';
}

function updateCounts() {
  ['daily', 'monthly', 'quarterly', 'yearly'].forEach(t => {
    const n = (ARCHIVE[t] || []).length;
    const el = document.getElementById('cnt-' + t);
    if (el) el.textContent = n > 0 ? `(${n})` : '';
  });
}

function populateSelect() {
  const sel = document.getElementById('periodSelect');
  const list = ARCHIVE[curType] || [];
  if (!list.length) {
    sel.innerHTML = '<option value="0">발행 대기</option>';
    sel.disabled = true;
    return;
  }
  sel.disabled = false;
  sel.innerHTML = list.map((item, i) =>
    `<option value="${i}">${esc(item.period_label || item.period_key)}</option>`
  ).join('');
  sel.value = String(curIdx);
}

function renderReport() {
  const list = ARCHIVE[curType] || [];
  const root = document.getElementById('reportRoot');
  const meta = document.getElementById('topMeta');
  const fLeft = document.getElementById('footerLeft');

  if (!list.length) {
    meta.textContent = `최근 배치 갱신: ${ARCHIVE.updated_kst || '-'}`;
    fLeft.textContent = '아직 해당 주기의 발행 리포트가 없습니다.';
    root.innerHTML = `<div class="empty-box">선택한 주기(${curType.toUpperCase()})의 리포트가 아직 생성되지 않았습니다.<br/>다음 정기 배치(월말/분기말/연말) 시 자동 생성됩니다.</div>`;
    return;
  }

  const R = list[curIdx] || list[0];
  meta.textContent = `대상: ${R.period_label || R.period_key} | 기준일: ${R.as_of || '-'} | Updated: ${R.generated_at_kst || ARCHIVE.updated_kst || '-'}`;
  fLeft.textContent = `모델: ${R.model_used || '-'} | 자동 아카이브: Daily ${(ARCHIVE.daily||[]).length} · Monthly ${(ARCHIVE.monthly||[]).length} · Quarterly ${(ARCHIVE.quarterly||[]).length} · Yearly ${(ARCHIVE.yearly||[]).length}`;

  const [gTextCls, gBoxCls] = guardClass(R.guardrail);
  const kwArr = String(R.keywords || '').split(/[·,|]/).map(s => s.trim()).filter(Boolean).slice(0, 4);
  const usStr = (R.us_score !== null && R.us_score !== undefined) ? `${R.us_score}점` : '-';
  const krStr = (R.kr_score !== null && R.kr_score !== undefined) ? `${R.kr_score}점` : '-';

  const newsHtml = (R.news_refs && R.news_refs.length) ? `
    <details class="news-toggle">
      <summary>🗞️ 분석에 참고한 최근 매크로 뉴스 (${R.news_refs.length}건)</summary>
      <ul class="bullet-list">${R.news_refs.map(fmtBullet).join('')}</ul>
    </details>
  ` : '';

  const evHtml = (R.upcoming_events && R.upcoming_events.length) ? `
    <div class="sub-divider"></div>
    <div class="sub-head">📅 향후 주요 일정 & 체크포인트</div>
    <ul class="bullet-list">${R.upcoming_events.map(fmtBullet).join('')}</ul>
  ` : '';

  root.innerHTML = `
    <div class="headline-row">
      <div class="headline-text">${esc(R.period_key)} | ${esc(R.headline)}</div>
      <div class="kw-chips">${kwArr.map(k => `<span class="kw-chip">${esc(k)}</span>`).join('')}</div>
    </div>

    <div class="kpi-row">
      <div class="kpi">
        <div class="kpi-lbl">거시 4사분면 (성장 × 물가)</div>
        <div class="kpi-val ${quadClass(R.quadrant)}">${esc(R.quadrant || '혼조/전환')}</div>
      </div>
      <div class="kpi">
        <div class="kpi-lbl">시스템 가드레일</div>
        <div class="kpi-val ${gTextCls}">${esc(R.guardrail || '경계')}</div>
      </div>
      <div class="kpi">
        <div class="kpi-lbl">종합 브리프 점수 (US · KR)</div>
        <div class="kpi-val c-cyan">US ${usStr} <span style="color:#6b7280;font-weight:400;">/</span> KR ${krStr}</div>
      </div>
      <div class="kpi">
        <div class="kpi-lbl">위성 개별주 진입 강도</div>
        <div class="kpi-val ${stanceClass(R.satellite_stance)}">${esc(R.satellite_stance || '분할 (50%)')}</div>
      </div>
    </div>

    <div class="story-box ${gBoxCls}">
      <div class="story-title">🧭 핵심 3줄 스토리 (Executive Summary)</div>
      <ul class="story-list">${(R.story_3lines || []).map(fmtBullet).join('')}</ul>
    </div>

    <div class="sec-card">
      <h3><span class="sec-dot" style="background:#38bdf8;"></span>${esc(R.sec0_title || '0. 핵심 변화 & 원인 해부')}</h3>
      <ul class="bullet-list">${(R.sec0_key_drivers || []).map(fmtBullet).join('')}</ul>
    </div>

    <div class="grid-2">
      <div class="sec-card">
        <h3><span class="sec-dot" style="background:#3fb950;"></span>1. 거시 경제 위치 · 금리 분해 · 유동성 · 신용</h3>
        <ul class="bullet-list">${(R.sec1_macro || []).map(fmtBullet).join('')}</ul>
      </div>
      <div class="sec-card">
        <h3><span class="sec-dot" style="background:#e3b341;"></span>3. 변동성 · 파생 수급 · 섹터 로테이션</h3>
        <ul class="bullet-list">${(R.sec3_vol_flow || []).map(fmtBullet).join('')}</ul>
      </div>
      <div class="sec-card">
        <h3><span class="sec-dot" style="background:#a78bfa;"></span>2. 환율 · 원자재 · 글로벌 자금 흐름</h3>
        <ul class="bullet-list">${(R.sec2_fx_comm || []).map(fmtBullet).join('')}</ul>
        ${evHtml}
      </div>
      <div class="sec-card">
        <h3><span class="sec-dot" style="background:#ff7b72;"></span>4. 포트폴리오 체크포인트 & 양방향 시나리오</h3>
        <ul class="bullet-list">${(R.sec4_portfolio || []).map(fmtBullet).join('')}</ul>
      </div>
    </div>

    ${newsHtml}
  `;
}

document.querySelectorAll('.tab-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    curType = btn.dataset.type;
    curIdx = 0;
    populateSelect();
    renderReport();
  });
});

document.getElementById('periodSelect').addEventListener('change', (e) => {
  curIdx = Number(e.target.value) || 0;
  renderReport();
});

updateCounts();
populateSelect();
renderReport();
</script>
</body>
</html>
"""


def render_research_center_html(archive: dict[str, Any]) -> None:
    safe_json = json.dumps(archive, ensure_ascii=False).replace("</", "<\\/")
    html = HTML_TEMPLATE.replace("__ARCHIVE_JSON__", safe_json)
    HTML_OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    HTML_OUT_PATH.write_text(html, encoding="utf-8")
    print(f"[HTML] Generated {HTML_OUT_PATH} ({len(html):,} bytes)")


# ---------------------------------------------------------------------------
# 5. (선택) 기존 노션 DB 백업 (실패하거나 DB를 지워도 전체 워크플로우는 정상 통과)
# ---------------------------------------------------------------------------
def optional_backup_daily_to_notion(item: dict[str, Any]) -> None:
    if not NOTION_TOKEN or not DB_ID:
        return
    try:
        headers = {
            "Authorization": f"Bearer {NOTION_TOKEN}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        }
        today_str = item["as_of"]
        q_res = requests.post(
            f"{NOTION_API}/databases/{DB_ID}/query",
            headers=headers,
            json={"filter": {"property": "날짜", "date": {"equals": today_str}}, "page_size": 1},
            timeout=15,
        )
        if q_res.status_code != 200:
            print(f"[INFO] 노션 DB 백업 건너뜀 (HTTP {q_res.status_code})")
            return

        title_text = f"{today_str} | {item['headline']}"[:200]
        props: dict[str, Any] = {
            "제목": {"title": [{"text": {"content": title_text}}]},
            "날짜": {"date": {"start": today_str}},
            "거시 사분면": {"select": {"name": item["quadrant"]}},
            "가드레일": {"select": {"name": item["guardrail"]}},
            "위성 진입 강도": {"select": {"name": item["satellite_stance"]}},
            "핵심 키워드": {"rich_text": [{"type": "text", "text": {"content": item["keywords"][:300]}}]},
            "업데이트": {"rich_text": [{"type": "text", "text": {"content": item["generated_at_kst"]}}]},
        }
        if item["us_score"] is not None:
            props["US 점수"] = {"number": item["us_score"]}
        if item["kr_score"] is not None:
            props["KR 점수"] = {"number": item["kr_score"]}

        results = q_res.json().get("results", [])
        if results:
            requests.patch(
                f"{NOTION_API}/pages/{results[0]['id']}",
                headers=headers,
                json={"properties": props},
                timeout=15,
            )
            print(f"[NOTION] 기존 DB 요약 백업 갱신 완료 ({today_str})")
        else:
            requests.post(
                f"{NOTION_API}/pages",
                headers=headers,
                json={"parent": {"database_id": DB_ID}, "icon": {"type": "emoji", "emoji": "📰"}, "properties": props},
                timeout=15,
            )
            print(f"[NOTION] 기존 DB 요약 백업 추가 완료 ({today_str})")
    except Exception as e:
        print(f"[INFO] 노션 DB 선택 백업 건너뜀: {e}")


def main() -> None:
    if not GEMINI_API_KEY:
        print("[SKIP] GEMINI_API_KEY 미설정 — 리서치 센터 생성을 건너뜁니다.")
        return

    now_kst = datetime.now(KST)
    archive = load_archive()
    tasks = determine_due_tasks(now_kst, archive)
    ctx = collect_base_context(now_kst)
    models = discover_gemini_models()

    # 어제 이전 최신 Daily 리포트(반복 방지 메모리용)
    today_key = now_kst.strftime("%Y-%m-%d")
    prev_daily = next((x for x in archive.get("daily", []) if x.get("period_key") != today_key), None)

    generated_daily: dict[str, Any] | None = None
    for period_type, period_key, period_label in tasks:
        item = generate_period_report(models, ctx, period_type, period_key, period_label, prev_daily)
        upsert_archive(archive, period_type, item)
        if period_type == "daily":
            generated_daily = item

    archive["updated_kst"] = ctx["generated_at_kst"]
    ARCHIVE_PATH.parent.mkdir(parents=True, exist_ok=True)
    ARCHIVE_PATH.write_text(json.dumps(archive, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[ARCHIVE] Saved {ARCHIVE_PATH}")

    render_research_center_html(archive)

    if generated_daily:
        optional_backup_daily_to_notion(generated_daily)


if __name__ == "__main__":
    main()
