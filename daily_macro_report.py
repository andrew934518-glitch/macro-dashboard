"""
Macro Research Center Generator -> Single Notion DB (Daily / Monthly / Quarterly / Yearly)
- macro-dashboard 최신 정량 데이터(1D/5D/20D/60D/250D 변화폭) + 무료 Google News RSS 결합
- 직전 Daily 리포트 메모리로 어제 대비 실제 변화 중심 작성 (반복 재탕 방지)
- 노션 DB 1개에 '주기' (Daily / Monthly / Quarterly / Yearly) + '기간키' 기준으로 자동 Upsert
- docs/data/macro_reports_archive.json 영구 누적 병행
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

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL_OVERRIDE = os.getenv("GEMINI_MODEL", "").strip()
FORCE_ALL_PERIODS = os.getenv("FORCE_ALL_PERIODS", "0").strip() == "1"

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
    print(f"[NEWS] 최근 매크로 뉴스 {len(news)}건 수집 완료")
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
    return ctx


# ---------------------------------------------------------------------------
# 2. 아카이브 & 주기 결정 (Daily / Monthly / Quarterly / Yearly)
# ---------------------------------------------------------------------------
PERIOD_META = {
    "daily": ("Daily", "0. 어제 대비 달라진 점 & 핵심 원인 해부"),
    "monthly": ("Monthly", "0. 이달의 핵심 거시 흐름 & 월간 변곡점 (Monthly Review)"),
    "quarterly": ("Quarterly", "0. 분기 거시 국면 전환 & 핵심 리스크 Top 3 (Quarterly Review)"),
    "yearly": ("Yearly", "0. 연간 거시 결산 & 내년 핵심 변수 (Yearly Outlook)"),
}


def load_archive() -> dict[str, Any]:
    if ARCHIVE_PATH.exists():
        try:
            data = json.loads(ARCHIVE_PATH.read_text(encoding="utf-8"))
            for k in ("daily", "monthly", "quarterly", "yearly"):
                data.setdefault(k, [])
            return data
        except Exception:
            pass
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
    y, m, d = now_kst.year, now_kst.month, now_kst.day
    last_day = calendar.monthrange(y, m)[1]
    q = (m - 1) // 3 + 1

    today_key = now_kst.strftime("%Y-%m-%d")
    is_monday = now_kst.weekday() == 0
    daily_label = f"{today_key} (주간 프리뷰)" if is_monday else f"{today_key} ({['월','화','수','목','금','토','일'][now_kst.weekday()]})"
    tasks: list[tuple[str, str, str]] = [("daily", today_key, daily_label)]

    if d == last_day or FORCE_ALL_PERIODS or not archive.get("monthly"):
        m_key = f"{y}-{m:02d}"
        if FORCE_ALL_PERIODS or not has_period_key(archive, "monthly", m_key):
            tasks.append(("monthly", m_key, f"{y}년 {m}월 월간 리포트"))
    elif d <= 3:
        py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
        m_key = f"{py}-{pm:02d}"
        if not has_period_key(archive, "monthly", m_key):
            tasks.append(("monthly", m_key, f"{py}년 {pm}월 월간 리포트"))

    if (m in (3, 6, 9, 12) and d == last_day) or FORCE_ALL_PERIODS or not archive.get("quarterly"):
        q_key = f"{y}-Q{q}"
        if FORCE_ALL_PERIODS or not has_period_key(archive, "quarterly", q_key):
            tasks.append(("quarterly", q_key, f"{y}년 {q}분기 리포트"))
    elif m in (1, 4, 7, 10) and d <= 3:
        py, pq = (y - 1, 4) if q == 1 else (y, q - 1)
        q_key = f"{py}-Q{pq}"
        if not has_period_key(archive, "quarterly", q_key):
            tasks.append(("quarterly", q_key, f"{py}년 {pq}분기 리포트"))

    if (m == 12 and d == 31) or FORCE_ALL_PERIODS or not archive.get("yearly"):
        y_key = f"{y}"
        if FORCE_ALL_PERIODS or not has_period_key(archive, "yearly", y_key):
            tasks.append(("yearly", y_key, f"{y}년 연간 매크로 백서"))
    elif m == 1 and d <= 5:
        y_key = f"{y - 1}"
        if not has_period_key(archive, "yearly", y_key):
            tasks.append(("yearly", y_key, f"{y - 1}년 연간 매크로 백서"))

    print(f"[TASKS] 발행 대상: {[f'{t}:{k}' for t, k, _ in tasks]}")
    return tasks


# ---------------------------------------------------------------------------
# 3. Gemini 모델 자동 탐색 & 리포트 생성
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
        skip_words = (
            "embedding", "imagen", "veo", "tts", "audio", "image",
            "robotics", "computer-use", "deep-research", "aqa", "vision", "live",
        )
        for m in res.json().get("models", []):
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
        for _, name in flash_bucket[:3] + lite_bucket[:2]:
            if name not in preferred:
                preferred.append(name)
    except Exception:
        pass

    for fb in ("gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"):
        if fb not in preferred:
            preferred.append(fb)
    return preferred[:5]


SYSTEM_INSTRUCTION = """당신은 글로벌 자산운용사 매크로 리서치 데스크의 수석 애널리스트입니다.
사용자의 macro-dashboard 정량 데이터(1D/5D/20D/60D/250D 변화폭 포함)와 최근 뉴스를 바탕으로,
요청된 주기(Daily / Monthly / Quarterly / Yearly)의 역할에 맞는 1장 심층 매크로 리포트를 순수 한국어로 작성합니다.

