import io
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import yfinance as yf

KST = timezone(timedelta(hours=9))
FRED_API_KEY = os.environ.get("FRED_API_KEY", "").strip()
DATA_DIR = Path("docs/data")
JSON_PATH = DATA_DIR / "institutional_macro.json"
HTML_PATH = Path("docs/institutional_macro.html")

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "macro-dashboard-inst/1.1"})
RETRY_STATUS = {429, 500, 502, 503, 504}


def fetch_fred_csv(series_id: str, start_date: str) -> pd.Series:
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    res = SESSION.get(url, timeout=25)
    res.raise_for_status()
    df = pd.read_csv(io.StringIO(res.text))
    if df.shape[1] < 2:
        raise ValueError(f"Unexpected CSV format for {series_id}")
    dcol, vcol = df.columns[0], df.columns[1]
    df = df[df[dcol].astype(str) >= start_date]
    recs = {}
    for dt_v, v in zip(df[dcol], df[vcol]):
        sv = str(v).strip()
        if sv and sv != "." and sv.lower() != "nan":
            recs[str(dt_v).strip()] = float(sv)
    if not recs:
        raise ValueError(f"Empty CSV for {series_id}")
    s = pd.Series(recs, dtype=float, name=series_id)
    s.index = pd.to_datetime(s.index)
    return s.sort_index()


def fetch_fred(series_id: str, start_date: str, max_retries: int = 3) -> pd.Series:
    last_err = None
    if FRED_API_KEY:
        url = "https://api.stlouisfed.org/fred/series/observations"
        params = {
            "series_id": series_id,
            "api_key": FRED_API_KEY,
            "file_type": "json",
            "observation_start": start_date,
        }
        for attempt in range(1, max_retries + 1):
            try:
                res = SESSION.get(url, params=params, timeout=25)
                if res.status_code in RETRY_STATUS:
                    raise requests.HTTPError(f"HTTP {res.status_code}", response=res)
                res.raise_for_status()
                obs = res.json().get("observations", [])
                recs = {o["date"]: float(o["value"]) for o in obs if o.get("value") not in (".", "", None)}
                if not recs:
                    raise ValueError(f"No observations for {series_id}")
                s = pd.Series(recs, dtype=float, name=series_id)
                s.index = pd.to_datetime(s.index)
                time.sleep(0.15)
                return s.sort_index()
            except Exception as exc:
                last_err = exc
                if attempt < max_retries:
                    time.sleep(2 ** attempt)

    for attempt in range(1, 3):
        try:
            s = fetch_fred_csv(series_id, start_date)
            time.sleep(0.15)
            return s
        except Exception as exc:
            last_err = exc
            time.sleep(1.5)

    print(f"[WARN] FRED fetch failed ({series_id}): {last_err}")
    return pd.Series(dtype=float, name=series_id)


def fetch_yf_close(symbol: str, period: str = "6y") -> pd.Series:
    try:
        hist = yf.Ticker(symbol).history(period=period, auto_adjust=True)
        if hist is None or hist.empty or "Close" not in hist.columns:
            return pd.Series(dtype=float, name=symbol)
        s = hist["Close"].dropna().copy()
        idx = pd.to_datetime(s.index)
        if idx.tz is not None:
            idx = idx.tz_localize(None)
        s.index = idx.normalize()
        s = s[~s.index.duplicated(keep="last")].sort_index()
        s.name = symbol
        return s.astype(float)
    except Exception as exc:
        print(f"[WARN] yfinance fetch failed ({symbol}): {exc}")
        return pd.Series(dtype=float, name=symbol)


def pct_rank_last(s: pd.Series) -> int | None:
    s = s.dropna()
    if s.empty:
        return None
    return int(round(float((s <= s.iloc[-1]).mean() * 100.0)))


def safe_last(s: pd.Series, digits: int = 2) -> float | None:
    s = s.dropna()
    if s.empty:
        return None
    return round(float(s.iloc[-1]), digits)


def safe_at_offset(s: pd.Series, offset: int, digits: int = 2) -> float | None:
    s = s.dropna()
    if len(s) <= offset:
        return None
    return round(float(s.iloc[-(offset + 1)]), digits)


def to_clean_list(s: pd.Series, digits: int = 3) -> list:
    return [None if pd.isna(v) else round(float(v), digits) for v in s]


def rolling_zscore(s: pd.Series, win: int = 504, min_p: int = 120) -> pd.Series:
    mu = s.rolling(win, min_periods=min_p).mean()
    sd = s.rolling(win, min_periods=min_p).std().replace(0.0, np.nan)
    return ((s - mu) / sd).clip(-3.0, 3.0)


def classify_curve_regime(d2_bp: float | None, d10_bp: float | None) -> dict:
    if d2_bp is None or d10_bp is None:
        return {
            "name": "데이터 대기",
            "eng": "N/A",
            "cls": "warn",
            "desc": "수익률 곡선 변화량 산출 대기 중",
        }
    spr_chg = d10_bp - d2_bp
    if abs(spr_chg) < 4.0 and abs(d10_bp) < 6.0 and abs(d2_bp) < 6.0:
        return {
            "name": "박스권 보합 (Flat Shift)",
            "eng": "Range-Bound",
            "cls": "ok",
            "desc": "최근 20영업일 장·단기 금리 변동 미미 — FOMC·고용 지표 대기 국면",
        }
    if spr_chg >= 0:
        if d10_bp >= 0:
            return {
                "name": "베어 스티프닝 (Bear Steepening)",
                "eng": "Bear Steepening",
                "cls": "warn",
                "desc": "장기금리 상승이 커브 확대를 주도 — 재정적자·텀 프리미엄 또는 리플레이션 경계 (장기채·성장주 부담)",
            }
        return {
            "name": "불 스티프닝 (Bull Steepening)",
            "eng": "Bull Steepening",
            "cls": "danger",
            "desc": "단기금리 급락(인하 기대)이 커브 확대를 주도 — 경기 둔화·침체 전환 초기 경계 (장기채·현금 우호)",
        }
    else:
        if d2_bp >= 0:
            return {
                "name": "베어 플래트닝 (Bear Flattening)",
                "eng": "Bear Flattening",
                "cls": "warn",
                "desc": "단기금리 상승(연준 매파·인상 반영)이 커브 축소 주도 — 긴축 압박·달러 강세 구간",
            }
        return {
            "name": "불 플래트닝 (Bull Flattening)",
            "eng": "Bull Flattening",
            "cls": "ok",
            "desc": "장기금리 하락이 커브 축소 주도 — 물가 안도·금리 정점 기대 (성장주·채권 동반 우호)",
        }


def classify_reserves_status(res_t: float | None) -> dict:
    if res_t is None:
        return {"cls": "warn", "label": "데이터 대기", "short": "N/A"}
    if res_t < 2.50:
        return {"cls": "danger", "label": "희소 경보 (<$2.5T)", "short": "희소 경보"}
    if res_t < 2.80:
        return {"cls": "warn", "label": "임계 근접 (<$2.8T)", "short": "임계 근접"}
    return {"cls": "pos", "label": "풍부 (Ample ≥$2.8T)", "short": "풍부"}


def classify_backstop_status(total_b: float | None, chg_4w_b: float | None) -> dict:
    if total_b is None:
        return {"cls": "warn", "label": "데이터 대기", "short": "N/A"}
    if total_b >= 100.0 or (chg_4w_b is not None and chg_4w_b >= 50.0):
        return {"cls": "danger", "label": "긴급 유동성 경보 (≥$100B / 급증)", "short": "경색 경보"}
    if total_b >= 50.0 or (chg_4w_b is not None and chg_4w_b >= 25.0):
        return {"cls": "warn", "label": "창구 이용 확대 (주의)", "short": "이용 주의"}
    return {"cls": "pos", "label": "정상 (스트레스 부재)", "short": "정상"}


def classify_quadrant(g: float, i: float) -> dict:
    if g >= 0 and i >= 0:
        return {
            "code": "Q1",
            "name": "리플레이션 (성장↑ · 물가↑)",
            "cls": "warn",
            "favored": "원자재(DBC) · 에너지(XLE) · 금(GLD) · 경기민감주",
            "avoid": "장기국채(TLT) · 저마진 성장주",
            "portfolio_note": "채권 방어력 약화 구간 — Macro v1.1의 원자재·금과 DBMF/CTA 추세 분산이 핵심",
        }
    if g < 0 and i >= 0:
        return {
            "code": "Q2",
            "name": "스태그플레이션 (성장↓ · 물가↑)",
            "cls": "danger",
            "favored": "달러(UUP) · 단기채(SHY) · 금(GLD) · 필수소비(XLP)",
            "avoid": "주식 전반(SPY/QQQ) · 장기국채(TLT)",
            "portfolio_note": "주식·채권 동반 약세 위험 — 위성 개별주 신규 진입 축소, SHY·UUP·CTA 방어 최우선",
        }
    if g >= 0 and i < 0:
        return {
            "code": "Q3",
            "name": "골디락스 (성장↑ · 물가↓)",
            "cls": "ok",
            "favored": "미국 대형/기술주(SPY·QQQ) · 크레딧(HYG) · 중기채(IEF)",
            "avoid": "현금 과다 보유 · 인버스",
            "portfolio_note": "가장 우호적인 추세장 — TAA v2.2 주식 모멘텀 및 위성 혁신/병목 전략 100% 가동 적합",
        }
    return {
        "code": "Q4",
        "name": "침체·디스인플레 (성장↓ · 물가↓)",
        "cls": "info",
        "favored": "장기국채(TLT) · 중기국채(IEF) · 금(GLD) · 단기채(SHY)",
        "avoid": "경기민감주 · 하이일드(HYG) · 원자재(DBC)",
        "portfolio_note": "전통 채권 방어 복귀 구간 — TLT/IEF 듀레이션 방어력 회복, 경기민감 개별주 경계",
    }


