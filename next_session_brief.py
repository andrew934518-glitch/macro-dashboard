import json
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import yfinance as yf

KST = ZoneInfo("Asia/Seoul")
NY_TZ = ZoneInfo("America/New_York")

MACRO_JSON_PATH = Path("macro_data.json")
FX_JSON_PATH = Path("docs/data/fx_commodities.json")
KR_HTML_PATH = Path("docs/kr_volatility.html")
OUT_HTML_PATH = Path("docs/next_session_brief.html")

# 2026년 말 ~ 2027년 미국(NYSE) 공식 휴장일
US_HOLIDAYS = {
    date(2026, 12, 25),
    date(2027, 1, 1),   # New Year's Day
    date(2027, 1, 18),  # MLK Day
    date(2027, 2, 15),  # Washington's Birthday
    date(2027, 3, 26),  # Good Friday
    date(2027, 5, 31),  # Memorial Day
    date(2027, 6, 18),  # Juneteenth (Observed)
    date(2027, 7, 5),   # Independence Day (Observed)
    date(2027, 9, 6),   # Labor Day
    date(2027, 11, 25), # Thanksgiving Day
    date(2027, 12, 24), # Christmas Day (Observed)
}

# 2026년 말 ~ 2027년 한국(KRX) 공식 휴장일 (연말 휴장일·대체공휴일 포함)
KR_HOLIDAYS = {
    date(2026, 12, 25), # 성탄절
    date(2026, 12, 31), # 연말 휴장일
    date(2027, 1, 1),   # 신정
    date(2027, 2, 8),   # 설날 연휴
    date(2027, 2, 9),   # 설날 대체공휴일
    date(2027, 3, 1),   # 삼일절
    date(2027, 5, 3),   # 노동절 대체공휴일
    date(2027, 5, 5),   # 어린이날
    date(2027, 5, 13),  # 부처님오신날
    date(2027, 7, 19),  # 제헌절 대체공휴일
    date(2027, 8, 16),  # 광복절 대체공휴일
    date(2027, 9, 14),  # 추석 연휴
    date(2027, 9, 15),  # 추석
    date(2027, 9, 16),  # 추석 연휴
    date(2027, 10, 4),  # 개천절 대체공휴일
    date(2027, 10, 11), # 한글날 대체공휴일
    date(2027, 12, 27), # 성탄절 대체공휴일
    date(2027, 12, 31), # 연말 휴장일
}

# 새해 첫 개장일 등 정규장 10:00 개장 예외일
KR_LATE_OPEN_DATES = {
    date(2027, 1, 4): time(10, 0),
}


def fetch_series(symbol: str, period: str = "1y"):
    try:
        hist = yf.Ticker(symbol).history(period=period, auto_adjust=False)
        if hist is None or hist.empty or "Close" not in hist.columns:
            return None
        s = hist["Close"].dropna()
        if s.index.tz is not None:
            s.index = s.index.tz_localize(None)
        s.index = s.index.normalize()
        s = s[~s.index.duplicated(keep="last")]
        return s
    except Exception as e:
        print(f"yfinance fetch warning ({symbol}): {e}")
        return None


def load_kr_latest() -> dict:
    if not KR_HTML_PATH.exists():
        return {}
    text = KR_HTML_PATH.read_text(encoding="utf-8")
    m = re.search(r"const RAW = (\{.*?\});", text, re.S)
    if not m:
        return {}
    try:
        raw = json.loads(m.group(1))
    except json.JSONDecodeError:
        return {}
    latest = dict(raw.get("latest", {}))
    latest["has_vkospi"] = bool(raw.get("has_vkospi", False))
    return latest


def latest_valid(records: list[dict], key: str):
    for row in reversed(records):
        val = row.get(key)
        if val is not None:
            return val
    return None


def load_macro_latest() -> dict:
    if not MACRO_JSON_PATH.exists():
        return {}
    try:
        data = json.loads(MACRO_JSON_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"macro_data.json load warning: {e}")
        return {}

    us_macro = data.get("us_macro", [])
    if not us_macro:
        return {}

    return {
        "updated_at": data.get("updated_at", "N/A"),
        "date": us_macro[-1].get("date", "N/A"),
        "move": latest_valid(us_macro, "move"),
        "nfci": latest_valid(us_macro, "nfci"),
        "hy_spread": latest_valid(us_macro, "hy_spread"),
        "spread_10y2y": latest_valid(us_macro, "spread"),
        "us_kr_10y_diff": latest_valid(us_macro, "us_kr_10y_diff"),
    }


