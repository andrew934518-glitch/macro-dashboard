"""
Daily 1-Page Institutional Macro Report Generator -> Notion (Quant Portfolio DB)
- macro-dashboard 최신 JSON + HTML 위젯 내 embedded JS(const RAW)까지 완전 추출
- 모든 시계열 지표의 1D / 1W(5D) / 1M(20D) / 3M(60D) 변화폭(Delta)을 사전 계산
- 본인 API 키의 사용 가능한 최신 고성능 Gemini 모델(Flash/Pro) 자동 탐색
- Google Search 실시간 뉴스 그라운딩으로 '수치 변화의 원인(Why)'까지 심층 분석
- 노션 Quant Portfolio '데일리 매크로 리포트' DB에 당일 페이지 자동 Upsert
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
# 1. 대시보드 데이터 수집 + embedded JS(const RAW) 추출 + 변화폭(Delta) 계산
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
    """숫자 시계열 리스트에서 최신값 및 1D/5D/20D/60D 변화량(절대·%)을 계산."""
    valid = [(i, float(v)) for i, v in enumerate(arr) if _is_num(v)]
    if not valid:
        return {"latest": None}

    last_idx, last_val = valid[-1]
    out: dict[str, Any] = {"latest": round(last_val, 4)}

    def find_ago(steps: int) -> float | None:
        target = last_idx - steps
        # target 이하에서 가장 가까운 유효값 탐색
        for i, val in reversed(valid[:-1]):
            if i <= target:
                return val
        return None

    for label, steps in (("1d", 1), ("5d", 5), ("20d", 20), ("60d", 60)):
        prev_val = valid[-2][1] if (steps == 1 and len(valid) >= 2) else find_ago(steps)
        if prev_val is not None:
            diff = round(last_val - prev_val, 4)
            out[f"chg_{label}"] = diff
            if abs(prev_val) > 1e-9:
                out[f"chg_{label}_pct"] = round((last_val / prev_val - 1.0) * 100.0, 2)

    recent_20 = [v for _, v in valid[-20:]]
    if len(recent_20) >= 5:
        out["min_20d"] = round(min(recent_20), 4)
        out["max_20d"] = round(max(recent_20), 4)
    return out


def summarize_dict_timeseries(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """[{'date': ..., 'us10y': ...}, ...] 형태 시계열에서 최신/직전 + 1D/5D/20D 변화량 산출."""
    n = len(rows)
    latest = rows[-1]
    deltas: dict[str, Any] = {}
    num_keys = [k for k, v in latest.items() if _is_num(v)]
    for k in num_keys:
        series = [r.get(k) for r in rows]
        deltas[k] = summarize_numeric_array(series)
    return {
        "_rows": n,
        "_latest_date": latest.get("date") or latest.get("Date"),
        "_latest_row": latest,
        "_deltas": deltas,
    }


def compact_with_deltas(obj: Any, depth: int = 0) -> Any:
    """긴 시계열은 최신값+변화폭(1D/5D/20D/60D)으로 압축하고, 소규모 표(지표/회의)는 원본 유지."""
    if depth > 7:
        return "..."

    if isinstance(obj, list):
        n = len(obj)
        if n == 0:
            return []
        # 숫자 시계열 리스트 (길이 8 이상)
        sample = [x for x in obj[-30:] if x is not None]
        if n >= 8 and sample and all(_is_num(x) for x in sample):
            return summarize_numeric_array(obj)
        # 날짜 문자열 리스트 (길이 8 이상)
        if n >= 8 and all(isinstance(x, str) for x in obj[:5]) and re.match(r"^\d{4}-\d{2}", str(obj[-1])):
            return {
                "start": obj[0],
                "prev_1d": obj[-2] if n >= 2 else None,
                "latest": obj[-1],
                "count": n,
            }
        # dict 시계열 리스트 (길이 20 초과)
        if n > 20 and isinstance(obj[-1], dict):
            return summarize_dict_timeseries(obj)
        # 소규모 리스트(11대 지표, FOMC 회의, 섹터 목록 등)는 그대로 보존
        return [compact_with_deltas(x, depth + 1) for x in obj[:20]]

    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            # 차트 렌더링용 무의미한 대용량 좌표/스타일 키는 제외
            if k.lower() in ("svg", "html", "colors", "palette"):
                continue
            out[k] = compact_with_deltas(v, depth + 1)
        return out

    return obj


def extract_embedded_js_json(html_text: str) -> dict[str, Any] | None:
    """HTML <script> 내부의 `const RAW = {...};` 또는 `const DATA = {...};` JSON을 추출."""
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
        start = m.end()
        try:
            obj, _ = decoder.raw_decode(html_text[start:])
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return None


def summarize_sector_raw(raw_obj: dict[str, Any]) -> dict[str, Any]:
    """sector_rs.html의 RAW JSON에서 1M/3M/6M 섹터 상대강도 TOP 3 / BOTTOM 3를 정확히 계산."""
    summary = compact_with_deltas(raw_obj)
    # RAW에 series 또는 sectors 딕셔너리({티커: [...]})가 있으면 기간별 순위 산출
    series_map = None
    for candidate_key in ("series", "rs", "sectors", "data"):
        val = raw_obj.get(candidate_key)
        if isinstance(val, dict) and len(val) >= 5:
            first_v = next(iter(val.values()))
            if isinstance(first_v, list) and len(first_v) >= 20:
                series_map = val
                break
            if isinstance(first_v, dict) and isinstance(first_v.get("values") or first_v.get("rs"), list):
                series_map = {k: (v.get("values") or v.get("rs")) for k, v in val.items()}
                break

    if series_map:
        rankings: dict[str, Any] = {}
        for label, lookback in (("1M_20d", 20), ("3M_63d", 63), ("6M_126d", 126)):
            perf = []
            for sec, vals in series_map.items():
                valid = [float(x) for x in vals if _is_num(x)]
                if len(valid) > lookback and abs(valid[-lookback - 1]) > 1e-9:
                    chg_pct = round((valid[-1] / valid[-lookback - 1] - 1.0) * 100.0, 2)
                    perf.append((sec, chg_pct))
            if perf:
                perf.sort(key=lambda x: x[1], reverse=True)
                rankings[label] = {
                    "top3": [{"sector": s, "rs_chg_pct": p} for s, p in perf[:3]],
                    "bottom3": [{"sector": s, "rs_chg_pct": p} for s, p in perf[-3:]],
                }
        if rankings:
            summary["_computed_sector_rankings"] = rankings
    return summary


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


def extract_html_widget(path_str: str, is_sector: bool = False, max_chars: int = 2400) -> dict[str, Any] | None:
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

        parser = VisibleTextExtractor()
        parser.feed(html_text)
        visible = re.sub(r"\s+", " ", " | ".join(parser.parts)).strip()
        if visible:
            result["visible_text"] = visible[:max_chars] + (" ..." if len(visible) > max_chars else "")

        return result if result else None
    except Exception as e:
        print(f"[WARN] HTML 위젯 파싱 실패 ({path_str}): {e}")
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
    }

    for key, path_str in json_sources.items():
        data = load_json_snapshot(path_str)
        if data is not None:
            ctx["json_data"][key] = data

    for key, (path_str, is_sector) in html_sources.items():
        w = extract_html_widget(path_str, is_sector=is_sector)
        if w:
            ctx["html_widgets"][key] = w

    embedded_cnt = sum(1 for v in ctx["html_widgets"].values() if "embedded_data" in v)
    print(
        f"[COLLECT] JSON {len(ctx['json_data'])}종 | HTML 위젯 {len(ctx['html_widgets'])}종 (내장 RAW {embedded_cnt}종) 로드 완료"
    )
    return ctx


# ---------------------------------------------------------------------------
# 2. 사용 가능한 최신 고성능 Gemini 모델 자동 탐색 + Google Search 그라운딩 호출
# ---------------------------------------------------------------------------
def discover_gemini_models() -> list[str]:
    preferred: list[str] = []
    if GEMINI_MODEL_OVERRIDE:
        preferred.append(GEMINI_MODEL_OVERRIDE)

    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}&pageSize=100"
        res = requests.get(url, timeout=15)
        res.raise_for_status()
        models = res.json().get("models", [])

        scored: list[tuple[tuple[int, float, int], str]] = []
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

            # 우선순위: 표준 flash(4) > pro(3) > 기타(2) > lite(1)
            # (하루 1회 배치이므로 lite는 최후 폴백으로만 사용)
            if "lite" in low:
                tier = 1
            elif "flash" in low:
                tier = 4
            elif "pro" in low:
                tier = 3
            else:
                tier = 2

            stable_bonus = 0 if any(t in low for t in ("exp", "preview", "latest")) else 1
            scored.append(((tier, ver, stable_bonus), name))

        scored.sort(key=lambda x: x[0], reverse=True)
        for _, name in scored:
            if name not in preferred:
                preferred.append(name)
        print(f"[GEMINI] 사용 가능 모델 탐색 (상위 6개): {preferred[:6]}")
    except Exception as e:
        print(f"[WARN] 모델 목록 자동 탐색 실패({e}) — 기본 폴백 목록 사용")

    for fb in ("gemini-3.5-flash", "gemini-3.5-pro", "gemini-2.5-flash", "gemini-3.5-flash-lite"):
        if fb not in preferred:
            preferred.append(fb)
    return preferred[:6]


SYSTEM_INSTRUCTION = """당신은 글로벌 자산운용사 매크로 리서치 데스크의 수석 애널리스트입니다.
사용자의 개인 매크로 대시보드(macro-dashboard) 최신 정량 데이터와(검색 도구 활성화 시) 최근 24~72시간 실제 미국·한국 매크로 뉴스를 결합해,
매일 아침 3분 만에 "무엇이 변했고, 왜 변했으며, 내 포트폴리오에 어떤 의미인가"를 입체적으로 이해할 수 있는 '1장 심층 데일리 매크로 리포트'를 한국어로 작성합니다.

