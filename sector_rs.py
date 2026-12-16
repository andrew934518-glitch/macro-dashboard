import time
import yfinance as yf
import plotly.graph_objects as go

sectors = {
    "XLK": "정보기술(IT)", "XLF": "금융", "XLY": "임의소비재",
    "XLV": "헬스케어", "XLC": "커뮤니케이션", "XLI": "산업재",
    "XLP": "필수소비재", "XLE": "에너지", "XLU": "유틸리티",
    "XLRE": "부동산", "XLB": "소재"
}
tickers = list(sectors.keys()) + ["SPY"]

df = yf.download(tickers, period="6mo", auto_adjust=True, progress=False, threads=False)["Close"].dropna()
if df.empty:
    time.sleep(5)
    df = yf.download(tickers, period="6mo", auto_adjust=True, progress=False, threads=False)["Close"].dropna()

norm = df.div(df.iloc[0])
rs = norm[list(sectors.keys())].div(norm["SPY"], axis=0) * 100

fig = go.Figure()
for ticker, name in sectors.items():
    fig.add_trace(go.Scatter(x=rs.index, y=rs[ticker], mode="lines", name=f"{name} ({ticker})"))

fig.add_hline(y=100, line_dash="dash", line_color="gray")
fig.update_layout(
    title="미국 11개 섹터 S&P 500(SPY) 대비 상대강도 (최근 6개월, 기준=100)",
    template="plotly_dark",
    paper_bgcolor="#191919",
    plot_bgcolor="#191919",
    hovermode="x unified",
    margin=dict(l=35, r=20, t=45, b=35),
    legend=dict(orientation="h", y=-0.18)
)

chart_div = fig.to_html(
    include_plotlyjs="cdn",
    full_html=False,
    default_width="100%",
    default_height="100%",
    config={"responsive": True, "displayModeBar": False}
)

html_template = (
    '<!DOCTYPE html>\n'
    '<html lang="ko">\n'
    '<head>\n'
    '  <meta charset="UTF-8" />\n'
    '  <style>\n'
    '    html, body {\n'
    '      margin: 0;\n'
    '      padding: 0;\n'
    '      width: 100%;\n'
    '      height: 100vh;\n'
    '      background-color: #191919;\n'
    '      overflow: hidden;\n'
    '    }\n'
    '  </style>\n'
    '</head>\n'
    '<body>\n'
    + chart_div +
    '\n</body>\n'
    '</html>\n'
)

with open("docs/sector_rs.html", "w", encoding="utf-8") as f:
    f.write(html_template)