[절대 준수 규칙]
1. 금융 논리 엄수:
   - 수익률 곡선의 20일 추세 라벨(예: 베어 플래트닝)과 1일 스프레드 변화가 반대일 때 기간을 분리해 서술하세요.
   - 연준 순유동성(WALCL - TGA - RRP)에서 TGA·RRP의 현재 잔고 수준을 증감폭으로 혼동하지 마세요.
   - 코어 계좌는 달러 환노출 구조입니다. 원/달러 하락(원화 강세)은 단기 환차손(역풍), 상승은 환차익(자연 완충)으로 정확히 서술하세요.
   - 구리/금·원유 등이 1일 ±5% 이상 급변동 시 롤오버·저유동성 노이즈 가능성을 함께 언급하세요.
2. 자연스러운 한국어 & 금지 표기:
   - "국산 변동성"(→"국내 변동성"), "실효 변동성"(→"실현 변동성") 금지, 영단어·코드 변수명 노출 금지, "(2문장)" 같은 분량 꼬리표 금지.
3. 순수 JSON 객체 1개만 출력하세요.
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
        raise ValueError("JSON 시작('{')을 찾지 못했습니다.")
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    if not isinstance(obj, dict):
        raise ValueError("JSON 최상위가 dict가 아닙니다.")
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
    prompt_ctx = dict(ctx)
    if period_type == "daily" and prev_daily:
        prompt_ctx["previous_daily"] = {
            "period_key": prev_daily.get("period_key"),
            "headline": prev_daily.get("headline"),
            "story_3lines": prev_daily.get("story_3lines"),
        }
    payload_str = json.dumps(prompt_ctx, ensure_ascii=False)
    if len(payload_str) > 40000:
        payload_str = payload_str[:40000] + " ...(truncated)"

    focus_map = {
        "daily": "어제 대비 1일 변화·신규 뉴스 최우선 (월요일은 주간 프리뷰).",
        "monthly": "지난 1개월(20D) 4사분면 궤적·금리/유동성·섹터 및 코어 월말 리밸런싱 배경.",
        "quarterly": "지난 1분기(60D) 국면 전환·SPY-TLT 채권 방패·다음 분기 리스크 Top 3.",
        "yearly": "최근 1년(250D) 거시 결산·승자/패자 복기·내년 연간 시나리오.",
    }

    prompt = f"""대상: [{period_type.upper()}] {period_label} (기준일 {ctx['report_date_kst']})
초점: {focus_map[period_type]}

JSON 스키마:
{{
  "headline": "32자 이내 제목 (날짜 제외)",
  "quadrant": "골디락스 | 리플레이션 | 스태그플레이션 | 침체 | 혼조/전환",
  "guardrail": "정상 | 경계 | 위기",
  "us_score": 0~100 또는 null,
  "kr_score": 0~100 또는 null,
  "satellite_stance": "정상 (100%) | 분할 (50%) | 신규 보류 (0%)",
  "keywords": "키워드1 · 키워드2 · 키워드3",
  "story_3lines": ["[원인] ...", "[반응] ...", "[위험도] ..."],
  "sec0_key_drivers": ["[포인트 1] ...", "[포인트 2] ...", "[포인트 3] ..."],
  "sec1_macro": ["[4사분면&커브] ...", "[트래커&FedWatch] ...", "[금리&유동성] ...", "[신용&스트레스] ..."],
  "sec2_fx_comm": ["[달러&원화] ...", "[구리/금&WTI] ..."],
  "sec3_vol_flow": ["[미국 변동성] ...", "[국내 변동성&파생] ...", "[섹터 로테이션] ..."],
  "sec4_portfolio": ["[코어 퀀트] ...", "[위성 개별주] ...", "[양방향 시나리오] ..."],
  "upcoming_events": ["날짜 · 이벤트 · 포인트"]
}}

데이터:
{payload_str}
"""

    last_err: Exception | None = None
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": 6144},
        }
        try:
            res = requests.post(url, json=body, timeout=45)
            if res.status_code >= 400:
                raise requests.HTTPError(f"HTTP {res.status_code}")
            parsed = extract_json_object(extract_response_text(res.json()))
            period_name, sec0_title = PERIOD_META[period_type]
            return {
                "period_type": period_type,
                "period_name": period_name,
                "period_key": period_key,
                "period_label": period_label,
                "as_of": ctx["report_date_kst"],
                "generated_at_kst": ctx["generated_at_kst"],
                "model_used": model,
                "headline": clean_text(parsed.get("headline", period_label)),
                "quadrant": normalize_select(parsed.get("quadrant"), ["골디락스", "리플레이션", "스태그플레이션", "침체", "혼조/전환"], "혼조/전환"),
                "guardrail": normalize_select(parsed.get("guardrail"), ["정상", "경계", "위기"], "경계"),
                "us_score": safe_number(parsed.get("us_score")),
                "kr_score": safe_number(parsed.get("kr_score")),
                "satellite_stance": normalize_select(parsed.get("satellite_stance"), ["정상 (100%)", "분할 (50%)", "신규 보류 (0%)"], "분할 (50%)"),
                "keywords": clean_text(parsed.get("keywords", "")),
                "sec0_title": sec0_title,
                "story_3lines": [clean_text(x) for x in (parsed.get("story_3lines") or []) if clean_text(x)],
                "sec0_key_drivers": [clean_text(x) for x in (parsed.get("sec0_key_drivers") or []) if clean_text(x)],
                "sec1_macro": [clean_text(x) for x in (parsed.get("sec1_macro") or []) if clean_text(x)],
                "sec2_fx_comm": [clean_text(x) for x in (parsed.get("sec2_fx_comm") or []) if clean_text(x)],
                "sec3_vol_flow": [clean_text(x) for x in (parsed.get("sec3_vol_flow") or []) if clean_text(x)],
                "sec4_portfolio": [clean_text(x) for x in (parsed.get("sec4_portfolio") or []) if clean_text(x)],
                "upcoming_events": [clean_text(x) for x in (parsed.get("upcoming_events") or []) if clean_text(x)][:5],
                "news_refs": [f"[{n.get('source') or 'News'}] {n.get('title')}" for n in (ctx.get("recent_news") or [])[:8]],
            }
        except Exception as e:
            last_err = e
            print(f"[WARN] {period_type}({period_key}) 실패 ({model}): {e}")
            time.sleep(0.8)
    raise RuntimeError(f"{period_type}({period_key}) 생성 실패: {last_err}")