def pct_change_n(arr: list[float], n: int) -> float | None:
    if not arr or len(arr) <= n:
        return None
    prev = arr[-(n + 1)]
    curr = arr[-1]
    if prev in (None, 0) or curr is None:
        return None
    return round((curr / prev - 1.0) * 100.0, 2)


def load_fx_commodities() -> dict:
    if not FX_JSON_PATH.exists():
        return {}
    try:
        data = json.loads(FX_JSON_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"fx_commodities.json load warning: {e}")
        return {}

    kpi = data.get("kpi", {})
    series = data.get("series", {})
    return {
        "status": data.get("status", "UNKNOWN"),
        "as_of_date": data.get("as_of_date", "N/A"),
        "updated_kst": data.get("updated_kst", "N/A"),
        "dxy": kpi.get("dxy", {}).get("val"),
        "usdkrw": kpi.get("usdkrw", {}).get("val"),
        "usdkrw_1d": kpi.get("usdkrw", {}).get("chg"),
        "corr_20d": kpi.get("corr_krw_dxy_20d"),
        "copper_gold": kpi.get("copper_gold", {}).get("val"),
        "wti": kpi.get("wti", {}).get("val"),
        "usdkrw_5d": pct_change_n(series.get("usdkrw", []), 5),
        "usdkrw_20d": pct_change_n(series.get("usdkrw", []), 20),
        "dxy_20d": pct_change_n(series.get("dxy", []), 20),
        "cg_20d": pct_change_n(series.get("copper_gold", []), 20),
        "wti_20d": pct_change_n(series.get("wti", []), 20),
    }


def is_open_day(d: date, holidays: set[date]) -> bool:
    return d.weekday() < 5 and d not in holidays


def next_open_day(d: date, holidays: set[date]) -> date:
    cur = d + timedelta(days=1)
    while not is_open_day(cur, holidays):
        cur += timedelta(days=1)
    return cur


def prev_open_day(d: date, holidays: set[date]) -> date:
    cur = d - timedelta(days=1)
    while not is_open_day(cur, holidays):
        cur -= timedelta(days=1)
    return cur


def get_next_us_session(now_ny: datetime, us_data_date: date | None) -> date:
    today_ny = now_ny.date()
    if is_open_day(today_ny, US_HOLIDAYS) and now_ny.time() < time(9, 30):
        target = today_ny
    else:
        target = next_open_day(today_ny, US_HOLIDAYS)
    if us_data_date is not None and us_data_date >= target:
        target = next_open_day(us_data_date, US_HOLIDAYS)
    return target


def get_next_kr_session(now_kst: datetime, kr_data_date: date | None) -> tuple[date, str]:
    today_kr = now_kst.date()
    open_t = KR_LATE_OPEN_DATES.get(today_kr, time(9, 0))
    if is_open_day(today_kr, KR_HOLIDAYS) and now_kst.time() < open_t:
        target = today_kr
    else:
        target = next_open_day(today_kr, KR_HOLIDAYS)
    if kr_data_date is not None and kr_data_date >= target:
        target = next_open_day(kr_data_date, KR_HOLIDAYS)
    target_open = KR_LATE_OPEN_DATES.get(target, time(9, 0))
    return target, f"{target_open.strftime('%H:%M')} KST"


def get_expected_kr_latest_date(now_kst: datetime) -> date:
    today_kr = now_kst.date()
    if is_open_day(today_kr, KR_HOLIDAYS) and now_kst.time() >= time(16, 0):
        return today_kr
    return prev_open_day(today_kr, KR_HOLIDAYS)


def format_us_open_kst(us_date: date) -> str:
    ny_open = datetime.combine(us_date, time(9, 30), tzinfo=NY_TZ)
    kst_open = ny_open.astimezone(KST)
    tz_name = ny_open.tzname() or "ET"
    day_rel = "당일" if kst_open.date() == us_date else "익일"
    return f"{us_date} (09:30 {tz_name} / {day_rel} {kst_open.strftime('%H:%M')} KST)"


