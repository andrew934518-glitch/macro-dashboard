import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import yfinance as yf

KST = timezone(timedelta(hours=9))


def fetch_series(symbol: str, period: str = "1y"):
    hist = yf.Ticker(symbol).history(period=period, auto_adjust=False)
    if hist.empty or "Close" not in hist.columns:
        return None
    s = hist["Close"].dropna()
    if s.index.tz is not None:
        s.index = s.index.tz_localize(None)
    s.index = s.index.normalize()
    s = s[~s.index.duplicated(keep="last")]
    return s


def load_kr_latest() -> dict:
    html_path = Path("docs/kr_volatility.html")
    if not html_path.exists():
        return {}
    text = html_path.read_text(encoding="utf-8")
    m = re.search(r"const RAW = (\{.*?\});", text, re.S)
    if not m:
        return {}
    raw = json.loads(m.group(1))
    latest = dict(raw.get("latest", {}))
    latest["has_vkospi"] = bool(raw.get("has_vkospi", False))
    return latest


def next_business_day(d: date) -> date:
    cur = d + timedelta(days=1)
    while cur.weekday() >= 5:  # 5=토, 6=일
        cur += timedelta(days=1)
    return cur


def score_us_regime(vix_ratio: float | None, vix: float | None, vrp: float | None, skew: float | None) -> dict:
    score = 50
    reasons = []
    if vix_ratio is not None:
        if vix_ratio < 0.90:
            score += 15
            reasons.append(f"기간구조 콘탱고({vix_ratio:.3f})")
        elif vix_ratio > 1.00:
            score -= 25
            reasons.append(f"백워데이션 경계({vix_ratio:.3f})")
        else:
            reasons.append(f"기간구조 중립({vix_ratio:.3f})")
    if vix is not None:
        if vix >= 25:
            score -= 20
            reasons.append(f"VIX 고변동({vix:.1f})")
        elif vix <= 18:
            score += 10
            reasons.append(f"VIX 안정({vix:.1f})")
    if vrp is not None and vrp < -10:
        score -= 10
        reasons.append(f"VRP 심화 역전({vrp:.1f}pt)")
    if skew is not None and skew >= 150:
        score -= 5
        reasons.append(f"꼬리헤지 수요({skew:.1f})")

    score = max(0, min(100, score))
    if score >= 65:
        label, cls = "Risk-On (우호)", "ok"
    elif score >= 45:
        label, cls = "Neutral (선별)", "warn"
    else:
        label, cls = "Defensive (방어)", "danger"

    return {
        "score": score,
        "label": label,
        "cls": cls,
        "summary": " · ".join(reasons) if reasons else "데이터 대기",
        "base": "콘탱고 유지 시 완만 상승·눌림 매수 우위",
        "trigger": "VIX/VIX3M > 1.00 마감 시 신규 진입 중단 및 헤지 확대",
        "rule": "지정 비중 100% 이내 운용, 갭상승 추격 매수 자제",
    }


def score_kr_regime(kr: dict) -> dict:
    vk = kr.get("vkospi")
    kr_vrp = kr.get("kr_vrp")
    spread = kr.get("spread")
    usdkrw = kr.get("usdkrw")
    fx_rv = kr.get("fx_rv")

    score = 50
    reasons = []
    if vk is not None:
        if vk >= 35:
            score -= 25
            reasons.append(f"VKOSPI 극단({vk:.1f})")
        elif vk >= 25:
            score -= 15
            reasons.append(f"VKOSPI 경계({vk:.1f})")
        elif vk < 18:
            score += 10
            reasons.append(f"VKOSPI 안정({vk:.1f})")
    if kr_vrp is not None and kr_vrp < -5:
        score -= 10
        reasons.append(f"KR VRP 역전({kr_vrp:.1f}pt)")
    if spread is not None and spread > 10:
        score -= 10
        reasons.append(f"KR-US 스프레드 확대(+{spread:.1f}%p)")
    if fx_rv is not None and fx_rv >= 10:
        score -= 5
        reasons.append(f"환율 변동성 경계({fx_rv:.1f}%)")

    score = max(0, min(100, score))
    if score >= 65:
        label, cls = "Risk-On (우호)", "ok"
    elif score >= 45:
        label, cls = "Neutral (선별)", "warn"
    else:
        label, cls = "Stress / Guard (경계)", "danger"

    fx_txt = f"{usdkrw:,.1f}" if isinstance(usdkrw, (int, float)) else "N/A"
    return {
        "score": score,
        "label": label,
        "cls": cls,
        "summary": " · ".join(reasons) if reasons else "데이터 대기",
        "base": f"고변동 잔열 소진 국면(FX {fx_txt}) — 장중 되돌림·변동성 축소 확인",
        "trigger": "VKOSPI 재급등 + 환율 동반 돌파 시 현금 비중 상향",
        "rule": "레버리지 제한, 지수 추격보다 분할·방어 비중 우선",
    }


