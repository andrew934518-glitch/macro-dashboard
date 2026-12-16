import time
import pandas as pd
import yfinance as yf
import plotly.graph_objects as go

sectors = {
    "XLK": "정보기술(IT)", "XLF": "금융", "XLY": "임의소비재",
    "XLV": "헬스케어", "XLC": "커뮤니케이션", "XLI": "산업재",
    "XLP": "필수소비재", "XLE": "에너지", "XLU": "유틸리티",
    "XLRE": "부동산", "XLB": "소재"
}
sector_keys = list(sectors.keys())
tickers = sector_keys + ["SPY"]

# 5년 치 수정종가를 한 번에 수집한 뒤 기간별로 슬라이싱
df = yf.download(tickers, period="5y", auto_adjust=True, progress=False, threads=False)["Close"].dropna()
if df.empty:
    time.sleep(5)
    df = yf.download(tickers, period="5y", auto_adjust=True, progress=False, threads=False)["Close"].dropna()

end_date = df.index.max()
periods = [
    ("3M", "최근 3개월", end_date - pd.DateOffset(months=3)),
    ("6M", "최근 6개월", end_date - pd.DateOffset(months=6)),
    ("1Y", "최근 1년", end_date - pd.DateOffset(years=1)),
    ("5Y", "최근 5년", df.index.min())
]

fig = go.Figure()
default_idx = 1  # 초기 화면 기본값: 6M (0=3M, 1=6M, 2=1Y, 3=5Y)

for p_idx, (code, label, start_date) in enumerate(periods):
    sub = df.loc[df.index >= start_date]
    norm = sub.div(sub.iloc[0])
    rs = norm[sector_keys].div(norm["SPY"], axis=0) * 100
    is_visible = (p_idx == default_idx)

    for ticker in sector_keys:
        fig.add_trace(
            go.Scatter(
                x=rs.index,
                y=rs[ticker],
                mode="lines",
                name=f"{sectors[ticker]} ({ticker})",
                visible=is_visible
            )
        )

n_sectors = len(sector_keys)
total_traces = len(periods) * n_sectors
buttons = []

for p_idx, (code, label, _) in enumerate(periods):
    vis = [False] * total_traces
    start_t = p_idx * n_sectors
    vis[start_t : start_t + n_sectors] = [True] * n_sectors
    buttons.append(
        dict(
            label=code,
            method="update",
            args=[
                {"visible": vis},
                {"title": {"text": f"미국 11개 섹터 S&P 500(SPY) 대비 상대강도 ({label}, 기준=100)"}}
            ]
        )
    )

fig.add_hline(y=100, line_dash="dash", line_color="gray")
fig.update_layout(
    title=f"미국 11개 섹터 S&P 500(SPY) 대비 상대강도 ({periods[default_idx][1]}, 기준=100)",
    template="plotly_dark",
    paper_bgcolor="#191919",
    plot_bgcolor="#191919",
    hovermode="x unified",
    margin=dict(l=35, r=20, t=55, b=35),
    legend=dict(orientation="h", y=-0.16),
    updatemenus=[
        dict(
            type="buttons",
            direction="right",
            active=default_idx,
            x=1.0,
            y=1.13,
            xanchor="right",
            yanchor="top",
            buttons=buttons
        )
    ]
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