def evaluate_us_macro_flags(macro: dict, fx: dict) -> list[dict]:
    flags = []
    move = macro.get("move")
    nfci = macro.get("nfci")
    hy = macro.get("hy_spread")
    cg_20d = fx.get("cg_20d")
    wti_20d = fx.get("wti_20d")

    if move is not None:
        if move >= 120:
            flags.append({"level": "danger", "text": f"채권 변동성 경계 MOVE {move:.1f}"})
        elif move >= 100:
            flags.append({"level": "warn", "text": f"채권 변동성 주의 MOVE {move:.1f}"})

    if nfci is not None and nfci > 0:
        flags.append({"level": "danger", "text": f"금융여건 긴축 NFCI {nfci:+.2f}"})

    if hy is not None:
        if hy >= 5.0:
            flags.append({"level": "danger", "text": f"신용 경계 HY {hy:.2f}%"})
        elif hy >= 4.0:
            flags.append({"level": "warn", "text": f"신용 확대 HY {hy:.2f}%"})

    if cg_20d is not None and wti_20d is not None and cg_20d <= -3.0 and wti_20d >= 8.0:
        flags.append({
            "level": "danger",
            "text": f"스태그플레이션 경계 (구리/금 {cg_20d:+.1f}% · WTI {wti_20d:+.1f}%/20D)",
        })

    if fx.get("status") == "STALE":
        flags.append({"level": "warn", "text": "환율·원자재 데이터 지연(STALE)"})

    if not flags:
        m_txt = f"MOVE {move:.1f}" if move is not None else "MOVE N/A"
        n_txt = f"NFCI {nfci:+.2f}" if nfci is not None else "NFCI N/A"
        h_txt = f"HY {hy:.2f}%" if hy is not None else "HY N/A"
        flags.append({"level": "ok", "text": f"거시·신용 가드레일 정상 ({m_txt} · {n_txt} · {h_txt})"})

    return flags


def evaluate_kr_fx_flags(
    macro: dict,
    fx: dict,
    kr_data_date: date | None = None,
    expected_kr_date: date | None = None,
) -> list[dict]:
    flags = []
    corr = fx.get("corr_20d")
    krw_1d = fx.get("usdkrw_1d")
    krw_5d = fx.get("usdkrw_5d")
    krw_20d = fx.get("usdkrw_20d")
    diff_10y = macro.get("us_kr_10y_diff")

    if (krw_1d is not None and krw_1d >= 1.0) or (krw_5d is not None and krw_5d >= 1.5):
        chg_str = f"1D {krw_1d:+.2f}%" if krw_1d is not None else ""
        chg5_str = f"5D {krw_5d:+.2f}%" if krw_5d is not None else ""
        joined = " · ".join(x for x in (chg_str, chg5_str) if x)
        flags.append({"level": "danger", "text": f"원/달러 단기 급등 ({joined})"})

    if corr is not None and corr < 0.2:
        if krw_20d is not None and krw_20d >= 1.5:
            flags.append({
                "level": "danger",
                "text": f"원화 독자 약세 경계 (상관계수 {corr:.2f} · 20D {krw_20d:+.1f}%)",
            })
        elif krw_20d is not None and krw_20d <= -1.5:
            flags.append({
                "level": "info",
                "text": f"원화 독자 강세 탈동조화 (상관계수 {corr:.2f} · 20D {krw_20d:+.1f}%)",
            })
        else:
            flags.append({
                "level": "warn",
                "text": f"KRW-DXY 탈동조화 (상관계수 {corr:.2f} · 국내 수급 주도)",
            })

    if diff_10y is not None and diff_10y >= 1.8:
        flags.append({"level": "warn", "text": f"한·미 10Y 시장금리 역전 확대 (+{diff_10y:.2f}%p)"})

    if fx.get("status") == "STALE":
        flags.append({"level": "warn", "text": "환율·원자재 데이터 지연(STALE)"})

    if kr_data_date is not None and expected_kr_date is not None and kr_data_date < expected_kr_date:
        flags.append({"level": "warn", "text": f"국내 변동성 데이터 지연 (KR {kr_data_date})"})

    if not flags:
        c_txt = f"상관계수 {corr:.2f}" if corr is not None else "상관계수 N/A"
        d_txt = f"10Y차 {diff_10y:+.2f}%p" if diff_10y is not None else "10Y차 N/A"
        flags.append({"level": "ok", "text": f"환율·금리 전이 안정 ({c_txt} · {d_txt})"})

    return flags