# ---------------------------------------------------------------------------
# 4. 노션 DB 1개 멀티-주기 Upsert (Daily / Monthly / Quarterly / Yearly)
# ---------------------------------------------------------------------------
def rt(text: str, bold: bool = False) -> list[dict[str, Any]]:
    s = str(text or "").strip() or "-"
    chunks = [s[i : i + 1800] for i in range(0, len(s), 1800)]
    out = []
    for c in chunks:
        obj: dict[str, Any] = {"type": "text", "text": {"content": c}}
        if bold:
            obj["annotations"] = {"bold": True}
        out.append(obj)
    return out


def ensure_notion_db_schema() -> tuple[str, str]:
    """DB 스키마에 '주기', '기간키' 등 필수 열을 자동 세팅하고 (title_col, period_key_col) 반환."""
    res = requests.get(f"{NOTION_API}/databases/{DB_ID}", headers=notion_headers(), timeout=20)
    res.raise_for_status()
    props = res.json().get("properties", {})

    title_col = next((k for k, v in props.items() if v.get("type") == "title"), None)
    if not title_col:
        raise RuntimeError("노션 DB에서 Title 속성을 찾지 못했습니다.")

    desired: dict[str, Any] = {
        "주기": {
            "select": {
                "options": [
                    {"name": "Daily", "color": "blue"},
                    {"name": "Monthly", "color": "green"},
                    {"name": "Quarterly", "color": "purple"},
                    {"name": "Yearly", "color": "orange"},
                ]
            }
        },
        "기간키": {"rich_text": {}},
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
    final_title = title_col
    if title_col in ("이름", "Name"):
        patch_props[title_col] = {"name": "제목"}
        final_title = "제목"

    for col, spec in desired.items():
        if col not in props:
            patch_props[col] = spec

    if patch_props:
        p_res = requests.patch(f"{NOTION_API}/databases/{DB_ID}", headers=notion_headers(), json={"properties": patch_props}, timeout=20)
        p_res.raise_for_status()
        print(f"[NOTION] DB 스키마 자동 보강 ({len(patch_props)}개)")

    return final_title, "기간키"


def build_blocks(item: dict[str, Any]) -> list[dict[str, Any]]:
    guard = item["guardrail"]
    callout_color = "green_background" if guard == "정상" else ("red_background" if guard == "위기" else "yellow_background")
    story = "\n".join(f"• {x}" for x in item["story_3lines"]) or "-"
    summary_line = (
        f"[{item['period_name']} · {item['period_key']}] 사분면: {item['quadrant']} | "
        f"가드레일: {guard} | US {item['us_score'] if item['us_score'] is not None else '-'}점 · "
        f"KR {item['kr_score'] if item['kr_score'] is not None else '-'}점 | 위성: {item['satellite_stance']}"
    )

    def bullets(arr: list[str]) -> list[dict[str, Any]]:
        out = []
        for x in (arr or ["-"]):
            m = re.match(r"^(\[[^\]]+\]|[^:：]{2,34}[:：])\s*(.+)$", x)
            rich = (rt(m.group(1) + " ", bold=True) + rt(m.group(2))) if m else rt(x)
            out.append({"object": "block", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": rich}})
        return out

    blocks: list[dict[str, Any]] = [
        {"object": "block", "type": "callout", "callout": {"rich_text": rt(f"{summary_line}\n\n{story}"), "icon": {"type": "emoji", "emoji": "🧭"}, "color": callout_color}},
        {"object": "block", "type": "divider", "divider": {}},
        {"object": "block", "type": "heading_2", "heading_2": {"rich_text": rt(item["sec0_title"])}},
        *bullets(item["sec0_key_drivers"]),
        {"object": "block", "type": "heading_2", "heading_2": {"rich_text": rt("1. 거시 경제 위치 · 금리 분해 · 유동성 · 신용")}},
        *bullets(item["sec1_macro"]),
        {"object": "block", "type": "heading_2", "heading_2": {"rich_text": rt("2. 환율 · 원자재 · 글로벌 자금 흐름")}},
        *bullets(item["sec2_fx_comm"]),
        {"object": "block", "type": "heading_2", "heading_2": {"rich_text": rt("3. 변동성 · 파생 수급 · 섹터 로테이션")}},
        *bullets(item["sec3_vol_flow"]),
        {"object": "block", "type": "heading_2", "heading_2": {"rich_text": rt("4. 포트폴리오 체크포인트 & 양방향 시나리오")}},
        *bullets(item["sec4_portfolio"]),
    ]

    if item["upcoming_events"]:
        blocks.append({"object": "block", "type": "heading_3", "heading_3": {"rich_text": rt("📅 향후 주요 일정")}})
        blocks.extend(bullets(item["upcoming_events"]))

    if item["news_refs"]:
        blocks.append({
            "object": "block",
            "type": "toggle",
            "toggle": {"rich_text": rt(f"🗞️ 참고 뉴스 ({len(item['news_refs'])}건)", bold=True), "children": bullets(item["news_refs"])},
        })

    blocks.append({"object": "block", "type": "paragraph", "paragraph": {"rich_text": rt(f"생성: {item['generated_at_kst']} | 모델: {item['model_used']}")}})
    return blocks


def find_existing_page(period_name: str, period_key: str) -> str | None:
    payload = {
        "filter": {
            "and": [
                {"property": "주기", "select": {"equals": period_name}},
                {"property": "기간키", "rich_text": {"equals": period_key}},
            ]
        },
        "page_size": 1,
    }
    res = requests.post(f"{NOTION_API}/databases/{DB_ID}/query", headers=notion_headers(), json=payload, timeout=20)
    res.raise_for_status()
    rows = res.json().get("results", [])
    return rows[0]["id"] if rows else None


def clear_page_blocks(page_id: str) -> None:
    res = requests.get(f"{NOTION_API}/blocks/{page_id}/children?page_size=100", headers=notion_headers(), timeout=20)
    res.raise_for_status()
    for blk in res.json().get("results", []):
        requests.delete(f"{NOTION_API}/blocks/{blk['id']}", headers=notion_headers(), timeout=15)


def upsert_report_to_notion(item: dict[str, Any], title_col: str) -> None:
    period_name = item["period_name"]
    period_key = item["period_key"]
    emoji_map = {"Daily": "📰", "Monthly": "🗓️", "Quarterly": "📊", "Yearly": "🏛️"}
    page_title = f"[{period_name}] {period_key} | {item['headline']}"[:200]

    props: dict[str, Any] = {
        title_col: {"title": [{"text": {"content": page_title}}]},
        "주기": {"select": {"name": period_name}},
        "기간키": {"rich_text": rt(period_key)},
        "날짜": {"date": {"start": item["as_of"]}},
        "거시 사분면": {"select": {"name": item["quadrant"]}},
        "가드레일": {"select": {"name": item["guardrail"]}},
        "위성 진입 강도": {"select": {"name": item["satellite_stance"]}},
        "핵심 키워드": {"rich_text": rt(item["keywords"][:300])},
        "업데이트": {"rich_text": rt(item["generated_at_kst"])},
    }
    if item["us_score"] is not None:
        props["US 점수"] = {"number": item["us_score"]}
    if item["kr_score"] is not None:
        props["KR 점수"] = {"number": item["kr_score"]}

    blocks = build_blocks(item)
    existing_id = find_existing_page(period_name, period_key)

    if existing_id:
        requests.patch(f"{NOTION_API}/pages/{existing_id}", headers=notion_headers(), json={"properties": props}, timeout=20).raise_for_status()
        clear_page_blocks(existing_id)
        requests.patch(f"{NOTION_API}/blocks/{existing_id}/children", headers=notion_headers(), json={"children": blocks[:100]}, timeout=20).raise_for_status()
        print(f"[NOTION] Upsert(갱신): {page_title}")
    else:
        requests.post(
            f"{NOTION_API}/pages",
            headers=notion_headers(),
            json={"parent": {"database_id": DB_ID}, "icon": {"type": "emoji", "emoji": emoji_map.get(period_name, "📰")}, "properties": props, "children": blocks[:100]},
            timeout=20,
        ).raise_for_status()
        print(f"[NOTION] Upsert(신규): {page_title}")


def main() -> None:
    if not GEMINI_API_KEY:
        print("[SKIP] GEMINI_API_KEY 미설정")
        return

    now_kst = datetime.now(KST)
    archive = load_archive()
    tasks = determine_due_tasks(now_kst, archive)
    ctx = collect_base_context(now_kst)
    models = discover_gemini_models()

    today_key = now_kst.strftime("%Y-%m-%d")
    prev_daily = next((x for x in archive.get("daily", []) if x.get("period_key") != today_key), None)

    use_notion = bool(NOTION_TOKEN and DB_ID)
    title_col = "제목"
    if use_notion:
        try:
            title_col, _ = ensure_notion_db_schema()
        except Exception as e:
            print(f"[WARN] 노션 DB 스키마 확인 실패({e}) — JSON 아카이브만 저장")
            use_notion = False

    for period_type, period_key, period_label in tasks:
        item = generate_period_report(models, ctx, period_type, period_key, period_label, prev_daily)
        upsert_archive(archive, period_type, item)
        if use_notion:
            try:
                upsert_report_to_notion(item, title_col)
            except Exception as e:
                print(f"[WARN] 노션 Upsert 실패({period_type}:{period_key}): {e}")

    archive["updated_kst"] = ctx["generated_at_kst"]
    ARCHIVE_PATH.parent.mkdir(parents=True, exist_ok=True)
    ARCHIVE_PATH.write_text(json.dumps(archive, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[ARCHIVE] Saved {ARCHIVE_PATH}")


if __name__ == "__main__":
    main()
