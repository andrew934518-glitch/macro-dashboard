import io
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf

FRED_API_KEY = os.environ.get("FRED_API_KEY", "").strip()
ECOS_API_KEY = os.environ.get("ECOS_API_KEY", "").strip()
OUTPUT_PATH = Path("macro_data.json")

KST = timezone(timedelta(hours=9))
now_dt = datetime.now(KST)

# 주간 지표(WALCL, WDTGAL, NFCI) 초입 결측 방지를 위해 15일 버퍼를 두고 수집 후 730일 구간으로 슬라이싱
FETCH_START_DATE = (now_dt - timedelta(days=745)).strftime("%Y-%m-%d")
START_DATE = (now_dt - timedelta(days=730)).strftime("%Y-%m-%d")
START_YYYYMMDD = (now_dt - timedelta(days=745)).strftime("%Y%m%d")
END_YYYYMMDD = now_dt.strftime("%Y%m%d")

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "macro-dashboard-bot/1.0"})
RETRY_STATUS = {429, 500, 502, 503, 504}


def fetch_fred_csv_fallback(series_id: str, start_date: str) -> pd.Series:
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    res = SESSION.get(url, timeout=30)
    res.raise_for_status()
    df = pd.read_csv(io.StringIO(res.text))
    if df.shape[1] < 2:
        raise ValueError(f"Unexpected CSV format for {series_id}")
    date_col, val_col = df.columns[0], df.columns[1]
    df = df[df[date_col].astype(str) >= start_date]
    records = {}
    for dt_val, v in zip(df[date_col], df[val_col]):
        s_val = str(v).strip()
        if s_val and s_val != "." and s_val.lower() != "nan":
            records[str(dt_val).strip()] = float(s_val)
    if not records:
        raise ValueError(f"Empty CSV records for {series_id}")
    return pd.Series(records, dtype=float, name=series_id).sort_index()


# 1. FRED 시계열 수집 함수 (502/503/429 자동 재시도 + 공개 CSV 폴백)
def fetch_fred(series_id: str, start_date: str = FETCH_START_DATE, max_retries: int = 4) -> pd.Series:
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
                res = SESSION.get(url, params=params, timeout=30)
                if res.status_code in RETRY_STATUS:
                    raise requests.HTTPError(f"HTTP {res.status_code} for {series_id}", response=res)
                res.raise_for_status()
                observations = res.json().get("observations", [])
                records = {}
                for obs in observations:
                    if obs["value"] != ".":
                        records[obs["date"]] = float(obs["value"])
                time.sleep(0.2)
                return pd.Series(records, dtype=float, name=series_id).sort_index()
            except Exception as e:
                last_err = e
                if attempt < max_retries:
                    wait_sec = 2 ** attempt
                    print(f"FRED API retry {attempt}/{max_retries} ({series_id}): {e} -> wait {wait_sec}s")
                    time.sleep(wait_sec)

    # API 키 없거나 일시 502 장애 지속 시 FRED 공개 CSV 폴백
    for attempt in range(1, 3):
        try:
            print(f"FRED CSV fallback ({series_id}, attempt {attempt}/2)...")
            s = fetch_fred_csv_fallback(series_id, start_date)
            time.sleep(0.2)
            return s
        except Exception as e:
            last_err = e
            time.sleep(2)

    raise RuntimeError(f"FRED fetch failed ({series_id}): {last_err}")


# 2. 한국은행 ECOS 일간 시계열 공용 수집 함수
def fetch_ecos_series(api_key, stat_code, item_code, start_ymd, end_ymd, name):
    if not api_key:
        return pd.Series(dtype=float, name=name)
    url = (
        f"https://ecos.bok.or.kr/api/StatisticSearch/{api_key}/json/kr/1/1000/"
        f"{stat_code}/D/{start_ymd}/{end_ymd}/{item_code}"
    )
    try:
        res = SESSION.get(url, timeout=30)
        res.raise_for_status()
        rows = res.json().get("StatisticSearch", {}).get("row", [])
        records = {}
        for r in rows:
            raw_date = r.get("TIME", "")
            val = r.get("DATA_VALUE", "")
            if len(raw_date) == 8 and val not in ("", None, "-"):
                fmt_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
                records[fmt_date] = float(val)
        return pd.Series(records, dtype=float, name=name).sort_index()
    except Exception as e:
        print(f"ECOS fetch warning ({name}): {e}")
        return pd.Series(dtype=float, name=name)