def score_us_regime(
    vix_ratio: float | None,
    vix: float | None,
    vrp: float | None,
    skew: float | None,
    macro_flags: list[dict],
) -> dict:
    score = 50
    reasons = []
    if vix_ratio is not None:
        if vix_ratio < 0.90:
            score += 15
            reasons.append(f"기간구조 콘탱고({vix_ratio:.3f})")
        elif vix_ratio > 1.00:
            score -= 25
            reasons.append(f"백워데이션 경계({vix_ratio:.3f})")
        else:
            reasons.append(f"기간구조 중립({vix_ratio:.3f})")
    if vix is not None:
        if vix >= 25:
            score -= 20
            reasons.append(f"VIX 고변동({vix:.1f})")
        elif vix <= 18:
            score += 10
            reasons.append(f"VIX 안정({vix:.1f})")
    if vrp is not None and vrp < -10:
        score -= 10
        reasons.append(f"VRP 심화 역전({vrp:.1f}pt)")
    if skew is not None and skew >= 150:
        score -= 5
        reasons.append(f"꼬리헤지 수요({skew:.1f})")

    score = max(0, min(100, score))
    has_macro_danger = any(f["level"] == "danger" for f in macro_flags)

    if score >= 65:
        label, cls = "Risk-On (우호)", "ok"
        base = "콘탱고 유지 시 완만 상승·눌림 매수 우위"
        trigger = "VIX/VIX3M > 1.00 마감 또는 MOVE 120·NFCI 0 돌파 시 신규 진입 중단"
        rule = "목표 비중 100% 이내 운용, 갭상승 추격 매수 자제"
    elif score >= 45:
        label, cls = "Neutral (선별)", "warn"
        base = "방향성 탐색·종목/섹터 차별화 장세 — 변동성 재확대 여부 확인"
        trigger = "VIX 22 돌파 또는 기간구조 1.00 근접 시 위험자산 비중 축소"
        rule = "신규 진입 분할 접근, 방어 자산·현금 완충 비중 유지"
    else:
        label, cls = "Defensive (방어)", "danger"
        base = "옵션 변동성 급등·하방 경계 국면 — 급반등 되돌림 변동성 주의"
        trigger = "VIX/VIX3M < 0.95 복귀 및 VRP 정상화 확인 전까지 보수 대응"
        rule = "레버리지 전면 금지, 현금·단기채 비중 상향 및 헤지 유지"

    if has_macro_danger and cls == "ok":
        rule = "변동성은 우호적이나 거시·신용 경고등 점등 — 레버리지 자제 및 비중 상한 제한"

    return {
        "score": score,
        "label": label,
        "cls": cls,
        "summary": " · ".join(reasons) if reasons else "데이터 대기",
        "base": base,
        "trigger": trigger,
        "rule": rule,
        "flags": macro_flags,
    }


