"""
Daily 1-Page Macro Report Generator -> Notion (Quant Portfolio DB)
- macro-dashboard에서 생성된 최신 JSON 및 HTML 위젯 스냅샷을 수집
- Gemini API로 4단계 거시 해석 기반 1장 리포트 작성 (수치 환각 방지 프롬프트)
- 노션 비공개 DB(Quant Portfolio 내 '데일리 매크로 리포트')에 날짜별 자동 Upsert
"""

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import requests

KST = timezone(timedelta(hours=9))
NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
GEMINI_FALLBACK_MODELS = [GEMINI_MODEL, "gemini-2.5-flash-lite", "gemini-2.0-flash"]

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
# 1. 대시보드 데이터 수집 및 경량화
# ---------------------------------------------------------------------------
class VisibleTextExtractor(HTMLParser):
    """HTML 위젯에서 <script>/<style>을 제외하고 화면에 표시되는 텍스트만 추출."""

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


def compact_json_obj(obj: Any, max_list: int = 5, depth: int = 0) -> Any:
    """긴 시계열 리스트는 최근 항목만 남겨 토큰 낭비 방지."""
    if depth > 6:
        return "..."
    if isinstance(obj, list):
        if len(obj) <= max_list:
            return [compact_json_obj(x, max_list, depth + 1) for x in obj]
        # 시계열(dict 리스트 또는 숫자 리스트)은 최근 max_list개만 유지
        if all(isinstance(x, (int, float, str, type(None))) for x in obj[:5]):
            return obj[-max_list:]
        return {
            "_total_len": len(obj),
            "_latest_items": [compact_json_obj(x, max_list, depth + 1) for x in obj[-max_list:]],
        }
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            # 긴 차트 좌표/히스토리 키는 최근 5개만 압축
            if k.lower() in ("dates", "history", "series", "points", "us_macro", "kr_index", "records"):
                out[k] = compact_json_obj(v, max_list=5, depth=depth + 1)
            elif k.lower() in ("indicators", "items", "events", "upcoming", "meetings", "rows", "assets"):
                out[k] = compact_json_obj(v, max_list=15, depth=depth + 1)
            else:
                out[k] = compact_json_obj(v, max_list=max_list, depth=depth + 1)
        return out
    return obj


def load_json_snapshot(path_str: str) -> Any | None:
    p = Path(path_str)
    if not p.exists():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return compact_json_obj(raw)
    except Exception as e:
        print(f"[WARN] JSON 로드 실패 ({path_str}): {e}")
        return None


def extract_html_summary(path_str: str, max_chars: int = 2200) -> str | None:
    p = Path(path_str)
    if not p.exists():
        return None
    try:
        html_text = p.read_text(encoding="utf-8", errors="ignore")
        parser = VisibleTextExtractor()
        parser.feed(html_text)
        visible = " | ".join(parser.parts)
        # 중복 공백 정리
        visible = re.sub(r"\s+", " ", visible).strip()
        if len(visible) > max_chars:
            visible = visible[:max_chars] + " ..."
        return visible if visible else None
    except Exception as e:
        print(f"[WARN] HTML 텍스트 추출 실패 ({path_str}): {e}")
        return None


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
        "next_session_brief_html": "docs/next_session_brief.html",
        "volatility_regime_html": "docs/volatility_regime.html",
        "kr_volatility_html": "docs/kr_volatility.html",
        "sector_rs_html": "docs/sector_rs.html",
        "derivatives_calendar_html": "docs/derivatives_calendar.html",
    }

    ctx: dict[str, Any] = {
        "report_date_kst": datetime.now(KST).strftime("%Y-%m-%d"),
        "generated_at_kst": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "json_data": {},
        "html_widgets": {},
    }

    for key, path_str in json_sources.items():
        data = load_json_snapshot(path_str)
        if data is not None:
            ctx["json_data"][key] = data

    for key, path_str in html_sources.items():
        txt = extract_html_summary(path_str)
        if txt:
            ctx["html_widgets"][key] = txt

    print(
        f"[COLLECT] JSON {len(ctx['json_data'])}종 | HTML 위젯 {len(ctx['html_widgets'])}종 로드 완료"
    )
    return ctx


