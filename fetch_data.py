import os
import json
import requests
import pandas as pd
import yfinance as yf
from datetime import datetime, timedelta, timezone

FRED_API_KEY = os.environ.get("FRED_API_KEY")
ECOS_API_KEY = os.environ.get("ECOS_API_KEY", "").strip()

KST = timezone(timedelta(hours=9))
now_dt = datetime.now(KST)

# 주간 지표(WALCL, WDTGAL) 초입 결측 방지를 위해 15일 버퍼를 두고 수집 후 730일 구간으로 슬라이싱
FETCH_START_DATE = (now_dt - timedelta(days=745)).strftime("%Y-%m-%d")
START_DATE = (now_dt - timedelta(days=730)).strftime("%Y-%m-%d")
START_YYYYMMDD = (now_dt - timedelta(days=745)).strftime("%Y%m%d")
END_YYYYMMDD = now_dt.strftime("%Y%m%d")


# 1. FRED 시계열 수집 함수
def fetch_fred(series_id, start_date=FETCH_START_DATE):
    url = "https://api.stlouisfed.org/fred/series/observations"
    params = {
        "series_id": series_id,
        "api_key": FRED_API_KEY,
        "file_type": "json",
        "observation_start": start_date,
    }
    res = requests.get(url, params=params, timeout=30)
    res.raise_for_status()
    observations = res.json().get("observations", [])
    records = {}
    for obs in observations:
        if obs["value"] != ".":
            records[obs["date"]] = float(obs["value"])
    return pd.Series(records, name=series_id).sort_index()


# 2. 한국은행 ECOS 기준금리 수집 함수 (통계표 722Y001 / 항목 0101000)
def fetch_bok_base_rate(api_key, start_ymd, end_ymd):
    if not api_key:
        return pd.Series(dtype=float, name="BOK_RATE")
    url = f"https://ecos.bok.or.kr/api/StatisticSearch/{api_key}/json/kr/1/1000/722Y001/D/{start_ymd}/{end_ymd}/0101000"
    try:
        res = requests.get(url, timeout=30)
        res.raise_for_status()
        rows = res.json().get("StatisticSearch", {}).get("row", [])
        records = {}
        for r in rows:
            raw_date = r.get("TIME", "")
            val = r.get("DATA_VALUE", "")
            if len(raw_date) == 8 and val not in ("", None, "-"):
                fmt_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
                records[fmt_date] = float(val)
        return pd.Series(records, name="BOK_RATE").sort_index()
    except Exception as e:
        print(f"ECOS fetch warning: {e}")
        return pd.Series(dtype=float, name="BOK_RATE")


# 3. Zone 2용 미국·한국 매크로 지표 병합 및 가공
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
]

fred_series = {sid: fetch_fred(sid) for sid in fred_ids}
s_bok = fetch_bok_base_rate(ECOS_API_KEY, START_YYYYMMDD, END_YYYYMMDD)

df_us = pd.concat([*fred_series.values(), s_bok], axis=1).sort_index()
df_us = df_us.ffill()

# DFEDTARU(주 7일)로 유입된 주말 행 제거 및 출력 기준일(730일) 이후 슬라이싱
df_us = df_us[pd.to_datetime(df_us.index).dayofweek < 5]
df_us = df_us[df_us.index >= START_DATE]
df_us = df_us.dropna(subset=["DGS10", "WALCL", "WDTGAL", "RRPONTSYD"])

df_us["net_liq"] = (df_us["WALCL"] - df_us["WDTGAL"] - (df_us["RRPONTSYD"] * 1000)) / 1_000_000
df_us["spread_10y2y"] = df_us["DGS10"] - df_us["DGS2"]
df_us["policy_diff"] = df_us["DFEDTARU"] - df_us["BOK_RATE"]

us_records = []
for date_str, row in df_us.iterrows():
    us_records.append({
        "date": date_str,
        "net_liq": round(row["net_liq"], 3) if pd.notna(row["net_liq"]) else None,
        "dgs10": round(row["DGS10"], 2) if pd.notna(row["DGS10"]) else None,
        "dgs2": round(row["DGS2"], 2) if pd.notna(row["DGS2"]) else None,
        "spread": round(row["spread_10y2y"], 2) if pd.notna(row["spread_10y2y"]) else None,
        "tips10": round(row["DFII10"], 2) if pd.notna(row["DFII10"]) else None,
        "bei10": round(row["T10YIE"], 2) if pd.notna(row["T10YIE"]) else None,
        "hy_spread": round(row["BAMLH0A0HYM2"], 2) if pd.notna(row["BAMLH0A0HYM2"]) else None,
        "us_rate": round(row["DFEDTARU"], 2) if pd.notna(row["DFEDTARU"]) else None,
        "kr_rate": round(row["BOK_RATE"], 2) if pd.notna(row["BOK_RATE"]) else None,
        "policy_diff": round(row["policy_diff"], 2) if pd.notna(row["policy_diff"]) else None,
    })

# 4. Zone 3용 미국 월간 물가·고용 4대 지표 독립 연산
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

# 5. 코스피(^KS11) 및 코스닥(^KQ11) 종가 수집
kospi_df = yf.Ticker("^KS11").history(start=START_DATE)[["Close"]].rename(columns={"Close": "kospi"})
kosdaq_df = yf.Ticker("^KQ11").history(start=START_DATE)[["Close"]].rename(columns={"Close": "kosdaq"})

kospi_df.index = kospi_df.index.strftime("%Y-%m-%d")
kosdaq_df.index = kosdaq_df.index.strftime("%Y-%m-%d")

df_kr = pd.concat([kospi_df, kosdaq_df], axis=1).sort_index().ffill().dropna()

kr_records = []
for date_str, row in df_kr.iterrows():
    kr_records.append({
        "date": date_str,
        "kospi": round(float(row["kospi"]), 2),
        "kosdaq": round(float(row["kosdaq"]), 2),
    })

# 6. JSON 저장
output = {
    "updated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
    "us_macro": us_records,
    "us_indicators": us_indicators,
    "kr_index": kr_records,
}

with open("macro_data.json", "w", encoding="utf-8") as f:
    json.dump(output, f, ensure_ascii=False, indent=2)

print("Successfully generated macro_data.json with WDTGAL & weekday alignment")