def score_kr_regime(kr: dict, fx: dict, fx_flags: list[dict]) -> dict:
    vk = kr.get("vkospi")
    kr_vrp = kr.get("kr_vrp")
    spread = kr.get("spread")
    usdkrw = kr.get("usdkrw") if kr.get("usdkrw") is not None else fx.get("usdkrw")
    fx_rv = kr.get("fx_rv")

    score = 50
    reasons = []
    if vk is not None:
        if vk >= 35:
            score -= 25
            reasons.append(f"VKOSPI 극단({vk:.1f})")
        elif vk >= 25:
            score -= 15
            reasons.append(f"VKOSPI 경계({vk:.1f})")
        elif vk < 18:
            score += 10
            reasons.append(f"VKOSPI 안정({vk:.1f})")
    if kr_vrp is not None and kr_vrp < -5:
        score -= 10
        reasons.append(f"KR VRP 역전({kr_vrp:.1f}pt)")
    if spread is not None and spread > 10:
        score -= 10
        reasons.append(f"KR-US 스프레드 확대(+{spread:.1f}%p)")
    if fx_rv is not None and fx_rv >= 10:
        score -= 5
        reasons.append(f"환율 변동성 경계({fx_rv:.1f}%)")

    score = max(0, min(100, score))
    fx_txt = f"{usdkrw:,.1f}" if isinstance(usdkrw, (int, float)) else "N/A"
    has_fx_danger = any(f["level"] == "danger" for f in fx_flags)

    if score >= 65:
        label, cls = "Risk-On (우호)", "ok"
        base = f"국내 변동성 안정 국면(FX {fx_txt}) — 외국인 수급·주도 업종 중심 대응"
        trigger = "VKOSPI 22 돌파 또는 원/달러 단기 급등 시 추격 매수 중단"
        rule = "목표 비중 이내 분할 운용, 만기·리밸런싱 일정 병행 점검"
    elif score >= 45:
        label, cls = "Neutral (선별)", "warn"
        base = f"국내 변동성 경계·박스권 국면(FX {fx_txt}) — 업종 선별 및 수급 확인 우선"
        trigger = "VKOSPI 25 상회 및 KR-US 스프레드 +10%p 확대 시 방어 전환"
        rule = "지수 추격 자제, 실적·수급 확인 종목 위주 제한적 접근"
    else:
        label, cls = "Stress / Guard (경계)", "danger"
        base = f"고변동 스트레스 국면(FX {fx_txt}) — 장중 변동성 축소·안정화 확인 우선"
        trigger = "VKOSPI 재급등 + 원/달러 동반 돌파 시 현금 비중 추가 상향"
        rule = "레버리지 제한, 지수 추격보다 분할·방어 비중 우선"

    if has_fx_danger and cls == "ok":
        rule = "변동성은 안정적이나 환율 경고등 점등 — 외국인 수급 이탈 여부 확인 전 비중 확대 보류"

    return {
        "score": score,
        "label": label,
        "cls": cls,
        "summary": " · ".join(reasons) if reasons else "데이터 대기",
        "base": base,
        "trigger": trigger,
        "rule": rule,
        "flags": fx_flags,
    }


def render_chips(flags: list[dict]) -> str:
    return "".join(f'<span class="chip chip-{f["level"]}">{f["text"]}</span>' for f in flags)


CSS = """
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: #191919; color: #e6e6e6;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans KR", sans-serif;
    padding: 12px;
  }
  .card {
    background: #202020; border: 1px solid #2e2e2e; border-radius: 10px; padding: 14px 16px;
  }
  .head {
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;
    margin-bottom: 12px;
  }
  .head h2 { font-size: 14px; font-weight: 700; color: #f3f3f3; }
  .meta { font-size: 11px; color: #8b949e; }
  .grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  .panel {
    background: #191919; border: 1px solid #2c2c2c; border-radius: 8px; padding: 12px 14px;
  }
  .top { display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 6px; }
  .mkt { font-size: 13px; font-weight: 700; color: #f3f3f3; }
  .score { font-size: 16px; font-weight: 700; font-family: ui-monospace, Menlo, monospace; }
  .badge { font-size: 11.5px; font-weight: 600; margin-bottom: 8px; }
  .line { font-size: 11.5px; color: #c9d1d9; line-height: 1.5; margin-top: 4px; }
  .muted { color: #8b949e; font-size: 11px; }
  .flags {
    display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; padding-top: 8px;
    border-top: 1px solid #2a2a2a;
  }
  .chip {
    font-size: 10.5px; font-weight: 600; padding: 3px 7px; border-radius: 4px; line-height: 1.3;
  }
  .chip-ok { background: rgba(46, 204, 113, 0.14); color: #56d364; border: 1px solid rgba(46, 204, 113, 0.25); }
  .chip-info { background: rgba(88, 166, 255, 0.14); color: #79c0ff; border: 1px solid rgba(88, 166, 255, 0.25); }
  .chip-warn { background: rgba(227, 179, 65, 0.16); color: #e3b341; border: 1px solid rgba(227, 179, 65, 0.3); }
  .chip-danger { background: rgba(255, 123, 114, 0.16); color: #ff7b72; border: 1px solid rgba(255, 123, 114, 0.35); }
  .ok { color: #58a6ff; }
  .warn { color: #e3b341; }
  .danger { color: #ff7b72; }
  @media (max-width: 720px) { .grid { grid-template-columns: 1fr; } }
"""