[핵심 작성 원칙 — 반드시 준수]
1. 단순 수치 나열 금지: "~는 X를 기록했습니다"로 끝내는 문장을 쓰지 마세요. 모든 항목은 반드시 **「수치 + 변화폭(1D/1W/1M) → 변화의 구체적 원인(지표 분해·실시간 뉴스/촉매) → 자산군·시장에 미치는 의미」** 3단 구조로 2~3문장씩 밀도 있게 서술하세요.
2. 수치 정확성 엄수: 대시보드 데이터에 실제로 존재하는 수치와 날짜만 인용하세요. 없는 숫자는 절대 지어내지 마세요.
3. 인과 분해 프레임 필수 적용:
   - 금리: 명목 10Y = 실질금리(TIPS) + 기대물가(BEI)로 분해해 "금리 상승/하락이 경기·긴축(TIPS) 때문인지 물가 공포(BEI) 때문인지" 명시하고, 수익률 곡선(Bull/Bear Steepening·Flattening)의 발생 원인을 설명하세요.
   - 엇갈림(Divergence) 해설: 예) NFP 급감 vs 실업률 하락 vs ISM 호조처럼 지표가 충돌할 때, 왜 그런 괴리가 생겼고 시장(FedWatch·국채)이 어느 쪽에 무게를 두고 있는지 짚어주세요.
   - 환율 탈동조화: DXY와 USD/KRW의 20일 상관계수가 낮다면, 글로벌 달러 요인 vs 한국 고유 요인(경상수지·반도체 수출·한은 금리/외환수급·외국인 자금)으로 원인을 쪼개 설명하세요.
   - 변동성/섹터: embedded_data의 VIX/VIX3M · VRP · SKEW(5Y 백분위) · VKOSPI · KR-US RV20 격차와 실제 섹터 강세 TOP 3 / 약세 BOTTOM 3 티커·변화율을 직접 인용해 자금이 경기민감 vs 방어 중 어디로 쏠리는지 설명하세요.
