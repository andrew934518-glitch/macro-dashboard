import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import yfinance as yf

KST = timezone(timedelta(hours=9))

SECTORS = {
    "XLK": {"name": "정보기술(IT)", "group": "cyclical", "color": "#38bdf8"},
    "XLF": {"name": "금융", "group": "cyclical", "color": "#f87171"},
    "XLY": {"name": "임의소비재", "group": "cyclical", "color": "#34d399"},
    "XLC": {"name": "커뮤니케이션", "group": "cyclical", "color": "#fb923c"},
    "XLI": {"name": "산업재", "group": "cyclical", "color": "#22d3ee"},
    "XLB": {"name": "소재", "group": "cyclical", "color": "#818cf8"},
    "XLE": {"name": "에너지", "group": "resource", "color": "#a3e635"},
    "XLV": {"name": "헬스케어", "group": "defensive", "color": "#c084fc"},
    "XLP": {"name": "필수소비재", "group": "defensive", "color": "#f472b6"},
    "XLU": {"name": "유틸리티", "group": "defensive", "color": "#e879f9"},
    "XLRE": {"name": "부동산", "group": "defensive", "color": "#fbbf24"},
}

SECTOR_KEYS = list(SECTORS.keys())
CYCLICAL_KEYS = ["XLK", "XLF", "XLY", "XLC", "XLI", "XLB"]
DEFENSIVE_KEYS = ["XLP", "XLU", "XLV"]