def main() -> None:
    vix_s = fetch_series("^VIX")
    vix3m_s = fetch_series("^VIX3M")
    skew_s = fetch_series("^SKEW")
    spx_s = fetch_series("^GSPC")

    vix = float(vix_s.iloc[-1]) if vix_s is not None and len(vix_s) else None
    vix3m = float(vix3m_s.iloc[-1]) if vix3m_s is not None and len(vix3m_s) else None
    skew = float(skew_s.iloc[-1]) if skew_s is not None and len(skew_s) else None

    vrp = None
    if vix is not None and spx_s is not None and len(spx_s) >= 22:
        rv20 = float(np.log(spx_s / spx_s.shift(1)).rolling(20).std().iloc[-1] * np.sqrt(252) * 100)
        vrp = vix - rv20

    vix_ratio = (vix / vix3m) if (vix is not None and vix3m and vix3m > 0) else None
    us_date = vix_s.index[-1].strftime("%Y-%m-%d") if vix_s is not None and len(vix_s) else "N/A"

    kr = load_kr_latest()
    kr_date = kr.get("date", "N/A")

    us_base_d = datetime.strptime(us_date, "%Y-%m-%d").date() if us_date != "N/A" else datetime.now(KST).date()
    kr_base_d = datetime.strptime(kr_date, "%Y-%m-%d").date() if kr_date != "N/A" else datetime.now(KST).date()

    us_next_date = next_business_day(us_base_d)
    kr_next_date = next_business_day(kr_base_d)
    us_next_str = f"{us_next_date} (09:30 EST / 익일 23:30 KST)"
    kr_next_str = f"{kr_next_date} (09:00 KST)"

    us = score_us_regime(vix_ratio, vix, vrp, skew)
    kr_b = score_kr_regime(kr)
    now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")

    html = f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>다음 영업일 레짐 및 리스크 브리프</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background: #191919; color: #e6e6e6;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans KR", sans-serif;
    padding: 12px;
  }}
  .card {{
    background: #202020; border: 1px solid #2e2e2e; border-radius: 10px; padding: 14px 16px;
  }}
  .head {{
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;
    margin-bottom: 12px;
  }}
  .head h2 {{ font-size: 14px; font-weight: 700; color: #f3f3f3; }}
  .meta {{ font-size: 11px; color: #8b949e; }}
  .grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }}
  .panel {{
    background: #191919; border: 1px solid #2c2c2c; border-radius: 8px; padding: 12px 14px;
  }}
  .top {{ display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 6px; }}
  .mkt {{ font-size: 13px; font-weight: 700; color: #f3f3f3; }}
  .score {{ font-size: 16px; font-weight: 700; font-family: ui-monospace, Menlo, monospace; }}
  .badge {{ font-size: 11.5px; font-weight: 600; margin-bottom: 8px; }}
  .line {{ font-size: 11.5px; color: #c9d1d9; line-height: 1.5; margin-top: 4px; }}
  .muted {{ color: #8b949e; font-size: 11px; }}
  .ok {{ color: #58a6ff; }}
  .warn {{ color: #e3b341; }}
  .danger {{ color: #ff7b72; }}
  @media (max-width: 720px) {{ .grid {{ grid-template-columns: 1fr; }} }}
</style>
</head>
<body>
  <div class="card">
    <div class="head">
      <h2>다음 영업일 레짐·가드레일 브리프 (룰 기반 · 확률 예측 아님)</h2>
      <div class="meta">다음 영업일 — 미장: {us_next_date} · 국장: {kr_next_date} | 데이터 기준: {us_date} / {kr_date} | Updated: {now_str}</div>
    </div>
    <div class="grid">
      <div class="panel">
        <div class="top"><span class="mkt">미국장 (US Session)</span><span class="score {us['cls']}">{us['score']}/100</span></div>
        <div class="badge {us['cls']}">{us['label']}</div>
        <div class="line"><span class="muted">대상 영업일:</span> {us_next_str}</div>
        <div class="line"><span class="muted">신호:</span> {us['summary']}</div>
        <div class="line"><span class="muted">기본 시나리오:</span> {us['base']}</div>
        <div class="line"><span class="muted">전환 트리거:</span> {us['trigger']}</div>
        <div class="line"><span class="muted">가드레일:</span> {us['rule']}</div>
      </div>
      <div class="panel">
        <div class="top"><span class="mkt">국내장 (KR Session)</span><span class="score {kr_b['cls']}">{kr_b['score']}/100</span></div>
        <div class="badge {kr_b['cls']}">{kr_b['label']}</div>
        <div class="line"><span class="muted">대상 영업일:</span> {kr_next_str}</div>
        <div class="line"><span class="muted">신호:</span> {kr_b['summary']}</div>
        <div class="line"><span class="muted">기본 시나리오:</span> {kr_b['base']}</div>
        <div class="line"><span class="muted">전환 트리거:</span> {kr_b['trigger']}</div>
        <div class="line"><span class="muted">가드레일:</span> {kr_b['rule']}</div>
      </div>
    </div>
  </div>
</body>
</html>
"""
    out = Path("docs/next_session_brief.html")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    print(f"Generated {out} (US={us['score']}, KR={kr_b['score']})")


if __name__ == "__main__":
    main()