4. 자연스러운 한국어: JSON 필드명(`satellite_stance`, `quadrant` 등)을 본문에 그대로 쓰지 말고, 전문 용어 옆에 직관적인 괄호 해석을 달아 초보자도 매끄럽게 읽히게 쓰세요.
5. 사용자 포트폴리오 맞춤 연결:
   - 코어 퀀트: TAA v2.2 + Macro v1.1 + DBMF/CTA (월말 1회 기계적 리밸런싱 → 일간 뉴스로 임의 매매 금지 원칙 유지). 한투 ISA의 환노출(USD) 자산 특성상 원/달러 변화가 원화 계좌 수익률에 주는 통화 효과도 필요 시 짚어주세요.
   - 위성 전략: 개별주(SEC Innovation · KR SmallMid 등) → 거시 가드레일과 변동성 상태에 따른 진입 강도(정상 100% / 분할 50% / 신규 보류 0%)와 근거 제시.
6. 출력 형식: 마크다운 코드펜스나 설명 텍스트 없이 순수 JSON 객체 1개만 출력하세요.
"""


def build_user_prompt(ctx: dict[str, Any], use_search: bool) -> str:
    payload_str = json.dumps(ctx, ensure_ascii=False)
    if len(payload_str) > 48000:
        payload_str = payload_str[:48000] + " ...(truncated)"

    search_guide = (
        f"검색 도구를 사용해 오늘({ctx['report_date_kst']}) 기준 최근 48시간 내 미국 국채금리·연준·고용/물가·달러/원화·유가·미국/한국 증시 변동의 핵심 뉴스 촉매 2~3건을 확인하고, "
        "대시보드 정량 지표 변화의 실제 원인으로 자연스럽게 녹여 설명하세요."
        if use_search
        else "제공된 대시보드 지표들의 전일·1주·1개월 변화폭(chg_1d, chg_5d, chg_20d)과 지표 간 교차 관계(TIPS vs BEI, 2Y vs 10Y, DXY vs KRW, 미국 vs 한국 변동성, 섹터 순위)를 바탕으로 변화의 구조적 원인을 깊이 있게 추론해 설명하세요."
    )

    return f"""오늘({ctx['report_date_kst']}) 최신 macro-dashboard 스냅샷 데이터입니다.
{search_guide}

