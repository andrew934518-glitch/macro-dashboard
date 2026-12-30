import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

KST = timezone(timedelta(hours=9))


def fetch_close(symbol: str, period: str = "6y") -> pd.Series:
    hist = yf.Ticker(symbol).history(period=period, auto_adjust=False)
    if hist.empty or "Close" not in hist.columns:
        raise RuntimeError(f"데이터 조회 실패: {symbol}")
    s = hist["Close"].dropna()
    if s.index.tz is not None:
        s.index = s.index.tz_localize(None)
    s.index = s.index.normalize()
    s = s[~s.index.duplicated(keep="last")]
    return s


def pct_rank_last(s: pd.Series) -> int | None:
    s = s.dropna()
    if s.empty:
        return None
    last = s.iloc[-1]
    return int(round(float((s <= last).mean() * 100.0)))


def build_dataset() -> dict:
    vix = fetch_close("^VIX").rename("VIX")
    vix3m = fetch_close("^VIX3M").rename("VIX3M")
    spx = fetch_close("^GSPC").rename("SPX")
    skew = fetch_close("^SKEW").rename("SKEW")

    spx_log_ret = np.log(spx / spx.shift(1))
    rv20 = (spx_log_ret.rolling(20).std() * np.sqrt(252) * 100).rename("RV20")

    df = pd.concat([vix, vix3m, rv20, skew], axis=1).sort_index()
    df["SKEW"] = df["SKEW"].ffill(limit=5)
    df = df.dropna(subset=["VIX", "VIX3M", "RV20"])

    df["RATIO"] = df["VIX"] / df["VIX3M"]
    df["VRP"] = df["VIX"] - df["RV20"]

    cutoff = df.index.max() - pd.DateOffset(years=5)
    df = df[df.index >= cutoff]

    def to_list(series: pd.Series, digits: int = 2) -> list:
        return [None if pd.isna(v) else round(float(v), digits) for v in series]

    latest = df.iloc[-1]
    return {
        "dates": [d.strftime("%Y-%m-%d") for d in df.index],
        "ratio": to_list(df["RATIO"], 3),
        "vix": to_list(df["VIX"], 2),
        "vrp": to_list(df["VRP"], 2),
        "skew": to_list(df["SKEW"], 1),
        "latest": {
            "date": df.index[-1].strftime("%Y-%m-%d"),
            "ratio": round(float(latest["RATIO"]), 3),
            "ratio_pct": pct_rank_last(df["RATIO"]),
            "vix": round(float(latest["VIX"]), 2),
            "vix_pct": pct_rank_last(df["VIX"]),
            "rv20": round(float(latest["RV20"]), 2),
            "vrp": round(float(latest["VRP"]), 2),
            "vrp_pct": pct_rank_last(df["VRP"]),
            "skew": None if pd.isna(latest["SKEW"]) else round(float(latest["SKEW"]), 1),
            "skew_pct": pct_rank_last(df["SKEW"]),
        },
    }


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>미국 옵션 변동성 레짐 모니터</title>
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
  .kpi-label { font-size: 10.5px; color: #8b949e; margin-bottom: 3px; display: flex; justify-content: space-between; }
  .pct-tag { font-size: 9.5px; color: #6b7280; }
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
        <h2>미국 옵션 변동성 레짐 모니터 (VIX 기간구조 · VRP · SKEW)</h2>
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

    <div class="chart-title">1. 변동성 기간구조 (VIX / VIX3M) — 1.0 돌파 시 백워데이션(단기 공포)</div>
    <div class="chart-box"><canvas id="ratioChart"></canvas></div>

    <div class="chart-title">2. 변동성 프리미엄 (VIX - RV20, 좌축) vs 꼬리위험 지수 (SKEW, 우축)</div>
    <div class="chart-box"><canvas id="vrpChart"></canvas></div>

    <div class="footnote">
      ※ 판독 기준: VIX/VIX3M &ge; 1.0(백워데이션·강제청산 경계) | VIX-RV20 &lt; 0(실현변동성 역전·딜러 헤지 부담) | SKEW &ge; 145(외가격 풋 꼬리위험 헤지 과열) | 우측 상단 %ile은 최근 5년 역사적 백분위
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
      ctx.strokeStyle = line.color || '#f85149';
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
  let headline = '골디락스 (안정 콘탱고)';
  let guide = '기간구조·프리미엄 정상 — 기본 월말 규율 유지 및 눌림 추세 우호.';

  if (L.ratio >= 1.0 || L.vix >= 25) {
    cls = 'danger';
    headline = '단기 공포 · 백워데이션 경계';
    guide = '강제청산·급등락 구간 — 레버리지 금지, 패닉 매도 대신 월말 방어 시그널 및 1.0 하향 복귀 대기.';
  } else if (L.ratio >= 0.93) {
    cls = 'warn';
    headline = '기간구조 경계 근접';
    guide = 'VIX/VIX3M 1.0 근접 — 신규 위험자산 진입 분할 접근 및 백워데이션 전환 여부 주시.';
  } else if (L.vrp < 0 || (L.skew !== null && L.skew >= 145)) {
    cls = 'warn';
    headline = '얇은 얼음 (겉은 콘탱고 · 내부 경계)';
    guide = 'VRP 역전 또는 꼬리위험 헤지 과열 — 보유 유지하되 레버리지·추격매수 자제, 1.0 돌파만 감시.';
  }

  bar.className = 'regime-bar ' + cls;
  bar.innerHTML = `<b>자동 진단 · ${headline}:</b> ${guide}`;
}

function renderKpis() {
  const L = RAW.latest;
  document.getElementById('base-date').textContent = L.date;
  renderRegimeSummary(L);

  const ratioStatus = L.ratio >= 1.0
    ? ['백워데이션 (공포 경계)', 'danger']
    : L.ratio >= 0.93
      ? ['경계 근접', 'warn']
      : ['콘탱고 (안정)', 'ok'];

  const vrpStatus = L.vrp < 0
    ? ['역전 (변동성 증폭 주의)', 'danger']
    : L.vrp < 2.0
      ? ['프리미엄 축소', 'warn']
      : ['정상 프리미엄', 'ok'];

  const skewVal = L.skew === null ? 'N/A' : L.skew.toFixed(1);
  const skewStatus = L.skew === null
    ? ['데이터 대기', 'warn']
    : L.skew >= 145
      ? ['꼬리위험 헤지 과열', 'danger']
      : L.skew >= 135
        ? ['헤지 수요 증가', 'warn']
        : ['정상 범위', 'ok'];

  const vixStatus = L.vix >= 25
    ? ['고변동성 국면', 'danger']
    : L.vix >= 18
      ? ['주의 구간', 'warn']
      : ['저변동성 국면', 'ok'];

  const pTag = (p) => (p === null || p === undefined) ? '' : `5Y ${p}%`;

  const items = [
    { label: 'VIX / VIX3M', pct: pTag(L.ratio_pct), val: L.ratio.toFixed(3), sub: ratioStatus[0], cls: ratioStatus[1] },
    { label: 'VIX (RV20 ' + L.rv20.toFixed(1) + ')', pct: pTag(L.vix_pct), val: L.vix.toFixed(2), sub: vixStatus[0], cls: vixStatus[1] },
    { label: 'VIX - RV20 (VRP)', pct: pTag(L.vrp_pct), val: (L.vrp >= 0 ? '+' : '') + L.vrp.toFixed(2) + 'pt', sub: vrpStatus[0], cls: vrpStatus[1] },
    { label: 'CBOE SKEW', pct: pTag(L.skew_pct), val: skewVal, sub: skewStatus[0], cls: skewStatus[1] },
  ];

  document.getElementById('kpi-grid').innerHTML = items.map(i => `
    <div class="kpi">
      <div class="kpi-label"><span>${i.label}</span><span class="pct-tag">${i.pct}</span></div>
      <div class="kpi-val ${i.cls}">${i.val}</div>
      <div class="kpi-sub ${i.cls}">${i.sub}</div>
    </div>
  `).join('');
}

let ratioChart = null;
let vrpChart = null;

function sliceByDays(days) {
  const lastDate = new Date(RAW.dates[RAW.dates.length - 1]);
  const startTime = lastDate.getTime() - days * 86400 * 1000;
  let startIdx = RAW.dates.findIndex(d => new Date(d).getTime() >= startTime);
  if (startIdx < 0) startIdx = 0;
  return {
    dates: RAW.dates.slice(startIdx),
    ratio: RAW.ratio.slice(startIdx),
    vrp: RAW.vrp.slice(startIdx),
    skew: RAW.skew.slice(startIdx),
  };
}

function renderCharts(days) {
  const s = sliceByDays(days);
  const commonScalesX = {
    ticks: { color: '#8b949e', maxTicksLimit: 8, font: { size: 10 } },
    grid: { color: 'rgba(255,255,255,0.05)' }
  };

  if (ratioChart) ratioChart.destroy();
  ratioChart = new Chart(document.getElementById('ratioChart'), {
    type: 'line',
    data: {
      labels: s.dates,
      datasets: [{
        label: 'VIX / VIX3M',
        data: s.ratio,
        borderColor: '#58a6ff',
        backgroundColor: 'rgba(88, 166, 255, 0.12)',
        borderWidth: 1.8,
        pointRadius: 0,
        fill: true,
        spanGaps: true,
        tension: 0.12
      }]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { display: false },
        hLinePlugin: { lines: [{ value: 1.0, color: '#ff7b72', scaleId: 'y' }] }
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

  if (vrpChart) vrpChart.destroy();
  vrpChart = new Chart(document.getElementById('vrpChart'), {
    type: 'line',
    data: {
      labels: s.dates,
      datasets: [
        {
          label: 'VIX - RV20 (좌)',
          data: s.vrp,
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
          label: 'SKEW (우)',
          data: s.skew,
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
        legend: {
          labels: { color: '#c9d1d9', boxWidth: 11, font: { size: 10.5 } }
        },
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
    out_path = Path("docs/volatility_regime.html")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    print(f"Generated {out_path} (latest={dataset['latest']['date']})")


if __name__ == "__main__":
    main()