# 3. yfinance 일간 종가 안전 수집 함수 (문자열 YYYY-MM-DD 인덱스 통일)
def fetch_yf_close(symbol, start_date, name):
    try:
        hist = yf.Ticker(symbol).history(start=start_date)
        if hist is None or hist.empty or "Close" not in hist.columns:
            raise ValueError(f"Empty yfinance history for {symbol}")
        s = hist["Close"].dropna().copy()
        s.index = pd.to_datetime(s.index).strftime("%Y-%m-%d")
        s = s[~s.index.duplicated(keep="last")].sort_index()
        s.name = name
        return s.astype(float)
    except Exception as e:
        print(f"yfinance fetch warning ({symbol}): {e}")
        return pd.Series(dtype=float, name=name)


# 4. Zone 2용 미국·한국 매크로 지표 병합 및 가공
fred_ids = [
    "WALCL",        # 연준 총자산 (백만 달러, 주간 수요일 잔액)
    "WDTGAL",       # 재무부 일반계정 TGA (백만 달러, 주간 수요일 잔액)
    "RRPONTSYD",    # 역레포 RRP (십억 달러, 일간)
    "DGS10",        # 미 국채 10년물 금리 (%)
    "DGS2",         # 미 국채 2년물 금리 (%)
    "DFII10",       # 미 국채 10년물 실질금리 TIPS (%)
    "T10YIE",       # 10년 기대인플레이션 BEI (%)
    "BAMLH0A0HYM2", # 미국 하이일드 스프레드 (%)
    "DFEDTARU",     # 미국 기준금리 상단 (%, 주 7일)
    "NFCI",         # 시카고 연은 금융여건지수 (주간 금요일, 0 초과=긴축)
]

fred_series = {sid: fetch_fred(sid) for sid in fred_ids}

# 한국은행 기준금리 (722Y001 / 0101000) & 국고채 10년 최종호가수익률 (817Y002 / 010210000)
s_bok = fetch_ecos_series(ECOS_API_KEY, "722Y001", "0101000", START_YYYYMMDD, END_YYYYMMDD, "BOK_RATE")
s_kr10y = fetch_ecos_series(ECOS_API_KEY, "817Y002", "010210000", START_YYYYMMDD, END_YYYYMMDD, "KR10Y")

# 미국 국채 변동성 지수 (^MOVE)
s_move = fetch_yf_close("^MOVE", FETCH_START_DATE, "MOVE")

df_us = pd.concat([*fred_series.values(), s_bok, s_kr10y, s_move], axis=1).sort_index()
df_us = df_us.ffill()

# 주말 행 제거 및 출력 기준일(730일) 이후 슬라이싱
df_us = df_us[pd.to_datetime(df_us.index).day_of_week < 5]
df_us = df_us[df_us.index >= START_DATE]
# 보조 지표(MOVE, KR10Y, NFCI) 일시 결측 시 핵심 FRED 시계열이 잘리지 않도록 subset 유지
df_us = df_us.dropna(subset=["DGS10", "WALCL", "WDTGAL", "RRPONTSYD"])

df_us["net_liq"] = (df_us["WALCL"] - df_us["WDTGAL"] - (df_us["RRPONTSYD"] * 1000)) / 1_000_000
df_us["spread_10y2y"] = df_us["DGS10"] - df_us["DGS2"]
df_us["policy_diff"] = df_us["DFEDTARU"] - df_us["BOK_RATE"]
df_us["us_kr_10y_diff"] = df_us["DGS10"] - df_us["KR10Y"]

us_records = []
for date_str, row in df_us.iterrows():
    us_records.append({
        "date": date_str,
        "net_liq": round(float(row["net_liq"]), 3) if pd.notna(row["net_liq"]) else None,
        "dgs10": round(float(row["DGS10"]), 2) if pd.notna(row["DGS10"]) else None,
        "dgs2": round(float(row["DGS2"]), 2) if pd.notna(row["DGS2"]) else None,
        "spread": round(float(row["spread_10y2y"]), 2) if pd.notna(row["spread_10y2y"]) else None,
        "tips10": round(float(row["DFII10"]), 2) if pd.notna(row["DFII10"]) else None,
        "bei10": round(float(row["T10YIE"]), 2) if pd.notna(row["T10YIE"]) else None,
        "hy_spread": round(float(row["BAMLH0A0HYM2"]), 2) if pd.notna(row["BAMLH0A0HYM2"]) else None,
        "us_rate": round(float(row["DFEDTARU"]), 2) if pd.notna(row["DFEDTARU"]) else None,
        "kr_rate": round(float(row["BOK_RATE"]), 2) if pd.notna(row["BOK_RATE"]) else None,
        "policy_diff": round(float(row["policy_diff"]), 2) if pd.notna(row["policy_diff"]) else None,
        "nfci": round(float(row["NFCI"]), 3) if pd.notna(row["NFCI"]) else None,
        "move": round(float(row["MOVE"]), 2) if pd.notna(row["MOVE"]) else None,
        "kr10y": round(float(row["KR10Y"]), 2) if pd.notna(row["KR10Y"]) else None,
        "us_kr_10y_diff": round(float(row["us_kr_10y_diff"]), 2) if pd.notna(row["us_kr_10y_diff"]) else None,
    })