# ---------------------------------------------------------------------------
# 2. Gemini API 호출 (1장 구조화 JSON 리포트 생성)
# ---------------------------------------------------------------------------
SYSTEM_INSTRUCTION = """당신은 기관급 퀀트 매크로 애널리스트입니다.
사용자의 개인 매크로 대시보드(macro-dashboard) 최신 데이터를 바탕으로,
매일 아침 2분 안에 읽고 거시 환경을 명확히 이해할 수 있는 '1장 데일리 매크로 리포트'를 한국어로 작성합니다.

[절대 원칙]
1. 반드시 제공된 JSON/HTML 데이터에 실제로 존재하는 수치와 날짜만 인용하세요.
2. 데이터에 없는 수치·뉴스·발표치는 절대 추측하거나 지어내지 마세요. 누락된 항목은 '데이터 미수신'으로 짧게 처리하세요.
3. 초보자도 바로 이해할 수 있도록 전문 용어 뒤에는 짧은 해석(예: 1.00 미만=평온, 음수=완화)을 덧붙이세요.
4. 사용자의 포트폴리오 구조:
   - 코어 퀀트: TAA v2.2 + Macro v1.1 + DBMF/CTA (월말 1회 기계적 리밸런싱 → 일간 뉴스로 임의 매매 금지 원칙 유지)
   - 위성 전략: 개별주(SEC Innovation · KR SmallMid 등) → 거시 가드레일과 변동성에 따라 진입 강도(정상 100% / 분할 50% / 신규 보류 0%)만 조절
5. 반드시 지정된 JSON 스키마로만 응답하세요. 마크다운 코드펜스 없이 순수 JSON 객체만 출력하세요.
"""


def build_user_prompt(ctx: dict[str, Any]) -> str:
    payload_str = json.dumps(ctx, ensure_ascii=False)
    # 안전상 과도한 길이 제한
    if len(payload_str) > 38000:
        payload_str = payload_str[:38000] + " ...(truncated)"

    return f"""아래는 오늘({ctx['report_date_kst']}) 최신 macro-dashboard 스냅샷 데이터입니다.
이 데이터를 분석해 아래 JSON 형식에 정확히 맞춰 1장짜리 데일리 매크로 리포트를 작성해 주세요.

[출력 JSON 스키마]
{{
  "headline": "오늘 시장의 핵심을 담은 25자 이내 한 줄 제목 (날짜 제외)",
  "quadrant": "골디락스 | 리플레이션 | 스태그플레이션 | 침체 | 혼조/전환 중 정확히 1개",
  "guardrail": "정상 | 경계 | 위기 중 정확히 1개",
  "us_score": 0~100 정수 또는 null (next_session_brief에 있으면 해당 숫자),
  "kr_score": 0~100 정수 또는 null (next_session_brief에 있으면 해당 숫자),
  "satellite_stance": "정상 (100%) | 분할 (50%) | 신규 보류 (0%) 중 정확히 1개",
  "keywords": "핵심 키워드 3개 (예: 고금리 지속 · NFP 둔화 · 원화 탈동조화)",
  "story_3lines": [
    "[원인 · 거시] 오늘 시장을 움직인 핵심 거시/지표 배경 1~2문장",
    "[반응 · 금리/유동성] 채권·유동성·신용·달러 시장의 반응 1~2문장",
    "[위험도 · 수급] 변동성·수급 경보기 상태와 오늘의 전체 톤 1~2문장"
  ],
  "sec1_macro": [
    "거시 4사분면 및 수익률 곡선(Bull/Bear 스팁·플랫) 해석",
    "11대 거시 트래커 서프라이즈 및 FedWatch 금리 경로 변화",
    "연준 순유동성·SOFR-IORB·실질금리(TIPS)·기대물가(BEI) 핵심 변화",
    "시스템 스트레스(HY 스프레드 · MOVE · NFCI · SPY-TLT 상관) 점검"
  ],
  "sec2_fx_comm": [
    "달러(DXY)와 원/달러(USD/KRW) 흐름 및 20일 상관계수(동조/탈동조화) 해석",
    "구리/금 비율(실물 경기 온도계)과 WTI 유가(물가 선행 압력) 해석"
  ],
  "sec3_vol_flow": [
    "미국 변동성 경보기(VIX/VIX3M 기간구조, VRP, SKEW) 상태 판독",
    "국내 변동성(VKOSPI) 및 파생 만기(D-5 이내 노이즈 여부) · COT 포지셔닝(데이터 존재 시)",
    "미국 11개 섹터 상대강도 상/하위 흐름 및 자금 성격(위험선호 vs 방어선호)"
  ],
  "sec4_portfolio": [
    "코어 퀀트(TAA+Macro+DBMF/CTA): 오늘 거시 신호가 포트폴리오 관점에서 뜻하는 바 (월말 기계적 리밸런싱 원칙 확인)",
    "위성 개별주 진입 가이드: 선택한 satellite_stance의 구체적 근거와 주의점"
  ],
  "upcoming_events": [
    "향후 5~7영업일 내 주목해야 할 주요 미국 거시 발표 또는 파생 만기 일정 (최대 4개)"
  ]
}}

[대시보드 최신 데이터]
{payload_str}
"""


