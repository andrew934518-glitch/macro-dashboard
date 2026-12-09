import os
import json
import requests
import pandas as pd
import yfinance as yf
from datetime import datetime, timedelta, timezone

FRED_API_KEY = os.environ.get("FRED_API_KEY")
START_DATE = (datetime.now() - timedelta(days=730)).strftime("%Y-%m-%d")

# 1. FRED 시계열 수집 함수
def fetch_fred(series_id):
    url = "https://api.stlouisfed.org/fred/series/observations"
    params = {
        "series_id": series_id,
        "api_key": FRED_API_KEY,
        "file_type": "json",
        "observation_start": START_DATE,
    }
    res = requests.get(url, params=params, timeout=30)
    res.raise_for_status()
    observations = res.json().get("observations", [])
    records = {}
    for obs in observations:
        if obs["value"] != ".":
            records[obs["date"]] = float(obs["value"])
    return pd.Series(records, name=series_id)

# 2. 미국 매크로 지표 병합 및 가공
fred_ids = [
    "WALCL",        # 연준 총자산 (백만 달러, 주간)
    "WTREGEN",      # 재무부 일반계정 TGA (백만 달러, 주간)
    "RRPONTSYD",    # 역레포 RRP (십억 달러, 일간)
    "DGS10",        # 미 국채 10년물 금리 (%)
    "DGS2",         # 미 국채 2년물 금리 (%)
    "DFII10",       # 미 국채 10년물 실질금리 TIPS (%)
    "T10YIE",       # 10년 기대인플레이션 BEI (%)
    "BAMLH0A0HYM2"  # 미국 하이일드 스프레드 (%)
]

series_list = [fetch_fred(sid) for sid in fred_ids]
df_us = pd.concat(series_list, axis=1).sort_index()
df_us = df_us.ffill().dropna(subset=["DGS10", "WALCL"])

# 연준 순유동성 (단위: 조 달러) = (총자산 - TGA - RRP*1000) / 1,000,000
df_us["net_liq"] = (df_us["WALCL"] - df_us["WTREGEN"] - (df_us["RRPONTSYD"] * 1000)) / 1_000_000
df_us["spread_10y2y"] = df_us["DGS10"] - df_us["DGS2"]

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
    })

# 3. 코스피(^KS11) 및 코스닥(^KQ11) 종가 수집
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

# 4. JSON 저장
kst = timezone(timedelta(hours=9))
output = {
    "updated_at": datetime.now(kst).strftime("%Y-%m-%d %H:%M KST"),
    "us_macro": us_records,
    "kr_index": kr_records,
}

with open("macro_data.json", "w", encoding="utf-8") as f:
    json.dump(output, f, ensure_ascii=False, indent=2)

print("Successfully generated macro_data.json")
