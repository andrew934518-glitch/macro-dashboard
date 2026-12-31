import json
import os
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import yfinance as yf

KST = timezone(timedelta(hours=9))
KRX_API_KEY = os.environ.get("KRX_API_KEY", "").strip()
KRX_URL = "https://data-dbg.krx.co.kr/svc/apis/idx/drvprod_dd_trd"
CACHE_PATH = Path("vkospi_cache.json")


def fetch_close(symbol: str, period: str = "6y") -> pd.Series:
    hist = yf.Ticker(symbol).history(period=period, auto_adjust=False)
    if hist.empty or "Close" not in hist.columns:
        raise RuntimeError(f"데이터 조회 실패: {symbol}")
    s = hist["Close"].dropna()
    if s.index.tz is not None:
        s.index = s.index.tz_localize(None)
    s.index = s.index.normalize()
    s = s[~s.index.duplicated(keep="last")]
    return s.sort_index()


def fetch_naver_index_close(symbol: str, count: int = 1600) -> pd.Series:
    """네이버 금융 공식 KRX 일봉(KOSPI/KOSDAQ) 수집 — 야후 파이낸스 당일/폐장일 누락 보강용."""
    url = (
        f"https://fchart.stock.naver.com/sise.nhn"
        f"?symbol={symbol}&timeframe=day&count={count}&requestType=0"
    )
    res = requests.get(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; MacroDashboardBot/1.0)"},
        timeout=15,
    )
    res.raise_for_status()
    root = ET.fromstring(res.content)

    rows: list[tuple[pd.Timestamp, float]] = []
    for item in root.findall(".//item"):
        raw = item.attrib.get("data", "")
        parts = raw.split("|")
        if len(parts) < 5:
            continue
        dt_str, close_str = parts[0].strip(), parts[4].strip()
        if not dt_str or not close_str:
            continue
        try:
            dt_val = pd.to_datetime(dt_str, format="%Y%m%d")
            c_val = float(close_str)
            if c_val > 0:
                rows.append((dt_val, c_val))
        except Exception:
            continue

    if not rows:
        raise RuntimeError(f"네이버 금융 데이터 비어 있음: {symbol}")

    s = pd.Series(
        [v for _, v in rows],
        index=pd.DatetimeIndex([d for d, _ in rows]),
        dtype=float,
    )
    s = s[~s.index.duplicated(keep="last")].sort_index()
    return s


def fetch_kr_index_close(yf_symbol: str, naver_symbol: str) -> pd.Series:
    """네이버 공식 일봉(최신 확정치 우선) + 야후 파이낸스(장기 6년치 보완) 병합."""
    nv_s: pd.Series | None = None
    yf_s: pd.Series | None = None

    try:
        nv_s = fetch_naver_index_close(naver_symbol, count=1600)
    except Exception as e:
        print(f"[WARN] Naver {naver_symbol} 조회 실패({e}) -> yfinance 폴백")

    try:
        yf_s = fetch_close(yf_symbol, period="6y")
    except Exception as e:
        print(f"[WARN] yfinance {yf_symbol} 조회 실패({e})")

    if nv_s is not None and yf_s is not None:
        merged = nv_s.combine_first(yf_s).sort_index()
        print(
            f"[KR_INDEX] {naver_symbol}: naver_last={nv_s.index[-1].strftime('%Y-%m-%d')} | "
            f"yf_last={yf_s.index[-1].strftime('%Y-%m-%d')} | "
            f"merged_last={merged.index[-1].strftime('%Y-%m-%d')}"
        )
        return merged
    if nv_s is not None:
        print(f"[KR_INDEX] {naver_symbol}: naver_only last={nv_s.index[-1].strftime('%Y-%m-%d')}")
        return nv_s
    if yf_s is not None:
        print(f"[KR_INDEX] {naver_symbol}: yf_only last={yf_s.index[-1].strftime('%Y-%m-%d')}")
        return yf_s

    raise RuntimeError(f"국내 지수 수집 모두 실패: {naver_symbol} / {yf_symbol}")