# 5. Zone 3용 미국 월간 물가·고용 4대 지표 독립 연산
s_pce = fetch_fred("PCEPILFE")
pce_mom = ((s_pce / s_pce.shift(1)) - 1) * 100
pce_mom = pce_mom.dropna()

s_cpi = fetch_fred("CPILFESL")
cpi_yoy = ((s_cpi / s_cpi.shift(12)) - 1) * 100
cpi_yoy = cpi_yoy.dropna()

s_payems = fetch_fred("PAYEMS")
nfp_chg = s_payems.diff().dropna()

s_unrate = fetch_fred("UNRATE").dropna()

pce_latest, pce_prev = round(float(pce_mom.iloc[-1]), 2), round(float(pce_mom.iloc[-2]), 2)
pce_diff = round(pce_latest - pce_prev, 2)

cpi_latest, cpi_prev = round(float(cpi_yoy.iloc[-1]), 2), round(float(cpi_yoy.iloc[-2]), 2)
cpi_diff = round(cpi_latest - cpi_prev, 2)

nfp_latest, nfp_prev = int(round(float(nfp_chg.iloc[-1]))), int(round(float(nfp_chg.iloc[-2])))
nfp_diff = nfp_latest - nfp_prev

unrate_latest, unrate_prev = round(float(s_unrate.iloc[-1]), 1), round(float(s_unrate.iloc[-2]), 1)
unrate_diff = round(unrate_latest - unrate_prev, 1)

us_indicators = [
    {
        "name": "미국 Core PCE (MoM)",
        "series_id": "PCEPILFE",
        "category": "물가",
        "period": pce_mom.index[-1][:7],
        "prev": f"{pce_prev:+.2f}%",
        "latest": f"{pce_latest:+.2f}%",
        "diff": f"{pce_diff:+.2f}%p",
        "direction": "up" if pce_diff > 0 else ("down" if pce_diff < 0 else "flat"),
    },
    {
        "name": "미국 Core CPI (YoY)",
        "series_id": "CPILFESL",
        "category": "물가",
        "period": cpi_yoy.index[-1][:7],
        "prev": f"{cpi_prev:.2f}%",
        "latest": f"{cpi_latest:.2f}%",
        "diff": f"{cpi_diff:+.2f}%p",
        "direction": "up" if cpi_diff > 0 else ("down" if cpi_diff < 0 else "flat"),
    },
    {
        "name": "미국 비농업고용 (NFP)",
        "series_id": "PAYEMS",
        "category": "고용",
        "period": nfp_chg.index[-1][:7],
        "prev": f"{nfp_prev:+d}K",
        "latest": f"{nfp_latest:+d}K",
        "diff": f"{nfp_diff:+d}K",
        "direction": "up" if nfp_diff > 0 else ("down" if nfp_diff < 0 else "flat"),
    },
    {
        "name": "미국 실업률 (Unemployment)",
        "series_id": "UNRATE",
        "category": "고용",
        "period": s_unrate.index[-1][:7],
        "prev": f"{unrate_prev:.1f}%",
        "latest": f"{unrate_latest:.1f}%",
        "diff": f"{unrate_diff:+.1f}%p",
        "direction": "up" if unrate_diff > 0 else ("down" if unrate_diff < 0 else "flat"),
    },
]

# 6. 코스피(^KS11) 및 코스닥(^KQ11) 종가 수집 (Domain 4 이관 전까지 하위 호환 유지)
s_kospi = fetch_yf_close("^KS11", START_DATE, "kospi")
s_kosdaq = fetch_yf_close("^KQ11", START_DATE, "kosdaq")
df_kr = pd.concat([s_kospi, s_kosdaq], axis=1).sort_index().ffill().dropna()

kr_records = []
if not df_kr.empty:
    for date_str, row in df_kr.iterrows():
        kr_records.append({
            "date": date_str,
            "kospi": round(float(row["kospi"]), 2),
            "kosdaq": round(float(row["kosdaq"]), 2),
        })
elif OUTPUT_PATH.exists():
    prev_data = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
    kr_records = prev_data.get("kr_index", [])
    print("Preserved previous kr_index due to empty yfinance response.")

# 7. JSON 저장
output = {
    "updated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
    "us_macro": us_records,
    "us_indicators": us_indicators,
    "kr_index": kr_records,
}

with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
    json.dump(output, f, ensure_ascii=False, indent=2)

print("Successfully generated macro_data.json with FRED retry/CSV fallback")