def download_prices() -> pd.DataFrame:
    tickers = SECTOR_KEYS + ["SPY"]
    df = yf.download(tickers, period="5y", auto_adjust=True, progress=False, threads=False)["Close"].dropna()
    if df.empty:
        time.sleep(5)
        df = yf.download(tickers, period="5y", auto_adjust=True, progress=False, threads=False)["Close"].dropna()
    if df.empty:
        raise RuntimeError("Failed to download sector ETF prices.")
    idx = pd.to_datetime(df.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    df.index = idx.normalize()
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df


def build_payload(df: pd.DataFrame) -> dict:
    end_date = df.index.max()
    period_specs = [
        ("3M", "최근 3개월", end_date - pd.DateOffset(months=3)),
        ("6M", "최근 6개월", end_date - pd.DateOffset(months=6)),
        ("1Y", "최근 1년", end_date - pd.DateOffset(years=1)),
        ("5Y", "최근 5년", df.index.min()),
    ]

    periods_data = {}
    for code, label, start_dt in period_specs:
        sub = df.loc[df.index >= start_dt]
        if code == "5Y" and len(sub) > 400:
            sub = sub.iloc[::3].copy()
            if sub.index[-1] != df.index[-1]:
                sub = pd.concat([sub, df.iloc[[-1]]])

        norm = sub.div(sub.iloc[0])
        rs = norm[SECTOR_KEYS].div(norm["SPY"], axis=0) * 100.0
        last_rs = rs.iloc[-1]
        last_abs = (norm[SECTOR_KEYS].iloc[-1] - 1.0) * 100.0
        spy_ret = float((norm["SPY"].iloc[-1] - 1.0) * 100.0)

        ranking = []
        for tk in SECTOR_KEYS:
            ranking.append({
                "ticker": tk,
                "name": SECTORS[tk]["name"],
                "group": SECTORS[tk]["group"],
                "color": SECTORS[tk]["color"],
                "rs": round(float(last_rs[tk]), 2),
                "excess": round(float(last_rs[tk] - 100.0), 2),
                "abs_ret": round(float(last_abs[tk]), 1),
            })
        ranking.sort(key=lambda x: x["rs"], reverse=True)

        cyc_avg = float(last_rs[CYCLICAL_KEYS].mean())
        def_avg = float(last_rs[DEFENSIVE_KEYS].mean())
        cyc_def_spread = round(cyc_avg - def_avg, 2)

        periods_data[code] = {
            "label": label,
            "spy_ret": round(spy_ret, 1),
            "cyc_def_spread": cyc_def_spread,
            "dates": [d.strftime("%Y-%m-%d") for d in rs.index],
            "series": {tk: [round(float(v), 2) for v in rs[tk].tolist()] for tk in SECTOR_KEYS},
            "ranking": ranking,
        }

    return {
        "as_of": end_date.strftime("%Y-%m-%d"),
        "updated_kst": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "meta": SECTORS,
        "periods": periods_data,
    }


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>미국 11개 섹터 S&P 500 대비 상대강도</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: #191919;
    color: #e6e6e6;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans KR", sans-serif;
    padding: 12px;
  }
  .card {
    background: #202020;
    border: 1px solid #2e2e2e;
    border-radius: 10px;
    padding: 14px 16px;
  }
  .header {
    display: flex; justify-content: space-between; align-items: center;
    flex-wrap: wrap; gap: 8px; margin-bottom: 10px;
  }
  .title-wrap { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  h2 { font-size: 14px; font-weight: 700; color: #f3f4f6; }
  .updated { font-size: 11px; color: #8b949e; margin-top: 2px; }
  .controls { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .tabs, .btn-group {
    display: inline-flex; background: #171717; border: 1px solid #303030;
    border-radius: 6px; padding: 2px; gap: 2px;
  }
  .tab-btn, .p-btn {
    background: transparent; color: #9ca3af; border: none; border-radius: 4px;
    padding: 4px 9px; font-size: 11px; font-weight: 600; cursor: pointer;
  }
  .tab-btn.active { background: #2c2c2c; color: #ffffff; }
  .p-btn.active { background: #3b6ea5; color: #ffffff; }
  .summary-bar {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 8px; background: #181818; border: 1px solid #2b2b2b; border-radius: 7px;
    padding: 8px 10px; margin-bottom: 12px; font-size: 11.5px;
  }
  .group-chips { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
  .lbl { color: #8b949e; font-size: 11px; font-weight: 600; margin-right: 2px; }
  .chip {
    padding: 2px 7px; border-radius: 4px; font-size: 11px; font-weight: 600;
    font-family: ui-monospace, Menlo, monospace;
  }
  .chip-up { background: rgba(16, 185, 129, 0.14); color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.28); }
  .chip-dn { background: rgba(248, 113, 113, 0.14); color: #fca5a5; border: 1px solid rgba(248, 113, 113, 0.28); }
  .chip-rot-on { background: rgba(56, 189, 248, 0.14); color: #7dd3fc; border: 1px solid rgba(56, 189, 248, 0.30); }
  .chip-rot-off { background: rgba(245, 158, 11, 0.16); color: #fcd34d; border: 1px solid rgba(245, 158, 11, 0.30); }
  .chart-box { position: relative; height: 340px; width: 100%; }
  .footnote {
    margin-top: 10px; font-size: 11px; color: #7d8590; line-height: 1.45;
    display: flex; justify-content: space-between; flex-wrap: wrap; gap: 6px;
  }
</style>
</head>
<body>
  <div class="card">
    <div class="header">
      <div>
        <div class="title-wrap">
          <h2 id="chartTitle">미국 11개 섹터 S&P 500(SPY) 대비 상대강도</h2>
          <div class="tabs">
            <button class="tab-btn active" data-view="line">상대강도 추이</button>
            <button class="tab-btn" data-view="bar">기간별 랭킹</button>
          </div>
        </div>
        <div class="updated" id="metaLine"></div>
      </div>
      <div class="controls">
        <div class="btn-group">
          <button class="p-btn" data-period="3M">3M</button>
          <button class="p-btn active" data-period="6M">6M</button>
          <button class="p-btn" data-period="1Y">1Y</button>
          <button class="p-btn" data-period="5Y">5Y</button>
        </div>
      </div>
    </div>

    <div class="summary-bar" id="summaryBar"></div>
    <div class="chart-box"><canvas id="sectorChart"></canvas></div>

    <div class="footnote">
      <span>※ 기준선 100 상회 = SPY 초과수익(주도 섹터) · 추이 차트는 상위 3 / 하위 3 섹터 실선 강조, 중간 5개는 반투명 표시 (범례 클릭으로 개별 토글)</span>
      <span id="spyMeta"></span>
    </div>
  </div>

<script>
const RAW = __DATA_JSON__;
let curPeriod = '6M';
let curView = 'line';
let chart = null;

const refLinePlugin = {
  id: 'refLinePlugin',
  afterDatasetsDraw(c, args, opts) {
    if (!opts || opts.axis === undefined) return;
    const { ctx, chartArea: { left, right, top, bottom }, scales } = c;
    ctx.save();
    ctx.setLineDash([5, 4]);
    ctx.strokeStyle = 'rgba(255,255,255,0.28)';
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    if (opts.axis === 'y') {
      const y = scales.y.getPixelForValue(opts.value);
      if (y >= top && y <= bottom) { ctx.moveTo(left, y); ctx.lineTo(right, y); }
    } else {
      const x = scales.x.getPixelForValue(opts.value);
      if (x >= left && x <= right) { ctx.moveTo(x, top); ctx.lineTo(x, bottom); }
    }
    ctx.stroke();
    ctx.restore();
  }
};

function renderSummary(P) {
  const top3 = P.ranking.slice(0, 3);
  const bot3 = P.ranking.slice(-3).reverse();
  const spread = P.cyc_def_spread;
  const rotCls = spread >= 0 ? 'chip-rot-on' : 'chip-rot-off';
  const rotLabel = spread >= 2 ? '경기민감 우위 (Risk-On)'
    : spread <= -2 ? '방어섹터 우위 (Defensive)' : '로테이션 중립';

  document.getElementById('chartTitle').textContent =
    `미국 11개 섹터 S&P 500(SPY) 대비 상대강도 (${P.label}, 기준=100)`;
  document.getElementById('metaLine').textContent =
    `기준일: ${RAW.as_of} | Updated: ${RAW.updated_kst}`;
  document.getElementById('spyMeta').textContent =
    `동일 기간 SPY 절대수익률: ${P.spy_ret >= 0 ? '+' : ''}${P.spy_ret}%`;

  const fmtChip = (r, cls) =>
    `<span class="chip ${cls}">${r.ticker} ${r.rs.toFixed(1)} (${r.excess >= 0 ? '+' : ''}${r.excess.toFixed(1)})</span>`;

  document.getElementById('summaryBar').innerHTML = `
    <div class="group-chips">
      <span class="lbl">강세 TOP 3</span>
      ${top3.map(r => fmtChip(r, 'chip-up')).join('')}
    </div>
    <div class="group-chips">
      <span class="lbl">약세 BOTTOM 3</span>
      ${bot3.map(r => fmtChip(r, 'chip-dn')).join('')}
    </div>
    <div class="group-chips">
      <span class="chip ${rotCls}">${rotLabel} ${spread >= 0 ? '+' : ''}${spread.toFixed(1)}pt</span>
    </div>
  `;
}

function renderChart() {
  const P = RAW.periods[curPeriod];
  renderSummary(P);

  const ctx = document.getElementById('sectorChart').getContext('2d');
  if (chart) chart.destroy();

  if (curView === 'line') {
    const highlightSet = new Set([
      ...P.ranking.slice(0, 3).map(r => r.ticker),
      ...P.ranking.slice(-3).map(r => r.ticker),
    ]);
    const datasets = P.ranking.map(r => {
      const hi = highlightSet.has(r.ticker);
      return {
        label: `${r.name} (${r.ticker})`,
        data: P.series[r.ticker],
        borderColor: hi ? r.color : r.color + '55',
        borderWidth: hi ? 2.2 : 1.15,
        pointRadius: 0,
        tension: 0.12,
      };
    });

    chart = new Chart(ctx, {
      type: 'line',
      data: { labels: P.dates, datasets },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: {
            position: 'bottom',
            labels: { color: '#cbd5e1', boxWidth: 11, font: { size: 10.5 }, padding: 10 }
          },
          refLinePlugin: { axis: 'y', value: 100 }
        },
        scales: {
          x: { ticks: { color: '#8b949e', maxTicksLimit: 8, font: { size: 10.5 } }, grid: { color: 'rgba(255,255,255,0.04)' } },
          y: { ticks: { color: '#8b949e', font: { size: 10.5 } }, grid: { color: 'rgba(255,255,255,0.06)' } }
        }
      },
      plugins: [refLinePlugin]
    });
  } else {
    const labels = P.ranking.map(r => `${r.name} (${r.ticker})`);
    const vals = P.ranking.map(r => r.excess);
    const bgColors = P.ranking.map(r => r.excess >= 0 ? 'rgba(16, 185, 129, 0.72)' : 'rgba(248, 113, 113, 0.72)');
    const bdColors = P.ranking.map(r => r.excess >= 0 ? '#10b981' : '#f87171');

    chart = new Chart(ctx, {
      type: 'bar',
      data: {
        labels,
        datasets: [{
          label: 'SPY 대비 초과 상대강도 (pt)',
          data: vals,
          backgroundColor: bgColors,
          borderColor: bdColors,
          borderWidth: 1,
          borderRadius: 4,
        }]
      },
      options: {
        indexAxis: 'y',
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: (c) => {
                const r = P.ranking[c.dataIndex];
                return `상대강도 ${r.rs.toFixed(1)} (${r.excess >= 0 ? '+' : ''}${r.excess.toFixed(1)}pt) · 절대수익 ${r.abs_ret >= 0 ? '+' : ''}${r.abs_ret}%`;
              }
            }
          },
          refLinePlugin: { axis: 'x', value: 0 }
        },
        scales: {
          x: {
            ticks: { color: '#9ca3af', font: { size: 10.5 }, callback: v => (v >= 0 ? '+' : '') + v + 'pt' },
            grid: { color: 'rgba(255,255,255,0.06)' }
          },
          y: {
            ticks: { color: '#e5e7eb', font: { size: 11 } },
            grid: { display: false }
          }
        }
      },
      plugins: [refLinePlugin]
    });
  }
}

document.querySelectorAll('.p-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.p-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    curPeriod = btn.dataset.period;
    renderChart();
  });
});

document.querySelectorAll('.tab-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    curView = btn.dataset.view;
    renderChart();
  });
});

renderChart();
</script>
</body>
</html>
"""


def main() -> None:
    df = download_prices()
    payload = build_payload(df)
    html = HTML_TEMPLATE.replace("__DATA_JSON__", json.dumps(payload, ensure_ascii=False))
    out_path = Path("docs/sector_rs.html")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    print(f"Generated {out_path} (as_of={payload['as_of']})")


if __name__ == "__main__":
    main()