def calc_rv20(series: pd.Series) -> pd.Series:
    log_ret = np.log(series / series.shift(1))
    return log_ret.rolling(20).std() * np.sqrt(252) * 100


def fetch_vkospi_one_day(bas_dd: str) -> float | None:
    if not KRX_API_KEY:
        return None
    try:
        res = requests.get(
            KRX_URL,
            headers={"AUTH_KEY": KRX_API_KEY},
            params={"basDd": bas_dd},
            timeout=10,
        )
        if res.status_code != 200:
            return None
        rows = res.json().get("OutBlock_1", [])
        for r in rows:
            name = str(r.get("IDX_NM", "")).replace(" ", "")
            if "코스피200변동성" in name or "VKOSPI" in name.upper():
                val_str = str(r.get("CLSPRC_IDX", "")).replace(",", "").strip()
                if val_str and val_str != "-":
                    return float(val_str)
    except Exception:
        return None
    return None


def update_vkospi_series(target_dates: pd.DatetimeIndex) -> pd.Series:
    cache: dict[str, float] = {}
    if CACHE_PATH.exists():
        try:
            cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    if KRX_API_KEY:
        one_year_ago = target_dates.max() - pd.DateOffset(years=1)
        recent_dates = [d for d in target_dates if d >= one_year_ago]
        missing = [d for d in recent_dates if d.strftime("%Y-%m-%d") not in cache]

        fetched_cnt = 0
        for d in missing:
            key = d.strftime("%Y-%m-%d")
            val = fetch_vkospi_one_day(d.strftime("%Y%m%d"))
            if val is not None:
                cache[key] = val
                fetched_cnt += 1
            time.sleep(0.05)

        if fetched_cnt > 0:
            CACHE_PATH.write_text(
                json.dumps(dict(sorted(cache.items())), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"Updated vkospi_cache.json (+{fetched_cnt} days, total={len(cache)})")

    if not cache:
        return pd.Series(dtype=float, name="VKOSPI")

    s = pd.Series(cache, name="VKOSPI", dtype=float)
    s.index = pd.to_datetime(s.index)
    return s.sort_index()


def build_dataset() -> dict:
    ks11 = fetch_kr_index_close("^KS11", "KOSPI")
    kq11 = fetch_kr_index_close("^KQ11", "KOSDAQ")
    spx = fetch_close("^GSPC")
    usdkrw = fetch_close("KRW=X")

    ks_rv = calc_rv20(ks11).rename("KS_RV20")
    kq_rv = calc_rv20(kq11).rename("KQ_RV20")
    spx_rv = calc_rv20(spx).rename("SPX_RV20")
    fx_rv = calc_rv20(usdkrw).rename("FX_RV20")
    fx_lvl = usdkrw.rename("USDKRW")

    vkospi = update_vkospi_series(ks_rv.dropna().index)

    df = pd.concat([ks_rv, kq_rv, spx_rv, fx_rv, fx_lvl, vkospi], axis=1).sort_index()
    df[["KQ_RV20", "SPX_RV20", "FX_RV20", "USDKRW"]] = df[
        ["KQ_RV20", "SPX_RV20", "FX_RV20", "USDKRW"]
    ].ffill(limit=5)
    df = df.loc[ks_rv.dropna().index].dropna(subset=["KS_RV20", "KQ_RV20", "SPX_RV20", "USDKRW"])

    df["KR_US_SPREAD"] = df["KS_RV20"] - df["SPX_RV20"]
    df["KR_VRP"] = df["VKOSPI"] - df["KS_RV20"]

    cutoff = df.index.max() - pd.DateOffset(years=5)
    df = df[df.index >= cutoff]

    def to_list(series: pd.Series, digits: int = 2) -> list:
        return [None if pd.isna(v) else round(float(v), digits) for v in series]

    latest = df.iloc[-1]
    latest_dt = df.index[-1]
    valid_vk = df["VKOSPI"].dropna()
    has_vkospi = not valid_vk.empty

    if has_vkospi:
        vk_dt = valid_vk.index[-1]
        latest_vk = round(float(valid_vk.iloc[-1]), 2)
        vk_date_str = vk_dt.strftime("%Y-%m-%d")
        vk_is_fallback = bool(vk_dt != latest_dt)
        vrp_val = df.loc[vk_dt, "KR_VRP"]
        latest_vrp = None if pd.isna(vrp_val) else round(float(vrp_val), 2)
    else:
        latest_vk = None
        latest_vrp = None
        vk_date_str = None
        vk_is_fallback = False

    return {
        "dates": [d.strftime("%Y-%m-%d") for d in df.index],
        "ks_rv": to_list(df["KS_RV20"], 2),
        "kq_rv": to_list(df["KQ_RV20"], 2),
        "vkospi": to_list(df["VKOSPI"], 2),
        "spread": to_list(df["KR_US_SPREAD"], 2),
        "usdkrw": to_list(df["USDKRW"], 1),
        "has_vkospi": bool(has_vkospi),
        "latest": {
            "date": latest_dt.strftime("%Y-%m-%d"),
            "ks_rv": round(float(latest["KS_RV20"]), 2),
            "kq_rv": round(float(latest["KQ_RV20"]), 2),
            "spx_rv": round(float(latest["SPX_RV20"]), 2),
            "vkospi": latest_vk,
            "vkospi_date": vk_date_str,
            "vkospi_fallback": vk_is_fallback,
            "kr_vrp": latest_vrp,
            "spread": round(float(latest["KR_US_SPREAD"]), 2),
            "usdkrw": round(float(latest["USDKRW"]), 1),
            "fx_rv": round(float(latest["FX_RV20"]), 2),
        },
    }


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>국내 증시 변동성 및 VKOSPI 모니터</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body {
    background: #191919;
    color: #e6e6e6;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans KR", sans-serif;
    padding: 10px;
    scrollbar-width: thin;
    scrollbar-color: #333333 #191919;
  }
  ::-webkit-scrollbar { width: 6px; height: 6px; }
  ::-webkit-scrollbar-track { background: #191919; }
  ::-webkit-scrollbar-thumb { background: #333333; border-radius: 3px; }
  ::-webkit-scrollbar-thumb:hover { background: #484848; }
  .card {
    background: #202020;
    border: 1px solid #2e2e2e;
    border-radius: 10px;
    padding: 14px 16px;
  }
  .top-bar {
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
    margin-bottom: 10px;
  }
  .title-wrap h2 { font-size: 14px; font-weight: 700; color: #f3f3f3; }
  .updated { font-size: 11px; color: #8b949e; margin-top: 2px; }
  .btn-group { display: flex; gap: 5px; }
  .btn {
    background: #2b3036;
    color: #c9d1d9;
    border: 1px solid #3a4149;
    border-radius: 5px;
    padding: 3px 9px;
    font-size: 11px;
    font-weight: 600;
    cursor: pointer;
  }
  .btn.active { background: #3b6ea5; color: #ffffff; border-color: #4f86c6; }
  .regime-bar {
    background: #181818;
    border: 1px solid #2c2c2c;
    border-left: 3px solid #58a6ff;
    border-radius: 6px;
    padding: 7px 10px;
    margin-bottom: 10px;
    font-size: 11.5px;
    line-height: 1.45;
    color: #d1d5db;
  }
  .regime-bar.warn { border-left-color: #e3b341; }
  .regime-bar.danger { border-left-color: #ff7b72; }
  .regime-bar b { color: #f3f4f6; }
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 8px;
    margin-bottom: 12px;
  }
  .kpi {
    background: #191919;
    border: 1px solid #2c2c2c;
    border-radius: 8px;
    padding: 9px 10px;
  }
  .kpi-label { font-size: 10.5px; color: #8b949e; margin-bottom: 3px; }
  .kpi-val { font-size: 16px; font-weight: 700; font-family: ui-monospace, Menlo, monospace; }
  .kpi-sub { font-size: 10.5px; margin-top: 3px; }
  .ok { color: #58a6ff; }
  .warn { color: #e3b341; }
  .danger { color: #ff7b72; }
  .chart-title {
    font-size: 11.5px;
    font-weight: 600;
    color: #c9d1d9;
    margin: 10px 0 5px 2px;
  }
  .chart-box { position: relative; height: 185px; width: 100%; }
  .footnote {
    margin-top: 10px;
    font-size: 10.5px;
    color: #7d8590;
    line-height: 1.45;
  }
  @media (max-width: 680px) {
    .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
</style>
</head>
<body>
  <div class="card">
    <div class="top-bar">
      <div class="title-wrap">
        <h2>국내 증시 변동성 레짐 모니터 (VKOSPI · KOSPI RV20 · KR-US · FX)</h2>
        <div class="updated">기준일: <span id="base-date"></span> | Updated: __UPDATED__</div>
      </div>
      <div class="btn-group">
        <button class="btn" data-days="90">3M</button>
        <button class="btn" data-days="180">6M</button>
        <button class="btn active" data-days="365">1Y</button>
        <button class="btn" data-days="1825">5Y</button>
      </div>
    </div>

    <div class="regime-bar" id="regime-bar"></div>
    <div class="kpi-grid" id="kpi-grid"></div>

    <div class="chart-title">1. 국내 내재·실현 변동성 (VKOSPI vs KOSPI RV20 · KOSDAQ RV20, %)</div>
    <div class="chart-box"><canvas id="krRvChart"></canvas></div>

    <div class="chart-title">2. 한·미 변동성 스프레드 (KOSPI - SPX RV20, 좌축) vs 원/달러 환율 (USD/KRW, 우축)</div>
    <div class="chart-box"><canvas id="spreadFxChart"></canvas></div>

    <div class="footnote">
      ※ 판독 기준: VKOSPI &ge; 25(공포 경계) | KR VRP(VKOSPI - RV20) &lt; 0(실제 장세 역전·변동성 증폭) | KR-US 스프레드 &gt; +5%p(한국 고유 변동성 확대) | 환율 20D 변동성 &ge; 10%(외환 스트레스)
    </div>
  </div>

<script>
const RAW = __DATA_JSON__;

const hLinePlugin = {
  id: 'hLinePlugin',
  afterDatasetsDraw(chart, args, opts) {
    if (!opts || !opts.lines) return;
    const { ctx, chartArea: { left, right, top, bottom }, scales } = chart;
    opts.lines.forEach(line => {
      const scale = scales[line.scaleId || 'y'];
      if (!scale) return;
      const y = scale.getPixelForValue(line.value);
      if (y < top || y > bottom) return;
      ctx.save();
      ctx.beginPath();
      ctx.setLineDash([5, 4]);
      ctx.strokeStyle = line.color || '#ff7b72';
      ctx.lineWidth = 1.2;
      ctx.moveTo(left, y);
      ctx.lineTo(right, y);
      ctx.stroke();
      ctx.restore();
    });
  }
};

function renderRegimeSummary(L) {
  const bar = document.getElementById('regime-bar');
  let cls = 'ok';
  let headline = '국내 변동성 안정 국면';
  let guide = '정상 추세 대응 가능 — 주도 업종·목표 비중 기준 분할 운용.';

  if ((L.vkospi !== null && L.vkospi >= 25) || L.spread >= 10) {
    cls = 'danger';
    if (L.spread >= 10) {
      headline = '한국 고유 고변동 스트레스 국면';
      guide = '미국 대비 한국 변동성 과다 — 국내 지수 추격·레버리지 자제, 달러·방어 코어는 흔들지 말고 유지.';
    } else {
      headline = '국내 고변동 공포 경계 국면';
      guide = 'VKOSPI 25 상회 — 장중 급등락 대비, 변동성 축소 확인 전까지 분할·방어 우선.';
    }
  } else if ((L.vkospi !== null && L.vkospi >= 18) || (L.kr_vrp !== null && L.kr_vrp < 0) || L.spread >= 5) {
    cls = 'warn';
    headline = '국내 변동성 경계 · 선별 국면';
    guide = 'VRP 역전 또는 스프레드 확대 — 지수 추격보다 업종 선별·밴드 규율 유지.';
  }

  const fbNote = (L.vkospi_fallback && L.vkospi_date)
    ? ` <span style="color:#8b949e;">(VKOSPI는 ${L.vkospi_date.slice(5)} 마감 확정치 기준)</span>`
    : '';

  bar.className = 'regime-bar ' + cls;
  bar.innerHTML = `<b>자동 진단 · ${headline}:</b> ${guide}${fbNote}`;
}

function renderKpis() {
  const L = RAW.latest;
  document.getElementById('base-date').textContent = L.date;
  renderRegimeSummary(L);

  const vkDateTag = (L.vkospi_fallback && L.vkospi_date) ? ' (' + L.vkospi_date.slice(5) + ' 기준)' : '';

  const vkVal = L.vkospi === null ? 'N/A' : L.vkospi.toFixed(2);
  const vkStatus = L.vkospi === null
    ? ['KRX API 대기', 'warn']
    : L.vkospi >= 25
      ? ['고변동 공포 경계' + vkDateTag, 'danger']
      : L.vkospi >= 18
        ? ['주의 구간' + vkDateTag, 'warn']
        : ['안정 국면' + vkDateTag, 'ok'];

  const vrpVal = L.kr_vrp === null ? 'N/A' : (L.kr_vrp >= 0 ? '+' : '') + L.kr_vrp.toFixed(2) + 'pt';
  const vrpStatus = L.kr_vrp === null
    ? ['RV20 ' + L.ks_rv.toFixed(1) + '%', 'warn']
    : L.kr_vrp < 0
      ? ['역전 · 변동성 증폭' + vkDateTag, 'danger']
      : L.kr_vrp < 2
        ? ['프리미엄 축소' + vkDateTag, 'warn']
        : ['정상 프리미엄' + vkDateTag, 'ok'];

  const spStatus = L.spread >= 5
    ? ['한국 고유 리스크 확대', 'danger']
    : L.spread > 0
      ? ['미국 대비 소폭 상회', 'warn']
      : ['미국 대비 안정', 'ok'];

  const fxStatus = L.fx_rv >= 10
    ? ['20D 변동성 경계 (' + L.fx_rv.toFixed(1) + '%)', 'danger']
    : L.fx_rv >= 7.5
      ? ['20D 변동성 주의 (' + L.fx_rv.toFixed(1) + '%)', 'warn']
      : ['20D 변동성 안정 (' + L.fx_rv.toFixed(1) + '%)', 'ok'];

  const items = [
    { label: 'VKOSPI (내재변동성)', val: vkVal, sub: vkStatus[0], cls: vkStatus[1] },
    { label: 'VKOSPI - RV20 (KR VRP)', val: vrpVal, sub: vrpStatus[0], cls: vrpStatus[1] },
    { label: 'KR - US RV20 (SPX ' + L.spx_rv.toFixed(1) + '%)', val: (L.spread >= 0 ? '+' : '') + L.spread.toFixed(2) + '%p', sub: spStatus[0], cls: spStatus[1] },
    { label: 'USD / KRW (야후 기준)', val: L.usdkrw.toLocaleString('en-US', { minimumFractionDigits: 1 }), sub: fxStatus[0], cls: fxStatus[1] },
  ];

  document.getElementById('kpi-grid').innerHTML = items.map(i => `
    <div class="kpi">
      <div class="kpi-label">${i.label}</div>
      <div class="kpi-val ${i.cls}">${i.val}</div>
      <div class="kpi-sub ${i.cls}">${i.sub}</div>
    </div>
  `).join('');
}

let krRvChart = null;
let spreadFxChart = null;

function sliceByDays(days) {
  const lastDate = new Date(RAW.dates[RAW.dates.length - 1]);
  const startTime = lastDate.getTime() - days * 86400 * 1000;
  let startIdx = RAW.dates.findIndex(d => new Date(d).getTime() >= startTime);
  if (startIdx < 0) startIdx = 0;
  return {
    dates: RAW.dates.slice(startIdx),
    ks_rv: RAW.ks_rv.slice(startIdx),
    kq_rv: RAW.kq_rv.slice(startIdx),
    vkospi: RAW.vkospi.slice(startIdx),
    spread: RAW.spread.slice(startIdx),
    usdkrw: RAW.usdkrw.slice(startIdx),
  };
}

function renderCharts(days) {
  const s = sliceByDays(days);
  const commonScalesX = {
    ticks: { color: '#8b949e', maxTicksLimit: 8, font: { size: 10 } },
    grid: { color: 'rgba(255,255,255,0.05)' }
  };

  const rvDatasets = [
    {
      label: 'KOSPI RV20 (%)',
      data: s.ks_rv,
      borderColor: '#58a6ff',
      backgroundColor: 'rgba(88, 166, 255, 0.12)',
      borderWidth: 1.6,
      pointRadius: 0,
      fill: true,
      spanGaps: true,
      tension: 0.12
    },
    {
      label: 'KOSDAQ RV20 (%)',
      data: s.kq_rv,
      borderColor: '#8b949e',
      borderWidth: 1.2,
      borderDash: [3, 3],
      pointRadius: 0,
      fill: false,
      spanGaps: true,
      tension: 0.12
    }
  ];

  if (RAW.has_vkospi) {
    rvDatasets.unshift({
      label: 'VKOSPI (내재, %)',
      data: s.vkospi,
      borderColor: '#f78166',
      borderWidth: 2.0,
      pointRadius: 0,
      fill: false,
      spanGaps: true,
      tension: 0.12
    });
  }

  if (krRvChart) krRvChart.destroy();
  krRvChart = new Chart(document.getElementById('krRvChart'), {
    type: 'line',
    data: { labels: s.dates, datasets: rvDatasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { labels: { color: '#c9d1d9', boxWidth: 11, font: { size: 10.5 } } },
        hLinePlugin: { lines: [{ value: 25, color: '#ff7b72', scaleId: 'y' }] }
      },
      scales: {
        x: commonScalesX,
        y: {
          ticks: { color: '#8b949e', font: { size: 10 } },
          grid: { color: 'rgba(255,255,255,0.06)' }
        }
      }
    },
    plugins: [hLinePlugin]
  });

  if (spreadFxChart) spreadFxChart.destroy();
  spreadFxChart = new Chart(document.getElementById('spreadFxChart'), {
    type: 'line',
    data: {
      labels: s.dates,
      datasets: [
        {
          label: 'KOSPI - SPX RV20 (좌, %p)',
          data: s.spread,
          yAxisID: 'y',
          borderColor: '#3fb950',
          backgroundColor: 'rgba(63, 185, 80, 0.10)',
          borderWidth: 1.6,
          pointRadius: 0,
          fill: true,
          spanGaps: true,
          tension: 0.12
        },
        {
          label: 'USD/KRW (우, 원)',
          data: s.usdkrw,
          yAxisID: 'y1',
          borderColor: '#d29922',
          borderWidth: 1.5,
          pointRadius: 0,
          fill: false,
          spanGaps: true,
          tension: 0.12
        }
      ]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { labels: { color: '#c9d1d9', boxWidth: 11, font: { size: 10.5 } } },
        hLinePlugin: { lines: [{ value: 0, color: '#ff7b72', scaleId: 'y' }] }
      },
      scales: {
        x: commonScalesX,
        y: {
          position: 'left',
          ticks: { color: '#3fb950', font: { size: 10 } },
          grid: { color: 'rgba(255,255,255,0.06)' }
        },
        y1: {
          position: 'right',
          ticks: { color: '#d29922', font: { size: 10 } },
          grid: { drawOnChartArea: false }
        }
      }
    },
    plugins: [hLinePlugin]
  });
}

renderKpis();
renderCharts(365);

document.querySelectorAll('.btn').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    renderCharts(Number(btn.dataset.days));
  });
});
</script>
</body>
</html>
"""


def main() -> None:
    dataset = build_dataset()
    now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    html = (
        HTML_TEMPLATE.replace("__DATA_JSON__", json.dumps(dataset, ensure_ascii=False))
        .replace("__UPDATED__", now_str)
    )
    out_path = Path("docs/kr_volatility.html")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    print(
        f"Generated {out_path} (latest={dataset['latest']['date']}, "
        f"vkospi={dataset['latest']['vkospi']}, vk_date={dataset['latest']['vkospi_date']})"
    )


if __name__ == "__main__":
    main()