def main() -> None:
    now_kst = datetime.now(KST)
    now_ny = now_kst.astimezone(NY_TZ)

    vix_s = fetch_series("^VIX")
    vix3m_s = fetch_series("^VIX3M")
    skew_s = fetch_series("^SKEW")
    spx_s = fetch_series("^GSPC")

    vix = float(vix_s.iloc[-1]) if vix_s is not None and len(vix_s) else None
    vix3m = float(vix3m_s.iloc[-1]) if vix3m_s is not None and len(vix3m_s) else None
    skew = float(skew_s.iloc[-1]) if skew_s is not None and len(skew_s) else None

    vrp = None
    if vix is not None and spx_s is not None and len(spx_s) >= 22:
        rv20 = float(np.log(spx_s / spx_s.shift(1)).rolling(20).std().iloc[-1] * np.sqrt(252) * 100)
        vrp = vix - rv20

    vix_ratio = (vix / vix3m) if (vix is not None and vix3m and vix3m > 0) else None
    us_date = vix_s.index[-1].strftime("%Y-%m-%d") if vix_s is not None and len(vix_s) else "N/A"

    kr = load_kr_latest()
    kr_date = kr.get("date", "N/A")
    macro = load_macro_latest()
    fx = load_fx_commodities()

    us_base_d = datetime.strptime(us_date, "%Y-%m-%d").date() if us_date != "N/A" else None
    kr_base_d = datetime.strptime(kr_date, "%Y-%m-%d").date() if kr_date != "N/A" else None

    us_next_date = get_next_us_session(now_ny, us_base_d)
    kr_next_date, kr_open_label = get_next_kr_session(now_kst, kr_base_d)
    us_next_str = format_us_open_kst(us_next_date)
    kr_next_str = f"{kr_next_date} ({kr_open_label})"

    expected_kr_date = get_expected_kr_latest_date(now_kst)
    us_flags = evaluate_us_macro_flags(macro, fx)
    kr_flags = evaluate_kr_fx_flags(macro, fx, kr_base_d, expected_kr_date)

    us = score_us_regime(vix_ratio, vix, vrp, skew, us_flags)
    kr_b = score_kr_regime(kr, fx, kr_flags)
    now_str = now_kst.strftime("%Y-%m-%d %H:%M KST")
    fx_date = fx.get("as_of_date", "N/A")

    html = f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>다음 영업일 레짐 및 리스크 브리프</title>
<style>{CSS}</style>
</head>
<body>
  <div class="card">
    <div class="head">
      <h2>다음 영업일 레짐·가드레일 브리프 (룰 기반 · 확률 예측 아님)</h2>
      <div class="meta">다음 영업일 — 미장: {us_next_date} · 국장: {kr_next_date} | 데이터: US {us_date} / KR {kr_date} / FX {fx_date} | Updated: {now_str}</div>
    </div>
    <div class="grid">
      <div class="panel">
        <div class="top"><span class="mkt">미국장 (US Session)</span><span class="score {us['cls']}">{us['score']}/100</span></div>
        <div class="badge {us['cls']}">{us['label']}</div>
        <div class="line"><span class="muted">대상 영업일:</span> {us_next_str}</div>
        <div class="line"><span class="muted">신호:</span> {us['summary']}</div>
        <div class="line"><span class="muted">기본 시나리오:</span> {us['base']}</div>
        <div class="line"><span class="muted">전환 트리거:</span> {us['trigger']}</div>
        <div class="line"><span class="muted">가드레일:</span> {us['rule']}</div>
        <div class="flags">{render_chips(us['flags'])}</div>
      </div>
      <div class="panel">
        <div class="top"><span class="mkt">국내장 (KR Session)</span><span class="score {kr_b['cls']}">{kr_b['score']}/100</span></div>
        <div class="badge {kr_b['cls']}">{kr_b['label']}</div>
        <div class="line"><span class="muted">대상 영업일:</span> {kr_next_str}</div>
        <div class="line"><span class="muted">신호:</span> {kr_b['summary']}</div>
        <div class="line"><span class="muted">기본 시나리오:</span> {kr_b['base']}</div>
        <div class="line"><span class="muted">전환 트리거:</span> {kr_b['trigger']}</div>
        <div class="line"><span class="muted">가드레일:</span> {kr_b['rule']}</div>
        <div class="flags">{render_chips(kr_b['flags'])}</div>
      </div>
    </div>
  </div>
</body>
</html>
"""
    OUT_HTML_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_HTML_PATH.write_text(html, encoding="utf-8")
    print(f"Generated {OUT_HTML_PATH} (US={us['score']}, KR={kr_b['score']}, next_us={us_next_date}, next_kr={kr_next_date})")


if __name__ == "__main__":
    main()
