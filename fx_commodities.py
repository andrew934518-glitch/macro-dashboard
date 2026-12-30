import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

KST = ZoneInfo("Asia/Seoul")
DATA_DIR = Path("docs/data")
JSON_PATH = DATA_DIR / "fx_commodities.json"
HTML_PATH = Path("docs/fx_commodities.html")

TICKERS = {
    "dxy": "DX-Y.NYB",
    "usdkrw": "KRW=X",
    "usdjpy": "JPY=X",
    "usdcny": "CNY=X",
    "us10y": "^TNX",
    "copper": "HG=F",
    "gold": "GC=F",
    "wti": "CL=F",
}


def fetch_close_series(symbol: str, period: str = "3y") -> pd.Series:
    df = yf.download(symbol, period=period, interval="1d", auto_adjust=True, progress=False)
    if df is None or df.empty:
        raise ValueError(f"Empty data for {symbol}")
    close = df["Close"]
    if isinstance(close, pd.DataFrame):
        close = close.iloc[:, 0]
    close = close.dropna().copy()
    idx = pd.to_datetime(close.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    close.index = idx.normalize()
    close = close[~close.index.duplicated(keep="last")].sort_index()
    return close


def raw_kpi_pct(s: pd.Series, digits: int = 2) -> dict:
    s = s.dropna()
    val = float(s.iloc[-1])
    prev = float(s.iloc[-2]) if len(s) >= 2 else val
    chg = ((val / prev) - 1.0) * 100.0 if prev else 0.0
    chg_20d = ((val / float(s.iloc[-21])) - 1.0) * 100.0 if len(s) >= 21 and float(s.iloc[-21]) else None
    return {
        "val": round(val, digits),
        "chg": round(chg, 2),
        "chg_20d": round(chg_20d, 1) if chg_20d is not None else None,
        "date": s.index[-1].strftime("%m-%d"),
    }


def raw_kpi_bp(s: pd.Series, digits: int = 2) -> dict:
    s = s.dropna()
    val = float(s.iloc[-1])
    prev = float(s.iloc[-2]) if len(s) >= 2 else val
    chg_bp = (val - prev) * 100.0
    chg_20d_bp = (val - float(s.iloc[-21])) * 100.0 if len(s) >= 21 else None
    return {
        "val": round(val, digits),
        "chg_bp": round(chg_bp, 1),
        "chg_20d_bp": round(chg_20d_bp, 1) if chg_20d_bp is not None else None,
        "date": s.index[-1].strftime("%m-%d"),
    }


def build_dataset() -> dict:
    series_map = {}
    errors = []
    for key, sym in TICKERS.items():
        try:
            series_map[key] = fetch_close_series(sym)
        except Exception as exc:
            errors.append(f"{key}({sym}): {exc}")

    required = ["dxy", "usdkrw", "usdjpy", "usdcny", "us10y", "copper", "gold", "wti"]
    missing = [k for k in required if k not in series_map or len(series_map[k]) < 30]
    if missing:
        raise RuntimeError(f"Missing critical series: {missing} | errors={errors}")

    # 원본 미보간 시계열로 KPI 1D/20D 등락률 산출 (아시아장 시차 ffill +0bp 버그 방지)
    cg_raw_df = pd.concat(
        [series_map["copper"].rename("c"), series_map["gold"].rename("g")], axis=1
    ).dropna()
    cg_raw = (cg_raw_df["c"] / cg_raw_df["g"]) * 1000.0

    # 차트 및 20일 상관계수용 정렬 테이블
    df = pd.DataFrame(series_map).sort_index()
    df = df.ffill(limit=5).dropna()
    df = df.tail(520)  # 약 2년 영업일
    df["copper_gold"] = (df["copper"] / df["gold"]) * 1000.0

    # USD/KRW vs DXY 20영업일 일간수익률 상관계수 (공통 거래일 기준)
    pair_raw = pd.concat(
        [series_map["usdkrw"].rename("usdkrw"), series_map["dxy"].rename("dxy")], axis=1
    ).dropna()
    pct = pair_raw.pct_change()
    corr_20d = pct["usdkrw"].rolling(20).corr(pct["dxy"]).iloc[-1]
    corr_20d = None if pd.isna(corr_20d) else round(float(corr_20d), 2)

    now_kst = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    return {
        "status": "OK",
        "updated_kst": now_kst,
        "as_of_date": df.index[-1].strftime("%Y-%m-%d"),
        "error": None,
        "kpi": {
            "dxy": raw_kpi_pct(series_map["dxy"], 2),
            "usdkrw": raw_kpi_pct(series_map["usdkrw"], 1),
            "us10y": raw_kpi_bp(series_map["us10y"], 2),
            "copper_gold": raw_kpi_pct(cg_raw, 3),
            "wti": raw_kpi_pct(series_map["wti"], 2),
            "corr_krw_dxy_20d": corr_20d,
        },
        "dates": [d.strftime("%Y-%m-%d") for d in df.index],
        "series": {
            col: [round(float(v), 4) for v in df[col].tolist()]
            for col in ["dxy", "usdkrw", "usdjpy", "usdcny", "us10y", "copper_gold", "wti"]
        },
    }


def render_html(payload: dict) -> str:
    data_json = json.dumps(payload, ensure_ascii=False)
    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>FX & Commodities Monitor</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>
<style>
  :root {{
    color-scheme: dark;
    --bg: #14171f;
    --card: #1a1e29;
    --border: #282e3d;
    --text: #e5e9f0;
    --muted: #8b94a8;
    --up: #ef5350;
    --down: #42a5f5;
    --ok: #2ecc71;
    --stale: #f39c12;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    padding: 14px;
  }}
  .header {{
    display: flex; justify-content: space-between; align-items: center;
    flex-wrap: wrap; gap: 10px; margin-bottom: 12px;
  }}
  .title-wrap {{ display: flex; align-items: center; gap: 8px; }}
  .title {{ font-size: 14px; font-weight: 700; }}
  .badge {{
    font-size: 11px; font-weight: 700; padding: 2px 7px; border-radius: 4px;
    background: rgba(46, 204, 113, 0.15); color: var(--ok);
  }}
  .badge.stale {{ background: rgba(243, 156, 18, 0.18); color: var(--stale); }}
  .meta {{ font-size: 11px; color: var(--muted); }}
  .controls {{ display: flex; gap: 6px; align-items: center; }}
  .btn {{
    background: var(--card); color: var(--muted); border: 1px solid var(--border);
    padding: 4px 9px; border-radius: 5px; font-size: 11px; cursor: pointer;
  }}
  .btn.active {{ background: #2b354a; color: #fff; border-color: #4b628f; }}
  .kpi-grid {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr));
    gap: 8px; margin-bottom: 12px;
  }}
  .kpi {{
    background: var(--card); border: 1px solid var(--border);
    border-radius: 8px; padding: 10px 12px;
  }}
  .kpi-label {{ font-size: 11px; color: var(--muted); margin-bottom: 4px; display: flex; justify-content: space-between; }}
  .kpi-date {{ font-size: 10px; color: #64748b; }}
  .kpi-val {{ font-size: 16px; font-weight: 700; font-family: ui-monospace, Menlo, monospace; }}
  .kpi-sub {{ font-size: 11px; margin-top: 3px; color: var(--muted); }}
  .pos {{ color: var(--up); }}
  .neg {{ color: var(--down); }}
  .charts-grid {{
    display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px;
  }}
  .card {{
    background: var(--card); border: 1px solid var(--border);
    border-radius: 8px; padding: 12px;
  }}
  .card.full {{ grid-column: 1 / -1; }}
  .card-title {{ font-size: 12px; font-weight: 600; margin-bottom: 8px; color: #cfd6e6; }}
  .canvas-box {{ position: relative; height: 220px; }}
  .footnote {{
    margin-top: 10px; font-size: 11px; color: #7c859a; line-height: 1.5;
  }}
  @media (max-width: 820px) {{ .charts-grid {{ grid-template-columns: 1fr; }} }}
</style>
</head>
<body>
  <div class="header">
    <div>
      <div class="title-wrap">
        <span class="title">환율 · 원자재 거시 전이 모니터</span>
        <span id="statusBadge" class="badge">OK</span>
      </div>
      <div id="metaInfo" class="meta"></div>
    </div>
    <div class="controls">
      <button class="btn" data-days="65">3M</button>
      <button class="btn active" data-days="130">6M</button>
      <button class="btn" data-days="260">1Y</button>
      <button class="btn" data-days="520">2Y</button>
    </div>
  </div>

  <div id="kpiGrid" class="kpi-grid"></div>

  <div class="charts-grid">
    <div class="card">
      <div class="card-title">1. 주요 통화 달러 대비 상대 추이 (기간 시작=100, 상승=달러 강세)</div>
      <div class="canvas-box"><canvas id="fxChart"></canvas></div>
    </div>
    <div class="card">
      <div class="card-title">2. 원/달러 환율(좌) vs 미국 10년물 국채금리(우, %)</div>
      <div class="canvas-box"><canvas id="krwRateChart"></canvas></div>
    </div>
    <div class="card full">
      <div class="card-title">3. 구리/금 비율(좌, 경기 기대) vs WTI 원유(우, $/bbl)</div>
      <div class="canvas-box"><canvas id="commChart"></canvas></div>
    </div>
  </div>

  <div class="footnote">
    ※ 판독 기준: 구리/금 비율 상승(경기 기대·금리 상방) vs 하락 + WTI 급등(스태그플레이션 경계) | KRW-DXY 20D 상관계수 &lt; 0.20(글로벌 달러와 탈동조화 · 국내 수출·외국인 수급 주도) | 각 KPI 등락률은 시차 왜곡 방지를 위해 원본 최종 종가 기준 산출
  </div>

<script>
const RAW = {data_json};
let charts = [];

function initHeaderAndKpi() {{
  const badge = document.getElementById("statusBadge");
  badge.textContent = RAW.status;
  if (RAW.status !== "OK") badge.classList.add("stale");
  document.getElementById("metaInfo").textContent =
    `기준일: ${{RAW.as_of_date}} | 갱신: ${{RAW.updated_kst}}` + (RAW.error ? ` | 사유: ${{RAW.error}}` : "");

  const k = RAW.kpi;
  const fmtChg = (v, unit="%") =>
    `<span class="${{v >= 0 ? "pos" : "neg"}}">${{v >= 0 ? "+" : ""}}${{v}}${{unit}}</span>`;
  const fmt20 = (v, unit="%") =>
    (v === null || v === undefined) ? "" : ` · 20D ${{v >= 0 ? "+" : ""}}${{v}}${{unit}}`;

  const corr = k.corr_krw_dxy_20d;
  const corrSub = corr === null ? "계산 대기"
    : corr < 0.2 ? "탈동조화 (국내 수급 주도)"
    : corr >= 0.5 ? "글로벌 달러 연동 강함"
    : "부분 연동 구간";

  const cards = [
    ["DXY 달러인덱스", k.dxy.date || "", k.dxy.val, fmtChg(k.dxy.chg) + fmt20(k.dxy.chg_20d)],
    ["USD/KRW", k.usdkrw.date || "", k.usdkrw.val.toLocaleString(), fmtChg(k.usdkrw.chg) + fmt20(k.usdkrw.chg_20d)],
    ["미국 10Y 금리", k.us10y.date || "", `${{k.us10y.val}}%`, fmtChg(k.us10y.chg_bp, "bp") + fmt20(k.us10y.chg_20d_bp, "bp")],
    ["KRW-DXY 20D 상관", "", corr ?? "N/A", corrSub],
    ["구리/금 비율 (x1000)", k.copper_gold.date || "", k.copper_gold.val, fmtChg(k.copper_gold.chg) + fmt20(k.copper_gold.chg_20d)],
    ["WTI 원유 ($/bbl)", k.wti.date || "", k.wti.val, fmtChg(k.wti.chg) + fmt20(k.wti.chg_20d)],
  ];
  document.getElementById("kpiGrid").innerHTML = cards.map(([l, dt, v, s]) =>
    `<div class="kpi"><div class="kpi-label"><span>${{l}}</span><span class="kpi-date">${{dt}}</span></div><div class="kpi-val">${{v}}</div><div class="kpi-sub">${{s}}</div></div>`
  ).join("");
}}

function rebase(arr) {{
  const base = arr[0] || 1;
  return arr.map(v => +(v / base * 100).toFixed(2));
}}

function baseOptions(dual = false) {{
  const scales = {{
    x: {{ ticks: {{ color: "#8b94a8", maxTicksLimit: 7, font: {{ size: 10 }} }}, grid: {{ color: "#232836" }} }},
    y: {{ position: "left", ticks: {{ color: "#8b94a8", font: {{ size: 10 }} }}, grid: {{ color: "#232836" }} }},
  }};
  if (dual) {{
    scales.y1 = {{ position: "right", ticks: {{ color: "#8b94a8", font: {{ size: 10 }} }}, grid: {{ drawOnChartArea: false }} }};
  }}
  return {{
    responsive: true, maintainAspectRatio: false, interaction: {{ mode: "index", intersect: false }},
    plugins: {{ legend: {{ labels: {{ color: "#cfd6e6", boxWidth: 10, font: {{ size: 11 }} }} }} }},
    elements: {{ point: {{ radius: 0 }}, line: {{ borderWidth: 1.8 }} }},
    scales
  }};
}}

function renderCharts(days) {{
  charts.forEach(c => c.destroy());
  charts = [];
  const total = RAW.dates.length;
  const start = Math.max(0, total - days);
  const labels = RAW.dates.slice(start);
  const sl = key => RAW.series[key].slice(start);

  charts.push(new Chart(document.getElementById("fxChart"), {{
    type: "line",
    data: {{
      labels,
      datasets: [
        {{ label: "DXY", data: rebase(sl("dxy")), borderColor: "#60a5fa" }},
        {{ label: "USD/KRW", data: rebase(sl("usdkrw")), borderColor: "#f87171" }},
        {{ label: "USD/JPY", data: rebase(sl("usdjpy")), borderColor: "#fbbf24" }},
        {{ label: "USD/CNY", data: rebase(sl("usdcny")), borderColor: "#34d399" }},
      ]
    }},
    options: baseOptions(false)
  }}));

  charts.push(new Chart(document.getElementById("krwRateChart"), {{
    type: "line",
    data: {{
      labels,
      datasets: [
        {{ label: "USD/KRW (좌)", data: sl("usdkrw"), borderColor: "#f87171", yAxisID: "y" }},
        {{ label: "US 10Y % (우)", data: sl("us10y"), borderColor: "#a78bfa", yAxisID: "y1" }},
      ]
    }},
    options: baseOptions(true)
  }}));

  charts.push(new Chart(document.getElementById("commChart"), {{
    type: "line",
    data: {{
      labels,
      datasets: [
        {{ label: "Copper/Gold x1000 (좌)", data: sl("copper_gold"), borderColor: "#38bdf8", yAxisID: "y" }},
        {{ label: "WTI $/bbl (우)", data: sl("wti"), borderColor: "#fb923c", yAxisID: "y1" }},
      ]
    }},
    options: baseOptions(true)
  }}));
}}

document.querySelectorAll(".btn").forEach(btn => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll(".btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    renderCharts(Number(btn.dataset.days));
  }});
}});

initHeaderAndKpi();
renderCharts(130);
</script>
</body>
</html>
"""


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        payload = build_dataset()
    except Exception as exc:
        if JSON_PATH.exists():
            payload = json.loads(JSON_PATH.read_text(encoding="utf-8"))
            payload["status"] = "STALE"
            payload["error"] = str(exc)[:120]
        else:
            raise

    JSON_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    HTML_PATH.write_text(render_html(payload), encoding="utf-8")
    print(f"Generated {JSON_PATH} and {HTML_PATH} (status={payload['status']})")


if __name__ == "__main__":
    main()