def call_gemini(ctx: dict[str, Any]) -> dict[str, Any]:
    prompt = build_user_prompt(ctx)
    seen = set()
    models_to_try = []
    for m in GEMINI_FALLBACK_MODELS:
        if m and m not in seen:
            seen.add(m)
            models_to_try.append(m)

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
                "temperature": 0.2,
                "responseMimeType": "application/json",
            },
        }
        for attempt in range(1, 3):
            try:
                res = requests.post(url, json=body, timeout=60)
                if res.status_code in (429, 500, 502, 503, 504):
                    raise requests.HTTPError(f"HTTP {res.status_code}: {res.text[:300]}")
                res.raise_for_status()
                data = res.json()
                text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                # 혹시 코드펜스가 감싸져 있으면 제거
                text = re.sub(r"^```(?:json)?\s*", "", text)
                text = re.sub(r"\s*```$", "", text)
                parsed = json.loads(text)
                parsed["_model_used"] = model
                print(f"[GEMINI] 리포트 생성 완료 (model={model})")
                return parsed
            except Exception as e:
                last_err = e
                print(f"[WARN] Gemini 호출 실패 ({model}, attempt {attempt}/2): {e}")
                time.sleep(2 * attempt)

    raise RuntimeError(f"모든 Gemini 모델 호출 실패: {last_err}")


# ---------------------------------------------------------------------------
# 3. 노션 DB 스키마 자동 구성 & 페이지 본문 생성
# ---------------------------------------------------------------------------
def ensure_report_db_schema() -> str:
    """빈 노션 DB에 필요한 열을 자동 생성하고, Title 속성명을 반환."""
    url = f"{NOTION_API}/databases/{DB_ID}"
    res = requests.get(url, headers=notion_headers(), timeout=20)
    res.raise_for_status()
    props = res.json().get("properties", {})

    title_key = None
    for k, v in props.items():
        if v.get("type") == "title":
            title_key = k
            break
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
    """Notion rich_text 2000자 제한 안전 분할."""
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
    # "[라벨] 내용" 형태면 앞부분 볼드 처리
    m = re.match(r"^(\[[^\]]+\]|[^:：]{2,28}[:：])\s*(.+)$", str(text).strip())
    if m:
        rich = rt(m.group(1) + " ", bold=True) + rt(m.group(2))
    else:
        rich = rt(text)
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

    story_lines = report.get("story_3lines") or []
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
        heading2("1. 거시 경제 위치 · 금리 · 유동성 · 신용"),
    ]
    for item in report.get("sec1_macro") or ["데이터 없음"]:
        blocks.append(bullet(item))

    blocks.append(heading2("2. 환율 · 원자재 · 글로벌 자금 흐름"))
    for item in report.get("sec2_fx_comm") or ["데이터 없음"]:
        blocks.append(bullet(item))

    blocks.append(heading2("3. 변동성 · 파생 수급 · 섹터 로테이션"))
    for item in report.get("sec3_vol_flow") or ["데이터 없음"]:
        blocks.append(bullet(item))

    blocks.append(heading2("4. 포트폴리오 체크포인트 & 다가오는 일정"))
    for item in report.get("sec4_portfolio") or ["데이터 없음"]:
        blocks.append(bullet(item))

    upcoming = report.get("upcoming_events") or []
    if upcoming:
        blocks.append(
            {
                "object": "block",
                "type": "heading_3",
                "heading_3": {"rich_text": rt("📅 향후 주요 일정")},
            }
        )
        for ev in upcoming[:5]:
            blocks.append(bullet(ev))

    blocks.append({"object": "block", "type": "divider", "divider": {}})
    footer = (
        f"자동 생성: {ctx['generated_at_kst']} | 모델: {report.get('_model_used', GEMINI_MODEL)} | "
        "본 리포트는 macro-dashboard 정량 데이터 요약 참고 자료이며 최종 투자 판단과 책임은 본인에게 있습니다."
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

    headline = str(report.get("headline", "데일리 매크로 브리프")).strip()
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
        "핵심 키워드": {"rich_text": rt(str(report.get("keywords", ""))[:300])},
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