아래 JSON 스키마에 정확히 맞춰 **각 항목이 '변화(Δ) → 원인(Why) → 의미(So What)'를 담도록** 깊이 있게 작성하세요.

[출력 JSON 스키마]
{{
  "headline": "오늘 거시 시장의 핵심 원인과 국면을 담은 30자 이내 제목 (날짜 제외)",
  "quadrant": "골디락스 | 리플레이션 | 스태그플레이션 | 침체 | 혼조/전환 중 정확히 1개",
  "guardrail": "정상 | 경계 | 위기 중 정확히 1개",
  "us_score": 0~100 정수 또는 null,
  "kr_score": 0~100 정수 또는 null,
  "satellite_stance": "정상 (100%) | 분할 (50%) | 신규 보류 (0%) 중 정확히 1개",
  "keywords": "핵심 키워드 3개 (예: 베어 플래트닝 · 원화 탈동조화 · VKOSPI 42 경계)",
  "story_3lines": [
    "[원인 · 거시 촉매] 오늘(최근) 시장을 움직인 가장 결정적인 거시·뉴스·지표 원인 (2문장)",
    "[반응 · 금리/유동성/환율] 그 원인이 채권 커브·실질금리·유동성·달러/원화에 어떻게 반영되었는지 (2문장)",
    "[위험도 · 수급/대응] 변동성·섹터 수급 경보기 상태와 오늘의 전체 톤 (1~2문장)"
  ],
  "sec0_key_drivers": [
    "[변화 1 · 원인 해부] 가장 눈에 띄는 변화(예: 금리 커브 또는 고용/물가 괴리)의 수치·변화폭과 왜 그런 움직임이 나왔는지 2~3문장 심층 해설",
    "[변화 2 · 원인 해부] 두 번째 핵심 변화(예: 강달러 속 원화 탈동조화 또는 한·미 변동성 격차)의 수치·변화폭과 배경 원인 2~3문장 심층 해설",
    "[변화 3 · 원인 해부] 세 번째 핵심 변화(예: 유동성/신용 또는 원자재·섹터 로테이션)의 수치·변화폭과 시장 의미 2~3문장 심층 해설"
  ],
  "sec1_macro": [
    "[4사분면 & 커브 원인] 현재 4사분면 위치·이동 방향과 수익률 곡선(Bull/Bear 스팁·플랫) 변화폭 및 발생 원인 (2~3문장)",
    "[거시 트래커 & FedWatch 충돌] 최근 주요 지표 서프라이즈(상회/하회 수치)와 지표 간 엇갈림 원인, 이것이 FedWatch 금리 경로에 미친 영향 (2~3문장)",
    "[금리 분해 & 유동성 배관] 명목 10Y를 TIPS(실질금리)+BEI(기대물가)로 분해한 변화 원인 + 연준 순유동성(4주 변화)·SOFR-IORB·텀 프리미엄 점검 (2~3문장)",
    "[신용·시스템 스트레스] HY 스프레드·MOVE·NFCI·SPY-TLT 60일 상관계수의 최근 변화와 채권 방패 작동 여부 해석 (2~3문장)"
  ],
  "sec2_fx_comm": [
    "[달러(DXY) & 원/달러(USD/KRW)] 두 지표의 최신값·변화폭과 20일 상관계수 해석 — 글로벌 달러 요인과 한국 고유 수급 요인을 구분해 원인 설명 (2~3문장)",
    "[구리/금 비율 & WTI 유가] 최근 변화 방향과 그 배경(실물 경기 기대·인플레 압력·수급) 및 자산군 시사점 (2~3문장)"
  ],
  "sec3_vol_flow": [
    "[미국 옵션 변동성] VIX/VIX3M · VIX · VRP · SKEW 수치(5Y 백분위 포함)와 조합 레짐(골디락스/얇은 얼음/백워데이션)의 원인·의미 (2~3문장)",
    "[국내 변동성 & 파생/수급] VKOSPI · KR VRP · KR-US RV20 격차가 왜 벌어졌는지(한국 고유 리스크 vs 글로벌) + D-5 이내 파생 만기 노이즈 및 COT 쏠림(데이터 존재 시) 점검 (2~3문장)",
    "[섹터 로테이션] embedded_data의 실제 강세 TOP 3 vs 약세 BOTTOM 3 섹터(티커·변화율)를 직접 인용해 자금이 왜 그쪽으로 이동 중인지 해석 (2~3문장)"
  ],
  "sec4_portfolio": [
    "[코어 퀀트 (TAA + Macro + DBMF/CTA)] 현재 거시 국면이 코어 자산군(주식·장기채·금·단기채·달러 환노출 원화 계좌)에 미치는 영향과 월말 기계적 리밸런싱 유지 근거 (2~3문장)",
    "[위성 개별주 진입 전략] 선택한 진입 강도(정상/분할/보류)의 구체적 정량 근거와 당장 피해야 할 행동 및 지켜볼 가드레일 임계치 (2~3문장)",
    "[핵심 이벤트 양방향 시나리오] 다가오는 가장 중요한 발표 1~2건이 예상치를 상회할 때 vs 하회할 때 금리·주식·채권·원화가 어떻게 반응할지 시나리오 정리 (2~3문장)"
  ],
  "upcoming_events": [
    "날짜(KST) · 지표/이벤트명 · 시장 예상치 및 주목 포인트 (최대 5개)"
  ]
}}