def build_dataset() -> dict:
    now_kst = datetime.now(KST)
    start_5y = (now_kst - timedelta(days=365 * 5 + 90)).strftime("%Y-%m-%d")

    fred_ids = [
        "DGS3MO", "DGS2", "DGS5", "DGS10", "DGS30",
        "THREEFYTP10", "SOFR", "IORB",
        "WALCL", "WDTGAL", "RRPONTSYD",
        "WRESBAL",   # H.4.1 은행 지급준비금 (주간 평균, 백만 달러)
        "WLCFLL",    # H.4.1 연준 대출 창구 합계: 할인창구·긴급대출 등 (수요일 잔액, 백만 달러)
        "SWPT",      # H.4.1 중앙은행 달러 통화스왑 라인 (수요일 잔액, 백만 달러)
        "WORAL",     # H.4.1 연준 레포 공급: SRF 포함 (수요일 잔액, 백만 달러)
        "T10YIE", "ICSA",
    ]
    fred = {sid: fetch_fred(sid, start_5y) for sid in fred_ids}
    fred_ok = sum(1 for s in fred.values() if not s.empty)

    yf_syms = [
        "SPY", "TLT", "GLD", "UUP", "DBC", "DBMF",
        "RSP", "IWM", "XLY", "XLP", "HYG", "IEF", "TIP",
        "HG=F", "GC=F", "CL=F",
    ]
    mkt = {sym: fetch_yf_close(sym, period="6y") for sym in yf_syms}

    # --- A. 수익률 곡선 & 텀 프리미엄 ---
    curve_keys = ["DGS3MO", "DGS2", "DGS5", "DGS10", "DGS30"]
    curve_labels = ["3M", "2Y", "5Y", "10Y", "30Y"]
    curve_frames = [fred[k] for k in curve_keys if not fred[k].empty]
    if curve_frames:
        curve_df = pd.concat(curve_frames, axis=1, sort=True)
        curve_df = curve_df[curve_df.index.day_of_week < 5].ffill(limit=5)
    else:
        curve_df = pd.DataFrame(columns=curve_keys)
    for k in curve_keys:
        if k not in curve_df.columns:
            curve_df[k] = np.nan

    curve_now = [safe_last(curve_df[k], 2) for k in curve_keys]
    curve_1m = [safe_at_offset(curve_df[k], 21, 2) for k in curve_keys]
    curve_3m = [safe_at_offset(curve_df[k], 63, 2) for k in curve_keys]

    d2_now, d2_1m = curve_now[1], curve_1m[1]
    d10_now, d10_1m = curve_now[3], curve_1m[3]
    d2_chg_bp = round((d2_now - d2_1m) * 100.0, 1) if (d2_now is not None and d2_1m is not None) else None
    d10_chg_bp = round((d10_now - d10_1m) * 100.0, 1) if (d10_now is not None and d10_1m is not None) else None
    curve_regime = classify_curve_regime(d2_chg_bp, d10_chg_bp)

    spr_10_2 = (curve_df["DGS10"] - curve_df["DGS2"]).rename("SPR10_2")
    spr_10_3m = (curve_df["DGS10"] - curve_df["DGS3MO"]).rename("SPR10_3M")
    tp10 = fred["THREEFYTP10"].rename("TP10")

    tp_df = pd.concat([spr_10_2, spr_10_3m, tp10], axis=1, sort=True)
    if not tp_df.empty:
        tp_df = tp_df[tp_df.index.day_of_week < 5].ffill(limit=7)
        tp_2y = tp_df[tp_df.index >= (tp_df.index.max() - pd.DateOffset(years=2))]
    else:
        tp_2y = tp_df

    tp_now = safe_last(tp10, 2)
    tp_pct = pct_rank_last(tp10)
    tp_1m = safe_at_offset(tp10, 21, 2)
    tp_chg_bp = round((tp_now - tp_1m) * 100.0, 1) if (tp_now is not None and tp_1m is not None) else None

    # --- B. 자금 배관(SOFR - IORB) & H.4.1 유동성 분해 · 지급준비금 · 긴급 창구 ---
    if not fred["SOFR"].empty and not fred["IORB"].empty:
        plumb_df = pd.concat([fred["SOFR"], fred["IORB"]], axis=1, sort=True)
        plumb_df = plumb_df[plumb_df.index.day_of_week < 5].ffill(limit=5).dropna()
        plumb_df["SOFR_IORB_BP"] = (plumb_df["SOFR"] - plumb_df["IORB"]) * 100.0
    else:
        plumb_df = pd.DataFrame(columns=["SOFR_IORB_BP"])

    sofr_spr_now = safe_last(plumb_df["SOFR_IORB_BP"], 1) if not plumb_df.empty else None
    sofr_spr_pct = pct_rank_last(plumb_df["SOFR_IORB_BP"]) if not plumb_df.empty else None
    sofr_1y = plumb_df[plumb_df.index >= (plumb_df.index.max() - pd.DateOffset(years=1))] if not plumb_df.empty else plumb_df

    if not fred["WALCL"].empty and not fred["WDTGAL"].empty and not fred["RRPONTSYD"].empty:
        liq_raw = pd.concat([fred["WALCL"], fred["WDTGAL"], fred["RRPONTSYD"]], axis=1, sort=True)
        liq_raw = liq_raw[liq_raw.index.day_of_week < 5].ffill().dropna()
        liq_raw["WALCL_T"] = liq_raw["WALCL"] / 1_000_000.0
        liq_raw["TGA_T"] = liq_raw["WDTGAL"] / 1_000_000.0
        liq_raw["RRP_T"] = liq_raw["RRPONTSYD"] / 1_000.0
        liq_raw["NET_T"] = liq_raw["WALCL_T"] - liq_raw["TGA_T"] - liq_raw["RRP_T"]
        if not fred["WRESBAL"].empty:
            res_s = (fred["WRESBAL"] / 1_000_000.0).reindex(liq_raw.index).ffill()
            liq_raw["RES_T"] = res_s
        else:
            liq_raw["RES_T"] = np.nan
    else:
        liq_raw = pd.DataFrame(columns=["WALCL_T", "TGA_T", "RRP_T", "NET_T", "RES_T"])

    liq_1y = liq_raw[liq_raw.index >= (liq_raw.index.max() - pd.DateOffset(years=1))] if not liq_raw.empty else liq_raw

    def diff_b(df_src: pd.DataFrame, col: str, days: int, sign: float = 1.0, mult: float = 1000.0) -> float | None:
        if df_src.empty or col not in df_src.columns:
            return None
        s = df_src[col].dropna()
        if len(s) <= days:
            return None
        val = (float(s.iloc[-1]) - float(s.iloc[-(days + 1)])) * mult * sign
        return round(val, 1)

    reserves_now = safe_last(liq_raw["RES_T"], 3) if ("RES_T" in liq_raw.columns) else None
    reserves_4w_b = diff_b(liq_raw, "RES_T", 20, +1.0)
    reserves_13w_b = diff_b(liq_raw, "RES_T", 65, +1.0)
    reserves_status = classify_reserves_status(reserves_now)

    # H.4.1 긴급 유동성 창구 (연준 대출 WLCFLL + 통화스왑 SWPT + 레포공급 WORAL, 모두 백만 달러 → 십억 달러)
    bs_keys = ["WLCFLL", "SWPT", "WORAL"]
    bs_frames = [fred[k].rename(k) for k in bs_keys if not fred[k].empty]
    if bs_frames:
        bs_df = pd.concat(bs_frames, axis=1, sort=True)
        bs_df = bs_df[bs_df.index.day_of_week < 5].ffill()
        for k in bs_keys:
            if k not in bs_df.columns:
                bs_df[k] = 0.0
            else:
                bs_df[k] = bs_df[k].fillna(0.0)
        bs_df["LOANS_B"] = bs_df["WLCFLL"] / 1_000.0
        bs_df["SWAPS_B"] = bs_df["SWPT"] / 1_000.0
        bs_df["REPO_B"] = bs_df["WORAL"] / 1_000.0
        bs_df["TOTAL_B"] = bs_df["LOANS_B"] + bs_df["SWAPS_B"] + bs_df["REPO_B"]
    else:
        bs_df = pd.DataFrame(columns=["LOANS_B", "SWAPS_B", "REPO_B", "TOTAL_B"])

    bs_total_now = safe_last(bs_df["TOTAL_B"], 2) if not bs_df.empty else None
    bs_loans_now = safe_last(bs_df["LOANS_B"], 2) if not bs_df.empty else None
    bs_swaps_now = safe_last(bs_df["SWAPS_B"], 2) if not bs_df.empty else None
    bs_repo_now = safe_last(bs_df["REPO_B"], 2) if not bs_df.empty else None
    bs_total_4w = diff_b(bs_df, "TOTAL_B", 20, +1.0, mult=1.0)
    bs_loans_4w = diff_b(bs_df, "LOANS_B", 20, +1.0, mult=1.0)
    bs_swaps_4w = diff_b(bs_df, "SWAPS_B", 20, +1.0, mult=1.0)
    bs_repo_4w = diff_b(bs_df, "REPO_B", 20, +1.0, mult=1.0)
    backstop_status = classify_backstop_status(bs_total_now, bs_total_4w)

    if not sofr_1y.empty and not bs_df.empty:
        bs_on_sofr = bs_df["TOTAL_B"].reindex(sofr_1y.index).ffill()
    else:
        bs_on_sofr = pd.Series(dtype=float)

    bs_1y = bs_df[bs_df.index >= (bs_df.index.max() - pd.DateOffset(years=1))] if not bs_df.empty else bs_df

    liq_decomp = [
        {
            "name": "연준 총자산 (WALCL)",
            "level_t": safe_last(liq_raw["WALCL_T"], 3),
            "chg_4w_b": diff_b(liq_raw, "WALCL_T", 20, +1.0),
            "chg_13w_b": diff_b(liq_raw, "WALCL_T", 65, +1.0),
            "effect_4w_b": diff_b(liq_raw, "WALCL_T", 20, +1.0),
            "note": "자산 증가 = 유동성 공급(+)",
            "highlight": False,
        },
        {
            "name": "재무부 일반계정 (TGA)",
            "level_t": safe_last(liq_raw["TGA_T"], 3),
            "chg_4w_b": diff_b(liq_raw, "TGA_T", 20, +1.0),
            "chg_13w_b": diff_b(liq_raw, "TGA_T", 65, +1.0),
            "effect_4w_b": diff_b(liq_raw, "TGA_T", 20, -1.0),
            "note": "TGA 증가 = 시중 유동성 흡수(-)",
            "highlight": False,
        },
        {
            "name": "역레포 잔고 (ON RRP)",
            "level_t": safe_last(liq_raw["RRP_T"], 3),
            "chg_4w_b": diff_b(liq_raw, "RRP_T", 20, +1.0),
            "chg_13w_b": diff_b(liq_raw, "RRP_T", 65, +1.0),
            "effect_4w_b": diff_b(liq_raw, "RRP_T", 20, -1.0),
            "note": "RRP 감소 = 시중 유동성 방출(+)",
            "highlight": False,
        },
        {
            "name": "연준 순유동성 (Net Liq)",
            "level_t": safe_last(liq_raw["NET_T"], 3),
            "chg_4w_b": diff_b(liq_raw, "NET_T", 20, +1.0),
            "chg_13w_b": diff_b(liq_raw, "NET_T", 65, +1.0),
            "effect_4w_b": diff_b(liq_raw, "NET_T", 20, +1.0),
            "note": "WALCL − TGA − ON RRP",
            "highlight": True,
        },
        {
            "name": "은행 지급준비금 (WRESBAL)",
            "level_t": reserves_now,
            "chg_4w_b": reserves_4w_b,
            "chg_13w_b": reserves_13w_b,
            "effect_4w_b": reserves_4w_b,
            "note": f"H.4.1 은행 실제 완충 · {reserves_status['label']}",
            "highlight": True,
        },
    ]

    backstop_breakdown = [
        {
            "name": "연준 대출 (WLCFLL)",
            "level_b": bs_loans_now,
            "chg_4w_b": bs_loans_4w,
            "desc": "할인창구(Primary Credit) 및 긴급신용",
        },
        {
            "name": "달러 통화스왑 (SWPT)",
            "level_b": bs_swaps_now,
            "chg_4w_b": bs_swaps_4w,
            "desc": "해외 중앙은행 달러 경색 소방수",
        },
        {
            "name": "레포 공급 (WORAL)",
            "level_b": bs_repo_now,
            "chg_4w_b": bs_repo_4w,
            "desc": "스탠딩 레포(SRF) 등 단기 자금 공급",
        },
        {
            "name": "긴급창구 합계",
            "level_b": bs_total_now,
            "chg_4w_b": bs_total_4w,
            "desc": backstop_status["label"],
        },
    ]

    # --- C. 거시 4사분면 (Growth x Inflation, 최근 6개월 이동 궤적) ---
    base_idx = mkt["SPY"].index if not mkt["SPY"].empty else curve_df.index

    def aligned(s: pd.Series) -> pd.Series:
        if s.empty:
            return pd.Series(index=base_idx, dtype=float)
        return s.reindex(base_idx).ffill(limit=10)

    g_factors = {}
    if not mkt["HG=F"].empty and not mkt["GC=F"].empty:
        cg = aligned(mkt["HG=F"]) / aligned(mkt["GC=F"]).replace(0, np.nan)
        g_factors["구리/금 비율 (경기기대)"] = rolling_zscore(cg.pct_change(63))
    if not mkt["XLY"].empty and not mkt["XLP"].empty:
        cyc = aligned(mkt["XLY"]) / aligned(mkt["XLP"]).replace(0, np.nan)
        g_factors["XLY/XLP (소비사이클)"] = rolling_zscore(cyc.pct_change(63))
    if not mkt["HYG"].empty and not mkt["IEF"].empty:
        cred = aligned(mkt["HYG"]) / aligned(mkt["IEF"]).replace(0, np.nan)
        g_factors["HYG/IEF (신용선호)"] = rolling_zscore(cred.pct_change(63))
    if not fred["ICSA"].empty:
        icsa_4w = aligned(fred["ICSA"]).rolling(20, min_periods=5).mean()
        g_factors["실업수당 역수 (-ICSA)"] = rolling_zscore(-icsa_4w.pct_change(63))

    i_factors = {}
    if not fred["T10YIE"].empty:
        i_factors["10Y BEI (기대인플레)"] = rolling_zscore(aligned(fred["T10YIE"]).diff(63))
    if not mkt["TIP"].empty and not mkt["IEF"].empty:
        tip_r = aligned(mkt["TIP"]) / aligned(mkt["IEF"]).replace(0, np.nan)
        i_factors["TIP/IEF (물가채 상대)"] = rolling_zscore(tip_r.pct_change(63))
    if not mkt["CL=F"].empty:
        i_factors["WTI 원유 (에너지물가)"] = rolling_zscore(aligned(mkt["CL=F"]).pct_change(63))
    if not mkt["DBC"].empty:
        i_factors["DBC (광범위 원자재)"] = rolling_zscore(aligned(mkt["DBC"]).pct_change(63))

    g_df = pd.DataFrame(g_factors)
    i_df = pd.DataFrame(i_factors)
    g_score = g_df.mean(axis=1).ewm(span=10, min_periods=5).mean()
    i_score = i_df.mean(axis=1).ewm(span=10, min_periods=5).mean()
    quad_df = pd.concat([g_score.rename("G"), i_score.rename("I")], axis=1, sort=True).dropna()

    trail_points = []
    if not quad_df.empty:
        offsets = [126, 105, 84, 63, 42, 21, 0]
        labels_rel = ["6M전", "5M전", "4M전", "3M전", "2M전", "1M전", "현재"]
        for off, rel in zip(offsets, labels_rel):
            if len(quad_df) > off:
                row = quad_df.iloc[-(off + 1)]
                dt_s = quad_df.index[-(off + 1)].strftime("%Y-%m-%d")
                trail_points.append({
                    "date": dt_s,
                    "label": rel if off == 0 else dt_s[5:],
                    "g": round(float(row["G"]), 2),
                    "i": round(float(row["I"]), 2),
                })

    g_now = trail_points[-1]["g"] if trail_points else 0.0
    i_now = trail_points[-1]["i"] if trail_points else 0.0
    quad_info = classify_quadrant(g_now, i_now)

    factor_breakdown = {
        "growth": [
            {"name": k, "z": round(float(v.dropna().iloc[-1]), 2)}
            for k, v in g_factors.items() if not v.dropna().empty
        ],
        "inflation": [
            {"name": k, "z": round(float(v.dropna().iloc[-1]), 2)}
            for k, v in i_factors.items() if not v.dropna().empty
        ],
    }

    # --- D. 크로스애셋 상관관계 & 미국 시장 내부 폭(Breadth) ---
    ca_cols = ["SPY", "TLT", "GLD", "UUP", "DBC", "DBMF"]
    ca_frames = [mkt[c].rename(c) for c in ca_cols if not mkt[c].empty]
    ca_px = pd.concat(ca_frames, axis=1, sort=True).ffill(limit=3).dropna() if ca_frames else pd.DataFrame()
    ca_ret = np.log(ca_px / ca_px.shift(1)).dropna() if not ca_px.empty else pd.DataFrame()

    spy_tlt_corr60 = (
        ca_ret["SPY"].rolling(60).corr(ca_ret["TLT"]).rename("SPY_TLT")
        if ("SPY" in ca_ret.columns and "TLT" in ca_ret.columns)
        else pd.Series(dtype=float)
    )
    spy_gld_corr60 = (
        ca_ret["SPY"].rolling(60).corr(ca_ret["GLD"]).rename("SPY_GLD")
        if ("SPY" in ca_ret.columns and "GLD" in ca_ret.columns)
        else pd.Series(dtype=float)
    )

    rsp_spy = (
        (aligned(mkt["RSP"]) / aligned(mkt["SPY"])).rename("RSP_SPY")
        if (not mkt["RSP"].empty and not mkt["SPY"].empty)
        else pd.Series(dtype=float)
    )
    iwm_spy = (
        (aligned(mkt["IWM"]) / aligned(mkt["SPY"])).rename("IWM_SPY")
        if (not mkt["IWM"].empty and not mkt["SPY"].empty)
        else pd.Series(dtype=float)
    )

    breadth_df = pd.concat([spy_tlt_corr60, rsp_spy, iwm_spy], axis=1, sort=True).ffill(limit=3).dropna()
    breadth_1y = breadth_df[breadth_df.index >= (breadth_df.index.max() - pd.DateOffset(years=1))] if not breadth_df.empty else breadth_df

    if not breadth_1y.empty:
        rsp_idx = (breadth_1y["RSP_SPY"] / breadth_1y["RSP_SPY"].iloc[0]) * 100.0
        iwm_idx = (breadth_1y["IWM_SPY"] / breadth_1y["IWM_SPY"].iloc[0]) * 100.0
        rsp_20d = round(float((breadth_1y["RSP_SPY"].iloc[-1] / breadth_1y["RSP_SPY"].iloc[-21] - 1.0) * 100.0), 2) if len(breadth_1y) > 21 else None
        iwm_20d = round(float((breadth_1y["IWM_SPY"].iloc[-1] / breadth_1y["IWM_SPY"].iloc[-21] - 1.0) * 100.0), 2) if len(breadth_1y) > 21 else None
    else:
        rsp_idx = pd.Series(dtype=float)
        iwm_idx = pd.Series(dtype=float)
        rsp_20d = None
        iwm_20d = None

    corr_mat_df = ca_ret.tail(60).corr() if len(ca_ret) >= 30 else pd.DataFrame()
    avail_assets = [c for c in ca_cols if c in corr_mat_df.columns]
    corr_matrix = [
        [round(float(corr_mat_df.loc[r, c]), 2) for c in avail_assets]
        for r in avail_assets
    ]

    spy_tlt_now = safe_last(spy_tlt_corr60, 2)
    spy_gld_now = safe_last(spy_gld_corr60, 2)
    spy_dbmf_now = round(float(corr_mat_df.loc["SPY", "DBMF"]), 2) if ("SPY" in corr_mat_df.columns and "DBMF" in corr_mat_df.columns) else None

    as_of = base_idx.max().strftime("%Y-%m-%d") if len(base_idx) else now_kst.strftime("%Y-%m-%d")

    return {
        "as_of": as_of,
        "updated_kst": now_kst.strftime("%Y-%m-%d %H:%M KST"),
        "fred_ok": fred_ok,
        "fred_total": len(fred_ids),
        "kpi": {
            "curve_regime": curve_regime,
            "spr_10_2": safe_last(spr_10_2, 2),
            "spr_10_3m": safe_last(spr_10_3m, 2),
            "d2_chg_bp": d2_chg_bp,
            "d10_chg_bp": d10_chg_bp,
            "tp10": tp_now,
            "tp10_pct": tp_pct,
            "tp10_chg_bp": tp_chg_bp,
            "sofr_iorb_bp": sofr_spr_now,
            "sofr_iorb_pct": sofr_spr_pct,
            "net_liq_4w_b": diff_b(liq_raw, "NET_T", 20, +1.0),
            "reserves_t": reserves_now,
            "reserves_4w_b": reserves_4w_b,
            "reserves_status": reserves_status,
            "backstop_total_b": bs_total_now,
            "backstop_4w_b": bs_total_4w,
            "backstop_loans_b": bs_loans_now,
            "backstop_swaps_b": bs_swaps_now,
            "backstop_repo_b": bs_repo_now,
            "backstop_status": backstop_status,
            "quad": quad_info,
            "g_now": g_now,
            "i_now": i_now,
            "spy_tlt_60d": spy_tlt_now,
            "spy_gld_60d": spy_gld_now,
            "spy_dbmf_60d": spy_dbmf_now,
            "rsp_spy_20d": rsp_20d,
            "iwm_spy_20d": iwm_20d,
        },
        "curve": {
            "labels": curve_labels,
            "now": curve_now,
            "m1": curve_1m,
            "m3": curve_3m,
            "hist_dates": [d.strftime("%Y-%m-%d") for d in tp_2y.index],
            "tp10": to_clean_list(tp_2y["TP10"], 2) if "TP10" in tp_2y.columns else [],
            "spr10_2": to_clean_list(tp_2y["SPR10_2"], 2) if "SPR10_2" in tp_2y.columns else [],
            "spr10_3m": to_clean_list(tp_2y["SPR10_3M"], 2) if "SPR10_3M" in tp_2y.columns else [],
        },
        "plumbing": {
            "sofr_dates": [d.strftime("%Y-%m-%d") for d in sofr_1y.index],
            "sofr_iorb_bp": to_clean_list(sofr_1y["SOFR_IORB_BP"], 1) if not sofr_1y.empty else [],
            "sofr_backstop_b": to_clean_list(bs_on_sofr, 2) if not bs_on_sofr.empty else [],
            "liq_dates": [d.strftime("%Y-%m-%d") for d in liq_1y.index],
            "walcl_t": to_clean_list(liq_1y["WALCL_T"], 3) if not liq_1y.empty else [],
            "reserves_t": to_clean_list(liq_1y["RES_T"], 3) if ("RES_T" in liq_1y.columns and not liq_1y.empty) else [],
            "tga_t": to_clean_list(liq_1y["TGA_T"], 3) if not liq_1y.empty else [],
            "rrp_t": to_clean_list(liq_1y["RRP_T"], 3) if not liq_1y.empty else [],
            "backstop_dates": [d.strftime("%Y-%m-%d") for d in bs_1y.index],
            "backstop_total_b": to_clean_list(bs_1y["TOTAL_B"], 2) if not bs_1y.empty else [],
            "backstop_loans_b": to_clean_list(bs_1y["LOANS_B"], 2) if not bs_1y.empty else [],
            "backstop_swaps_b": to_clean_list(bs_1y["SWAPS_B"], 2) if not bs_1y.empty else [],
            "backstop_repo_b": to_clean_list(bs_1y["REPO_B"], 2) if not bs_1y.empty else [],
            "decomp": liq_decomp,
            "backstop_breakdown": backstop_breakdown,
        },
        "quadrant": {
            "trail": trail_points,
            "factors": factor_breakdown,
        },
        "cross_asset": {
            "dates": [d.strftime("%Y-%m-%d") for d in breadth_1y.index],
            "spy_tlt": to_clean_list(breadth_1y["SPY_TLT"], 2) if not breadth_1y.empty else [],
            "rsp_idx": to_clean_list(rsp_idx, 2),
            "iwm_idx": to_clean_list(iwm_idx, 2),
            "assets": avail_assets,
            "corr_matrix": corr_matrix,
        },
    }


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>기관 매크로 심화 모니터 (커브 · 배관 · 4사분면 · 크로스애셋)</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body {
    background: #191919;
    color: #e6e6e6;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans KR", sans-serif;
    padding: 10px;
    scrollbar-width: thin;
    scrollbar-color: #333 #191919;
  }
  .card {
    background: #202020;
    border: 1px solid #2e2e2e;
    border-radius: 10px;
    padding: 14px 16px;
  }
  .top-bar {
    display: flex; justify-content: space-between; align-items: center;
    flex-wrap: wrap; gap: 10px; margin-bottom: 10px;
  }
  .title-wrap h2 { font-size: 14.5px; font-weight: 700; color: #f3f4f6; }
  .meta { font-size: 11px; color: #8b949e; margin-top: 2px; }
  .tabs {
    display: inline-flex; flex-wrap: wrap; gap: 3px;
    background: #151515; border: 1px solid #2e2e2e; border-radius: 7px; padding: 3px;
  }
  .tab-btn {
    border: none; background: transparent; color: #9ca3af;
    font-size: 11px; font-weight: 600; padding: 5px 10px; border-radius: 5px; cursor: pointer;
  }
  .tab-btn.active { background: #2b4c7e; color: #ffffff; }
  .tab-btn:hover:not(.active) { color: #f3f4f6; }
  .diag-bar {
    background: #171717; border: 1px solid #2c2c2c; border-left: 3px solid #58a6ff;
    border-radius: 6px; padding: 8px 11px; margin-bottom: 10px;
    font-size: 11.5px; line-height: 1.48; color: #d1d5db;
  }
  .diag-bar.warn { border-left-color: #e3b341; }
  .diag-bar.danger { border-left-color: #ff7b72; }
  .diag-bar b { color: #f3f4f6; }
  .kpi-grid {
    display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 9px; margin-bottom: 12px;
  }
  .kpi {
    background: #191919; border: 1px solid #2c2c2c; border-radius: 8px; padding: 9px 11px;
  }
  .kpi-label { font-size: 10.5px; color: #8b949e; display: flex; justify-content: space-between; margin-bottom: 3px; }
  .kpi-tag { font-size: 9.5px; color: #6e7681; }
  .kpi-val { font-size: 15px; font-weight: 700; font-family: ui-monospace, Menlo, monospace; }
  .kpi-sub { font-size: 10.5px; margin-top: 3px; color: #9ca3af; }
  .ok { color: #58a6ff; }
  .pos { color: #3fb950; }
  .info { color: #a371f7; }
  .warn { color: #e3b341; }
  .danger { color: #ff7b72; }
  .pane { display: none; }
  .pane.active { display: block; }
  .grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  .panel {
    background: #191919; border: 1px solid #2c2c2c; border-radius: 8px; padding: 11px 12px;
  }
  .panel-title { font-size: 12px; font-weight: 600; color: #d1d5db; margin-bottom: 8px; }
  .chart-box { position: relative; height: 245px; width: 100%; }
  .chart-box.tall { height: 270px; }
  table { width: 100%; border-collapse: collapse; font-size: 11px; }
  th, td { padding: 6px 7px; border-bottom: 1px solid #292929; text-align: left; font-variant-numeric: tabular-nums; }
  th { color: #8b949e; font-weight: 600; font-size: 10.5px; }
  tr:last-child td { border-bottom: none; }
  tr.hl { background: rgba(88, 166, 255, 0.10); }
  tr.hl-res { background: rgba(63, 185, 80, 0.08); }
  .mono { font-family: ui-monospace, Menlo, monospace; }
  .hm-cell { text-align: center; font-family: ui-monospace, Menlo, monospace; font-weight: 700; border-radius: 3px; }
  .sub-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 8px; }
  .bs-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; margin-top: 8px; }
  .bs-box { background: #141414; border: 1px solid #282828; border-radius: 6px; padding: 7px 9px; }
  .bs-box.warn { border-color: rgba(227, 179, 65, 0.45); }
  .bs-box.danger { border-color: rgba(255, 123, 114, 0.55); background: rgba(255, 123, 114, 0.06); }
  .bs-name { font-size: 10px; color: #8b949e; display: flex; justify-content: space-between; }
  .bs-val { font-size: 13px; font-weight: 700; font-family: ui-monospace, Menlo, monospace; margin-top: 2px; }
  .bs-desc { font-size: 9.8px; color: #7d8590; margin-top: 2px; }
  .mini-box { background: #141414; border: 1px solid #282828; border-radius: 6px; padding: 7px 9px; }
  .mini-title { font-size: 10.5px; font-weight: 700; color: #9ca3af; margin-bottom: 4px; }
  .f-row { display: flex; justify-content: space-between; font-size: 10.5px; padding: 2px 0; color: #d1d5db; }
  .footnote { margin-top: 10px; font-size: 10.5px; color: #7d8590; line-height: 1.5; }
  @media (max-width: 820px) {
    .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .bs-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .grid-2 { grid-template-columns: 1fr; }
  }
</style>
</head>
<body>
  <div class="card">
    <div class="top-bar">
      <div class="title-wrap">
        <h2>기관 매크로 심화 모니터 (수익률 곡선 · 자금 배관 · 거시 4사분면 · 크로스애셋 상관)</h2>
        <div class="meta" id="metaLine"></div>
      </div>
      <div class="tabs">
        <button class="tab-btn active" data-tab="t-curve">① 커브 · 텀 프리미엄</button>
        <button class="tab-btn" data-tab="t-plumb">② 자금 배관 · H.4.1 유동성</button>
        <button class="tab-btn" data-tab="t-quad">③ 거시 4사분면 궤적</button>
        <button class="tab-btn" data-tab="t-cross">④ 크로스애셋 상관 · 시장 폭</button>
      </div>
    </div>

    <div class="diag-bar" id="diagBar"></div>
    <div class="kpi-grid" id="kpiGrid"></div>

    <div id="t-curve" class="pane active">
      <div class="grid-2">
        <div class="panel">
          <div class="panel-title">1. 미국 국채 수익률 곡선 스냅샷 (3M–30Y: 현재 vs 1개월 전 vs 3개월 전, %)</div>
          <div class="chart-box"><canvas id="curveSnapChart"></canvas></div>
        </div>
        <div class="panel">
          <div class="panel-title">2. 10Y 텀 프리미엄(좌, %) vs 장단기 스프레드 10Y-2Y · 10Y-3M(우, %p)</div>
          <div class="chart-box"><canvas id="tpHistChart"></canvas></div>
        </div>
      </div>
      <div class="footnote">
        ※ 커브 4국면 해석: <b>Bear Steepening</b>(장기금리↑·재정/텀프리미엄 경계) · <b>Bull Steepening</b>(단기금리↓·침체 인하 경계) · <b>Bear Flattening</b>(단기금리↑·연준 긴축) · <b>Bull Flattening</b>(장기금리↓·물가 안도) | 10Y 텀 프리미엄(Kim-Wright) 상승은 재정적자·국채 수급 리스크 반영
      </div>
    </div>

    <div id="t-plumb" class="pane">
      <div class="grid-2">
        <div class="panel">
          <div class="panel-title">1. 단기자금 스트레스 — SOFR − IORB(좌, bp) vs H.4.1 긴급창구 합계(우, $B)</div>
          <div class="chart-box"><canvas id="sofrChart"></canvas></div>
        </div>
        <div class="panel">
          <div class="panel-title">2. H.4.1 유동성 분해 — 총자산 · 지급준비금(좌, $T) vs TGA · ON RRP(우, $T)</div>
          <div class="chart-box"><canvas id="liqDecompChart"></canvas></div>
        </div>
      </div>
      <div class="panel" style="margin-top:10px;">
        <div class="panel-title">3. H.4.1 대차대조표 · 지급준비금 4주/13주 변화 &amp; 긴급 유동성 창구 감시</div>
        <table>
          <thead>
            <tr><th>항목</th><th>현재 잔액 ($T)</th><th>4주 잔액 변화 ($B)</th><th>13주 잔액 변화 ($B)</th><th>4주 유동성 영향</th><th>메커니즘</th></tr>
          </thead>
          <tbody id="liqTableBody"></tbody>
        </table>
        <div class="bs-grid" id="backstopGrid"></div>
      </div>
      <div class="footnote">
        ※ <b>H.4.1 경보 기준:</b> 은행 지급준비금(WRESBAL) $2.8T 하회 시 임계 근접(주의) · $2.5T 하회 시 희소 경보 | 연준 긴급창구(대출 WLCFLL + 통화스왑 SWPT + 레포 WORAL) 합계 $50B 이상(또는 4주 +$25B) 시 주의 · $100B 이상(또는 4주 +$50B) 시 경색 경보
      </div>
    </div>

    <div id="t-quad" class="pane">
      <div class="grid-2">
        <div class="panel">
          <div class="panel-title">1. 거시 4사분면 (Growth × Inflation) 최근 6개월 이동 궤적 (2년 롤링 Z-Score)</div>
          <div class="chart-box tall"><canvas id="quadChart"></canvas></div>
        </div>
        <div class="panel">
          <div class="panel-title">2. 4사분면별 유리 자산군 &amp; 내 포트폴리오 대응 매핑</div>
          <table>
            <thead>
              <tr><th>사분면</th><th>유리 자산군</th><th>취약 자산군</th></tr>
            </thead>
            <tbody id="quadTableBody"></tbody>
          </table>
          <div class="sub-grid" id="factorBoxes"></div>
        </div>
      </div>
      <div class="footnote">
        ※ 성장 축(X): 구리/금 · XLY/XLP · HYG/IEF · 신규실업수당 역수(-ICSA) 3개월 변화율 Z-Score 평균 | 물가 축(Y): 10Y BEI · TIP/IEF · WTI · DBC 3개월 변화율 Z-Score 평균 (10일 EMA 평활화)
      </div>
    </div>

    <div id="t-cross" class="pane">
      <div class="grid-2">
        <div class="panel">
          <div class="panel-title">1. SPY–TLT 60D 상관(좌, 음수=채권방어 작동) vs 시장 폭 RSP/SPY · IWM/SPY(우, 100=1년전)</div>
          <div class="chart-box tall"><canvas id="breadthChart"></canvas></div>
        </div>
        <div class="panel">
          <div class="panel-title">2. 핵심 6자산 60영업일 일간수익률 상관계수 히트맵 (TAA + Macro + DBMF)</div>
          <table id="heatmapTable"></table>
          <div class="footnote" id="crossNote" style="margin-top:10px;"></div>
        </div>
      </div>
    </div>
  </div>

<script>
const RAW = __DATA_JSON__;
const charts = {};

const hLinePlugin = {
  id: 'hLinePlugin',
  afterDatasetsDraw(c, args, opts) {
    if (!opts || !opts.lines) return;
    const { ctx, chartArea: { left, right, top, bottom }, scales } = c;
    opts.lines.forEach(line => {
      const sc = scales[line.scaleId || 'y'];
      if (!sc) return;
      const y = sc.getPixelForValue(line.value);
      if (y < top || y > bottom) return;
      ctx.save();
      ctx.beginPath();
      ctx.setLineDash([5, 4]);
      ctx.strokeStyle = line.color || '#ff7b72';
      ctx.lineWidth = 1.1;
      ctx.moveTo(left, y);
      ctx.lineTo(right, y);
      ctx.stroke();
      ctx.restore();
    });
  }
};

const quadBgPlugin = {
  id: 'quadBgPlugin',
  beforeDatasetsDraw(c) {
    const { ctx, chartArea: { left, right, top, bottom }, scales: { x, y } } = c;
    const x0 = x.getPixelForValue(0);
    const y0 = y.getPixelForValue(0);
    ctx.save();
    ctx.fillStyle = 'rgba(227, 179, 65, 0.07)';
    ctx.fillRect(x0, top, right - x0, y0 - top);
    ctx.fillStyle = 'rgba(255, 123, 114, 0.08)';
    ctx.fillRect(left, top, x0 - left, y0 - top);
    ctx.fillStyle = 'rgba(63, 185, 80, 0.08)';
    ctx.fillRect(x0, y0, right - x0, bottom - y0);
    ctx.fillStyle = 'rgba(88, 166, 255, 0.07)';
    ctx.fillRect(left, y0, x0 - left, bottom - y0);

    ctx.strokeStyle = 'rgba(255,255,255,0.22)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x0, top); ctx.lineTo(x0, bottom);
    ctx.moveTo(left, y0); ctx.lineTo(right, y0);
    ctx.stroke();

    ctx.font = '600 10.5px sans-serif';
    ctx.fillStyle = 'rgba(227, 179, 65, 0.85)';
    ctx.fillText('Q1 리플레이션 (성장↑·물가↑)', x0 + 8, top + 16);
    ctx.fillStyle = 'rgba(255, 123, 114, 0.85)';
    ctx.fillText('Q2 스태그플레이션 (성장↓·물가↑)', left + 8, top + 16);
    ctx.fillStyle = 'rgba(63, 185, 80, 0.90)';
    ctx.fillText('Q3 골디락스 (성장↑·물가↓)', x0 + 8, bottom - 8);
    ctx.fillStyle = 'rgba(121, 192, 255, 0.85)';
    ctx.fillText('Q4 침체·디스인플레 (성장↓·물가↓)', left + 8, bottom - 8);
    ctx.restore();
  },
  afterDatasetsDraw(c) {
    const pts = RAW.quadrant.trail;
    if (!pts || !pts.length) return;
    const { ctx, scales: { x, y } } = c;
    ctx.save();
    ctx.font = '600 10px ui-monospace, Menlo, monospace';
    pts.forEach((p, idx) => {
      const px = x.getPixelForValue(p.g);
      const py = y.getPixelForValue(p.i);
      const isLast = idx === pts.length - 1;
      ctx.fillStyle = isLast ? '#ffffff' : '#9ca3af';
      ctx.fillText(p.label, px + 7, py - 5);
    });
    ctx.restore();
  }
};

function fmtSigned(v, unit = '', digits = 1) {
  if (v === null || v === undefined) return 'N/A';
  return `${v >= 0 ? '+' : ''}${Number(v).toFixed(digits)}${unit}`;
}

function renderTop() {
  const K = RAW.kpi;
  document.getElementById('metaLine').textContent =
    `기준일: ${RAW.as_of} | Updated: ${RAW.updated_kst} | 소스: FRED ${RAW.fred_ok}/${RAW.fred_total} (H.4.1 포함) + yfinance`;

  const sofrTxt = K.sofr_iorb_bp === null ? 'SOFR N/A'
    : K.sofr_iorb_bp >= 10 ? `단기자금 경색 경보(SOFR-IORB ${fmtSigned(K.sofr_iorb_bp, 'bp')})`
    : K.sofr_iorb_bp > 0 ? `단기자금 소폭 타이트(${fmtSigned(K.sofr_iorb_bp, 'bp')})`
    : `단기자금 배관 정상(${fmtSigned(K.sofr_iorb_bp, 'bp')})`;

  const resTxt = K.reserves_t === null ? ''
    : ` · 지준 $${K.reserves_t.toFixed(2)}T(${K.reserves_status.short})`;

  const bsTxt = K.backstop_total_b === null ? ''
    : ` · 긴급창구 $${K.backstop_total_b.toFixed(1)}B(${K.backstop_status.short})`;

  const bondTxt = K.spy_tlt_60d === null ? ''
    : K.spy_tlt_60d >= 0.25 ? `SPY-TLT 상관 ${fmtSigned(K.spy_tlt_60d, '', 2)}(채권 방패 약화 · 금/CTA 분산 필수)`
    : K.spy_tlt_60d <= -0.15 ? `SPY-TLT 상관 ${fmtSigned(K.spy_tlt_60d, '', 2)}(전통 채권 방어 정상 작동)`
    : `SPY-TLT 상관 ${fmtSigned(K.spy_tlt_60d, '', 2)}(중립 전환 구간)`;

  const isPlumbDanger = (K.sofr_iorb_bp !== null && K.sofr_iorb_bp >= 10)
    || (K.reserves_status && K.reserves_status.cls === 'danger')
    || (K.backstop_status && K.backstop_status.cls === 'danger');
  const isPlumbWarn = (K.sofr_iorb_bp !== null && K.sofr_iorb_bp > 0)
    || (K.reserves_status && K.reserves_status.cls === 'warn')
    || (K.backstop_status && K.backstop_status.cls === 'warn');

  const sev = (K.quad.cls === 'danger' || isPlumbDanger) ? 'danger'
    : (K.quad.cls === 'warn' || K.curve_regime.cls === 'warn' || isPlumbWarn) ? 'warn' : 'ok';

  const bar = document.getElementById('diagBar');
  bar.className = 'diag-bar ' + sev;
  bar.innerHTML =
    `<b>기관 종합 진단 · [${K.quad.code} ${K.quad.name}]</b> · 커브: <b>${K.curve_regime.eng}</b> · ${sofrTxt}${resTxt}${bsTxt} · ${bondTxt}<br>` +
    `<span style="color:#9ca3af;">포트폴리오 함의: ${K.quad.portfolio_note}</span>`;

  const sofrCls = isPlumbDanger ? 'danger' : isPlumbWarn ? 'warn' : (K.sofr_iorb_bp === null ? 'warn' : 'pos');
  const bondCls = K.spy_tlt_60d === null ? 'warn' : K.spy_tlt_60d >= 0.25 ? 'danger' : K.spy_tlt_60d <= -0.15 ? 'pos' : 'ok';
  const breadthTxt = K.rsp_spy_20d === null ? '' : ` · RSP/SPY 20D ${fmtSigned(K.rsp_spy_20d, '%')}`;

  const plumbTag = K.reserves_t !== null
    ? `지준 $${K.reserves_t.toFixed(2)}T (${K.reserves_status.short})`
    : (K.sofr_iorb_pct !== null ? `5Y ${K.sofr_iorb_pct}%` : '');

  const plumbSub = `순유동성 4W ${fmtSigned(K.net_liq_4w_b, 'B', 0)}`
    + (K.backstop_total_b !== null ? ` · 창구 $${K.backstop_total_b.toFixed(1)}B(${K.backstop_status.short})` : '');

  const kpis = [
    {
      label: '커브 국면 (10Y-2Y · TP10)',
      tag: K.tp10_pct !== null ? `TP 5Y ${K.tp10_pct}%` : '',
      val: K.curve_regime.eng,
      sub: `10Y-2Y ${fmtSigned(K.spr_10_2, '%p', 2)} · TP10 ${K.tp10 !== null ? K.tp10.toFixed(2) + '%' : 'N/A'} (${fmtSigned(K.tp10_chg_bp, 'bp')}/1M)`,
      cls: K.curve_regime.cls,
    },
    {
      label: '자금 배관 (SOFR − IORB)',
      tag: plumbTag,
      val: K.sofr_iorb_bp !== null ? fmtSigned(K.sofr_iorb_bp, 'bp', 1) : 'N/A',
      sub: plumbSub,
      cls: sofrCls,
    },
    {
      label: '거시 4사분면 (G × I)',
      tag: `G ${fmtSigned(K.g_now, 'σ')} · I ${fmtSigned(K.i_now, 'σ')}`,
      val: `${K.quad.code} · ${K.quad.name.split(' ')[0]}`,
      sub: `유리: ${K.quad.favored.split('·')[0].trim()} · ${(K.quad.favored.split('·')[1] || '').trim()}`,
      cls: K.quad.cls,
    },
    {
      label: '채권 방어력 (SPY–TLT 60D)',
      tag: K.spy_dbmf_60d !== null ? `DBMF ${fmtSigned(K.spy_dbmf_60d, '', 2)}` : '',
      val: K.spy_tlt_60d !== null ? fmtSigned(K.spy_tlt_60d, '', 2) : 'N/A',
      sub: (K.spy_tlt_60d !== null && K.spy_tlt_60d >= 0.25 ? '채권 방패 약화' : K.spy_tlt_60d <= -0.15 ? '채권 방어 작동' : '상관 중립') + breadthTxt,
      cls: bondCls,
    },
  ];

  document.getElementById('kpiGrid').innerHTML = kpis.map(k => `
    <div class="kpi">
      <div class="kpi-label"><span>${k.label}</span><span class="kpi-tag">${k.tag}</span></div>
      <div class="kpi-val ${k.cls}">${k.val}</div>
      <div class="kpi-sub">${k.sub}</div>
    </div>
  `).join('');
}

function initCurveTab() {
  const C = RAW.curve;
  charts.curveSnap = new Chart(document.getElementById('curveSnapChart'), {
    type: 'line',
    data: {
      labels: C.labels,
      datasets: [
        { label: '현재 (%)', data: C.now, borderColor: '#58a6ff', backgroundColor: 'rgba(88,166,255,0.12)', borderWidth: 2.3, pointRadius: 4, tension: 0.2, fill: true },
        { label: '1개월 전 (%)', data: C.m1, borderColor: '#e3b341', borderWidth: 1.6, borderDash: [5, 4], pointRadius: 2.5, tension: 0.2 },
        { label: '3개월 전 (%)', data: C.m3, borderColor: '#8b949e', borderWidth: 1.3, borderDash: [2, 3], pointRadius: 2, tension: 0.2 },
      ]
    },
    options: {
      responsive: true, maintainAspectRatio: false, interaction: { mode: 'index', intersect: false },
      plugins: { legend: { labels: { color: '#c9d1d9', boxWidth: 11, font: { size: 10.5 } } } },
      scales: {
        x: { ticks: { color: '#c9d1d9', font: { size: 11 } }, grid: { color: 'rgba(255,255,255,0.05)' } },
        y: { ticks: { color: '#8b949e', font: { size: 10.5 }, callback: v => v.toFixed(1) + '%' }, grid: { color: 'rgba(255,255,255,0.06)' } }
      }
    }
  });

  charts.tpHist = new Chart(document.getElementById('tpHistChart'), {
    type: 'line',
    data: {
      labels: C.hist_dates,
      datasets: [
        { label: '10Y 텀 프리미엄 (좌, %)', data: C.tp10, yAxisID: 'y', borderColor: '#a371f7', backgroundColor: 'rgba(163,113,247,0.10)', borderWidth: 1.9, pointRadius: 0, fill: true, spanGaps: true },
        { label: '10Y-2Y (우, %p)', data: C.spr10_2, yAxisID: 'y1', borderColor: '#3fb950', borderWidth: 1.5, pointRadius: 0, spanGaps: true },
        { label: '10Y-3M (우, %p)', data: C.spr10_3m, yAxisID: 'y1', borderColor: '#e3b341', borderWidth: 1.3, borderDash: [3, 3], pointRadius: 0, spanGaps: true },
      ]
    },
    options: {
      responsive: true, maintainAspectRatio: false, interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { labels: { color: '#c9d1d9', boxWidth: 11, font: { size: 10.5 } } },
        hLinePlugin: { lines: [{ value: 0, color: '#ff7b72', scaleId: 'y1' }] }
      },
      scales: {
        x: { ticks: { color: '#8b949e', maxTicksLimit: 7, font: { size: 10 } }, grid: { color: 'rgba(255,255,255,0.04)' } },
        y: { position: 'left', ticks: { color: '#a371f7', font: { size: 10 } }, grid: { color: 'rgba(255,255,255,0.06)' } },
        y1: { position: 'right', ticks: { color: '#3fb950', font: { size: 10 } }, grid: { drawOnChartArea: false } },
      }
    },
    plugins: [hLinePlugin]
  });
}

function initPlumbingTab() {
  const P = RAW.plumbing;
  const sofrDatasets = [
    {
      label: 'SOFR − IORB (좌, bp)',
      data: P.sofr_iorb_bp,
      yAxisID: 'y',
      borderColor: '#38bdf8',
      backgroundColor: 'rgba(56, 189, 248, 0.12)',
      borderWidth: 1.8, pointRadius: 0, fill: true, spanGaps: true
    }
  ];
  if (P.sofr_backstop_b && P.sofr_backstop_b.length) {
    sofrDatasets.push({
      label: 'H.4.1 긴급창구 합계 (우, $B)',
      data: P.sofr_backstop_b,
      yAxisID: 'y1',
      borderColor: '#f97316',
      backgroundColor: 'rgba(249, 115, 22, 0.12)',
      borderWidth: 1.5, borderDash: [3, 2], pointRadius: 0, fill: false, spanGaps: true
    });
  }

  charts.sofr = new Chart(document.getElementById('sofrChart'), {
    type: 'line',
    data: {
      labels: P.sofr_dates,
      datasets: sofrDatasets
    },
    options: {
      responsive: true, maintainAspectRatio: false, interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { labels: { color: '#c9d1d9', boxWidth: 11, font: { size: 10.5 } } },
        hLinePlugin: { lines: [{ value: 0, color: '#e3b341', scaleId: 'y' }, { value: 10, color: '#ff7b72', scaleId: 'y' }] }
      },
      scales: {
        x: { ticks: { color: '#8b949e', maxTicksLimit: 7, font: { size: 10 } }, grid: { color: 'rgba(255,255,255,0.04)' } },
        y: { position: 'left', ticks: { color: '#38bdf8', font: { size: 10 }, callback: v => v + 'bp' }, grid: { color: 'rgba(255,255,255,0.06)' } },
        y1: { position: 'right', suggestedMin: 0, suggestedMax: 50, ticks: { color: '#f97316', font: { size: 10 }, callback: v => '$' + v + 'B' }, grid: { drawOnChartArea: false } }
      }
    },
    plugins: [hLinePlugin]
  });

  const liqDatasets = [
    { label: '연준 총자산 WALCL (좌, $T)', data: P.walcl_t, yAxisID: 'y', borderColor: '#58a6ff', borderWidth: 1.9, pointRadius: 0, spanGaps: true },
  ];
  if (P.reserves_t && P.reserves_t.length) {
    liqDatasets.push({
      label: '은행 지급준비금 WRESBAL (좌, $T)',
      data: P.reserves_t,
      yAxisID: 'y',
      borderColor: '#3fb950',
      backgroundColor: 'rgba(63, 185, 80, 0.08)',
      borderWidth: 1.9, pointRadius: 0, fill: true, spanGaps: true
    });
  }
  liqDatasets.push(
    { label: '재무부 TGA (우, $T)', data: P.tga_t, yAxisID: 'y1', borderColor: '#f87171', borderWidth: 1.5, pointRadius: 0, spanGaps: true },
    { label: '역레포 ON RRP (우, $T)', data: P.rrp_t, yAxisID: 'y1', borderColor: '#fbbf24', borderWidth: 1.4, borderDash: [4, 3], pointRadius: 0, spanGaps: true }
  );

  charts.liqDecomp = new Chart(document.getElementById('liqDecompChart'), {
    type: 'line',
    data: {
      labels: P.liq_dates,
      datasets: liqDatasets
    },
    options: {
      responsive: true, maintainAspectRatio: false, interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { labels: { color: '#c9d1d9', boxWidth: 11, font: { size: 10 } } },
        hLinePlugin: { lines: [{ value: 2.8, color: '#e3b341', scaleId: 'y' }] }
      },
      scales: {
        x: { ticks: { color: '#8b949e', maxTicksLimit: 7, font: { size: 10 } }, grid: { color: 'rgba(255,255,255,0.04)' } },
        y: { position: 'left', ticks: { color: '#58a6ff', font: { size: 10 }, callback: v => '$' + v.toFixed(1) + 'T' }, grid: { color: 'rgba(255,255,255,0.06)' } },
        y1: { position: 'right', ticks: { color: '#fbbf24', font: { size: 10 }, callback: v => '$' + v.toFixed(2) + 'T' }, grid: { drawOnChartArea: false } },
      }
    },
    plugins: [hLinePlugin]
  });

  document.getElementById('liqTableBody').innerHTML = P.decomp.map((r, i) => {
    const effCls = r.effect_4w_b === null ? '' : r.effect_4w_b >= 0 ? 'pos' : 'danger';
    const effTxt = r.effect_4w_b === null ? 'N/A' : (r.effect_4w_b >= 0 ? `공급 +$${r.effect_4w_b.toFixed(1)}B` : `흡수 -$${Math.abs(r.effect_4w_b).toFixed(1)}B`);
    const rowCls = i === 3 ? 'hl' : (i === 4 ? 'hl-res' : '');
    return `<tr class="${rowCls}">
      <td><b>${r.name}</b></td>
      <td class="mono">${r.level_t !== null ? '$' + r.level_t.toFixed(3) + 'T' : 'N/A'}</td>
      <td class="mono">${fmtSigned(r.chg_4w_b, 'B', 1)}</td>
      <td class="mono">${fmtSigned(r.chg_13w_b, 'B', 1)}</td>
      <td class="mono ${effCls}"><b>${effTxt}</b></td>
      <td style="color:#9ca3af;">${r.note}</td>
    </tr>`;
  }).join('');

  const bsStatus = RAW.kpi.backstop_status || { cls: 'pos', label: '정상' };
  document.getElementById('backstopGrid').innerHTML = (P.backstop_breakdown || []).map((b, idx) => {
    const isTotal = idx === 3;
    const boxCls = isTotal && (bsStatus.cls === 'warn' || bsStatus.cls === 'danger') ? bsStatus.cls : '';
    const valCls = isTotal ? bsStatus.cls : (b.level_b !== null && b.level_b >= 30 ? 'warn' : 'ok');
    const chgTxt = b.chg_4w_b !== null ? `4W ${fmtSigned(b.chg_4w_b, 'B', 1)}` : '4W N/A';
    return `<div class="bs-box ${boxCls}">
      <div class="bs-name"><span>${b.name}</span><span class="mono">${chgTxt}</span></div>
      <div class="bs-val ${valCls}">${b.level_b !== null ? '$' + b.level_b.toFixed(2) + 'B' : 'N/A'}</div>
      <div class="bs-desc">${b.desc}</div>
    </div>`;
  }).join('');
}

function initQuadTab() {
  const pts = RAW.quadrant.trail;
  const maxAbs = Math.max(1.8, ...pts.flatMap(p => [Math.abs(p.g), Math.abs(p.i)])) + 0.35;
  const lim = Math.min(3.2, Math.ceil(maxAbs * 2) / 2);

  charts.quad = new Chart(document.getElementById('quadChart'), {
    type: 'scatter',
    data: {
      datasets: [{
        label: '6개월 이동 궤적',
        data: pts.map(p => ({ x: p.g, y: p.i })),
        showLine: true,
        borderColor: '#79c0ff',
        borderWidth: 2,
        pointRadius: pts.map((_, idx) => idx === pts.length - 1 ? 7 : 3 + idx * 0.5),
        pointBackgroundColor: pts.map((_, idx) => idx === pts.length - 1 ? '#ffffff' : '#58a6ff'),
        pointBorderColor: pts.map((_, idx) => idx === pts.length - 1 ? '#ff7b72' : '#79c0ff'),
        pointBorderWidth: pts.map((_, idx) => idx === pts.length - 1 ? 2.5 : 1),
      }]
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            label: (ctx) => {
              const p = pts[ctx.dataIndex];
              return `${p.date} (${p.label}): 성장 ${fmtSigned(p.g, 'σ', 2)} · 물가 ${fmtSigned(p.i, 'σ', 2)}`;
            }
          }
        }
      },
      scales: {
        x: {
          min: -lim, max: lim,
          title: { display: true, text: '성장 모멘텀 Z-Score (← 둔화 | 확장 →)', color: '#9ca3af', font: { size: 10.5 } },
          ticks: { color: '#8b949e', font: { size: 10 } },
          grid: { color: 'rgba(255,255,255,0.04)' }
        },
        y: {
          min: -lim, max: lim,
          title: { display: true, text: '물가 모멘텀 Z-Score (↓ 안정 | 상승 ↑)', color: '#9ca3af', font: { size: 10.5 } },
          ticks: { color: '#8b949e', font: { size: 10 } },
          grid: { color: 'rgba(255,255,255,0.04)' }
        }
      }
    },
    plugins: [quadBgPlugin]
  });

  const curCode = RAW.kpi.quad.code;
  const qRows = [
    ['Q1', '리플레이션 (성장↑·물가↑)', '원자재(DBC) · 에너지 · 금(GLD) · 경기민감주', '장기국채(TLT)'],
    ['Q2', '스태그플레이션 (성장↓·물가↑)', '달러(UUP) · 단기채(SHY) · 금 · 필수소비(XLP)', '주식 전반 · 장기국채'],
    ['Q3', '골디락스 (성장↑·물가↓)', '미국 대형/기술주(SPY·QQQ) · 크레딧(HYG)', '현금 과다 보유'],
    ['Q4', '침체·디스인플레 (성장↓·물가↓)', '장기국채(TLT) · 중기채(IEF) · 금(GLD)', '경기민감주 · 원자재'],
  ];
  document.getElementById('quadTableBody').innerHTML = qRows.map(([code, name, fav, av]) => `
    <tr class="${code === curCode ? 'hl' : ''}">
      <td><b>${code}</b> ${name} ${code === curCode ? '<span class="ok">●</span>' : ''}</td>
      <td class="pos">${fav}</td>
      <td style="color:#9ca3af;">${av}</td>
    </tr>
  `).join('');

  const F = RAW.quadrant.factors;
  const renderF = (arr) => arr.map(f =>
    `<div class="f-row"><span>${f.name}</span><span class="mono ${f.z >= 0 ? 'pos' : 'danger'}">${fmtSigned(f.z, 'σ', 2)}</span></div>`
  ).join('');
  document.getElementById('factorBoxes').innerHTML = `
    <div class="mini-box"><div class="mini-title">성장 축 구성요소 (합성 ${fmtSigned(RAW.kpi.g_now, 'σ', 2)})</div>${renderF(F.growth)}</div>
    <div class="mini-box"><div class="mini-title">물가 축 구성요소 (합성 ${fmtSigned(RAW.kpi.i_now, 'σ', 2)})</div>${renderF(F.inflation)}</div>
  `;
}

function corrColor(v) {
  if (v === 1) return 'rgba(255,255,255,0.08)';
  if (v >= 0.5) return 'rgba(255, 123, 114, 0.35)';
  if (v >= 0.25) return 'rgba(227, 179, 65, 0.22)';
  if (v <= -0.35) return 'rgba(63, 185, 80, 0.32)';
  if (v <= -0.15) return 'rgba(88, 166, 255, 0.22)';
  return 'rgba(139, 148, 158, 0.10)';
}

function initCrossTab() {
  const X = RAW.cross_asset;
  charts.breadth = new Chart(document.getElementById('breadthChart'), {
    type: 'line',
    data: {
      labels: X.dates,
      datasets: [
        { label: 'SPY–TLT 60D 상관 (좌)', data: X.spy_tlt, yAxisID: 'y', borderColor: '#f78166', backgroundColor: 'rgba(247,129,102,0.10)', borderWidth: 1.9, pointRadius: 0, fill: true },
        { label: 'RSP/SPY 동일가중 폭 (우, 100=1Y전)', data: X.rsp_idx, yAxisID: 'y1', borderColor: '#58a6ff', borderWidth: 1.6, pointRadius: 0 },
        { label: 'IWM/SPY 중소형 폭 (우, 100=1Y전)', data: X.iwm_idx, yAxisID: 'y1', borderColor: '#3fb950', borderWidth: 1.4, borderDash: [4, 3], pointRadius: 0 },
      ]
    },
    options: {
      responsive: true, maintainAspectRatio: false, interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { labels: { color: '#c9d1d9', boxWidth: 11, font: { size: 10.5 } } },
        hLinePlugin: { lines: [{ value: 0, color: '#e3b341', scaleId: 'y' }] }
      },
      scales: {
        x: { ticks: { color: '#8b949e', maxTicksLimit: 7, font: { size: 10 } }, grid: { color: 'rgba(255,255,255,0.04)' } },
        y: { position: 'left', min: -1, max: 1, ticks: { color: '#f78166', font: { size: 10 } }, grid: { color: 'rgba(255,255,255,0.06)' } },
        y1: { position: 'right', ticks: { color: '#58a6ff', font: { size: 10 } }, grid: { drawOnChartArea: false } },
      }
    },
    plugins: [hLinePlugin]
  });

  const head = '<thead><tr><th>자산</th>' + X.assets.map(a => `<th style="text-align:center;">${a}</th>`).join('') + '</tr></thead>';
  const body = '<tbody>' + X.assets.map((rowA, rIdx) => {
    const cells = X.corr_matrix[rIdx].map((v, cIdx) => {
      const txt = rIdx === cIdx ? '1.00' : (v >= 0 ? '+' : '') + v.toFixed(2);
      return `<td class="hm-cell" style="background:${corrColor(v)};">${txt}</td>`;
    }).join('');
    return `<tr><td><b>${rowA}</b></td>${cells}</tr>`;
  }).join('') + '</tbody>';
  document.getElementById('heatmapTable').innerHTML = head + body;

  const K = RAW.kpi;
  document.getElementById('crossNote').innerHTML =
    `※ <b>포트폴리오 분산 점검 (60D):</b> ` +
    `SPY–TLT <b>${fmtSigned(K.spy_tlt_60d, '', 2)}</b> · ` +
    `SPY–GLD <b>${fmtSigned(K.spy_gld_60d, '', 2)}</b> · ` +
    `SPY–DBMF <b>${fmtSigned(K.spy_dbmf_60d, '', 2)}</b><br>` +
    `※ 음(-)의 상관은 주식 하락장 방어(헤지) 작동, 0 근처는 독립 분산(CTA 효과), +0.35 이상은 동반 하락 리스크(분산 희석)를 의미합니다.`;
}

const inited = { 't-curve': false, 't-plumb': false, 't-quad': false, 't-cross': false };

function openTab(tabId) {
  document.querySelectorAll('.pane').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === tabId));
  document.getElementById(tabId).classList.add('active');
  if (!inited[tabId]) {
    if (tabId === 't-curve') initCurveTab();
    if (tabId === 't-plumb') initPlumbingTab();
    if (tabId === 't-quad') initQuadTab();
    if (tabId === 't-cross') initCrossTab();
    inited[tabId] = true;
  } else {
    Object.values(charts).forEach(ch => ch && ch.resize());
  }
}

document.querySelectorAll('.tab-btn').forEach(btn => {
  btn.addEventListener('click', () => openTab(btn.dataset.tab));
});

renderTop();
openTab('t-curve');
</script>
</body>
</html>
"""


def render_html(payload: dict) -> str:
    return HTML_TEMPLATE.replace("__DATA_JSON__", json.dumps(payload, ensure_ascii=False))


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = build_dataset()
    JSON_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    HTML_PATH.write_text(render_html(payload), encoding="utf-8")
    print(
        f"Generated {HTML_PATH} (as_of={payload['as_of']}, FRED={payload['fred_ok']}/{payload['fred_total']}, "
        f"curve={payload['kpi']['curve_regime']['eng']}, quad={payload['kpi']['quad']['code']}, "
        f"reserves={payload['kpi']['reserves_t']}T, backstop={payload['kpi']['backstop_total_b']}B)"
    )


if __name__ == "__main__":
    main()