[대시보드 최신 데이터 (사전 계산된 1D/5D/20D/60D 변화폭 포함)]
{payload_str}
"""


def extract_json_object(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    # 텍스트 앞뒤에 혹시 설명이 섞여 있으면 가장 바깥쪽 JSON 객체 추출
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


def extract_grounding_sources(data: dict[str, Any]) -> list[str]:
    cand = (data.get("candidates") or [{}])[0]
    gm = cand.get("groundingMetadata") or {}
    chunks = gm.get("groundingChunks") or []
    sources: list[str] = []
    seen = set()
    for ch in chunks:
        web = ch.get("web") or {}
        title = (web.get("title") or "").strip()
        uri = (web.get("uri") or "").strip()
        label = title or uri
        if label and label not in seen:
            seen.add(label)
            sources.append(label)
        if len(sources) >= 5:
            break
    return sources


def call_gemini(ctx: dict[str, Any]) -> dict[str, Any]:
    models_to_try = discover_gemini_models()
    last_err: Exception | None = None

    for model in models_to_try:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={GEMINI_API_KEY}"
        )

        # 1차: Google Search 실시간 뉴스 그라운딩(원인 심층 분석) -> 실패 시 2차: 순수 정량 JSON 모드
        for use_search in (True, False):
            prompt = build_user_prompt(ctx, use_search=use_search)
            body: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"maxOutputTokens": 8192},
            }
            if use_search:
                body["tools"] = [{"google_search": {}}]
            else:
                body["generationConfig"]["responseMimeType"] = "application/json"

            mode_label = "search+json" if use_search else "pure-json"
            try:
                res = requests.post(url, json=body, timeout=90)
                if res.status_code == 404:
                    raise requests.HTTPError(f"404 Not Found ({model})")
                if res.status_code == 429:
                    raise requests.HTTPError(f"429 Quota/RateLimit ({model}, {mode_label})")
                if res.status_code >= 400:
                    raise requests.HTTPError(f"HTTP {res.status_code} ({mode_label}): {res.text[:260]}")

                data = res.json()
                raw_text = extract_response_text(data)
                parsed = extract_json_object(raw_text)
                parsed["_model_used"] = model
                parsed["_grounded"] = use_search
                parsed["_sources"] = extract_grounding_sources(data) if use_search else []
                print(
                    f"[GEMINI] 심층 리포트 생성 완료 (model={model}, mode={mode_label}, sources={len(parsed['_sources'])})"
                )
                return parsed
            except Exception as e:
                last_err = e
                print(f"[WARN] Gemini 호출 실패 ({model}, {mode_label}): {e}")
                # 404나 429면 같은 모델로 재시도하지 않고 바로 다음 모델로 이동
                if "404" in str(e) or "429" in str(e):
                    break
                time.sleep(1.5)

    raise RuntimeError(f"모든 Gemini 모델 호출 실패: {last_err}")


# ---------------------------------------------------------------------------
# 3. 노션 DB 스키마 자동 구성 & 심층 1장 리포트 블록 빌드
# ---------------------------------------------------------------------------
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
    cleaned = str(text).strip().replace("**", "")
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

    story_lines = [str(x).replace("**", "").strip() for x in (report.get("story_3lines") or [])]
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

    blocks.append({"object": "block", "type": "divider", "divider": {}})

    sources = report.get("_sources") or []
    if sources:
        src_line = "참고 뉴스·검색 출처: " + " · ".join(sources[:5])
        blocks.append(
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": rt(src_line)},
            }
        )

    mode_tag = "실시간 뉴스 그라운딩" if report.get("_grounded") else "대시보드 정량 인과 분석"
    footer = (
        f"자동 생성: {ctx['generated_at_kst']} | 모델: {report.get('_model_used', '-')} ({mode_tag}) | "
        "본 리포트는 macro-dashboard 정량 데이터 및 시장 정보 요약 참고 자료이며 최종 투자 판단과 책임은 본인에게 있습니다."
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
