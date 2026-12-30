import calendar
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))

US_HOLIDAYS = {
    date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
    date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
    date(2027, 11, 25), date(2027, 12, 24),
    date(2028, 1, 17), date(2028, 2, 21), date(2028, 4, 14), date(2028, 5, 29),
    date(2028, 6, 19), date(2028, 7, 4), date(2028, 9, 4), date(2028, 11, 23),
    date(2028, 12, 25),
}

KR_HOLIDAYS = {
    date(2026, 12, 25), date(2026, 12, 31),
    date(2027, 1, 1), date(2027, 2, 8), date(2027, 2, 9), date(2027, 3, 1),
    date(2027, 5, 3), date(2027, 5, 5), date(2027, 5, 13), date(2027, 7, 19),
    date(2027, 8, 16), date(2027, 9, 14), date(2027, 9, 15), date(2027, 9, 16),
    date(2027, 10, 4), date(2027, 10, 11), date(2027, 12, 27), date(2027, 12, 31),
}


def adjust_prev_open(d: date, holidays: set[date]) -> date:
    while d.weekday() >= 5 or d in holidays:
        d -= timedelta(days=1)
    return d


def nth_weekday(year: int, month: int, weekday: int, n: int, holidays: set[date] | None = None) -> date:
    first_day = date(year, month, 1)
    offset = (weekday - first_day.weekday()) % 7
    d = first_day + timedelta(days=offset + (n - 1) * 7)
    return adjust_prev_open(d, holidays) if holidays else d


def last_business_day(year: int, month: int, holidays: set[date]) -> date:
    last_day = calendar.monthrange(year, month)[1]
    return adjust_prev_open(date(year, month, last_day), holidays)


def vix_expiration(year: int, month: int) -> date:
    """CBOE 규칙: 익월 셋째 주 금요일(SPX 월간 만기)로부터 30일 전 수요일 (휴장일 시 직전 영업일)"""
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
    next_spx_exp = nth_weekday(next_year, next_month, 4, 3)
    return adjust_prev_open(next_spx_exp - timedelta(days=30), US_HOLIDAYS)


def next_event(today: date, generator_fn, months: tuple[int, ...]) -> date:
    for year in (today.year, today.year + 1, today.year + 2):
        for month in months:
            d = generator_fn(year, month)
            if d >= today:
                return d
    raise RuntimeError("향후 일정 산출 실패")


def build_events(today: date) -> list[dict]:
    specs = [
        (
            "미국 네 마녀의 날 (분기 동시만기)",
            "US 파생",
            lambda y, m: nth_weekday(y, m, 4, 3, US_HOLIDAYS),
            (3, 6, 9, 12),
            "대규모 미결제약정 소멸·익주 Unpinning 경계",
        ),
        (
            "미국 월간 옵션 만기 (Monthly OPEX)",
            "US 파생",
            lambda y, m: nth_weekday(y, m, 4, 3, US_HOLIDAYS),
            tuple(range(1, 13)),
            "행사가 부근 핀 리스크·장중 감마 헤지 점검",
        ),
        (
            "미국 VIX 선물·옵션 만기",
            "US 변동성",
            vix_expiration,
            tuple(range(1, 13)),
            "변동성 헤지 롤오버·VIX 기간구조 왜곡 주의",
        ),
        (
            "한국 선물·옵션 동시만기",
            "KR 파생",
            lambda y, m: nth_weekday(y, m, 3, 2, KR_HOLIDAYS),
            (3, 6, 9, 12),
            "15:20 동시호가 프로그램 차익거래·베이시스 급변 주의",
        ),
        (
            "MSCI 정기 리밸런싱 (종가 기준)",
            "글로벌 수급",
            lambda y, m: last_business_day(y, m, US_HOLIDAYS | KR_HOLIDAYS),
            (2, 5, 8, 11),
            "편입·편출 종목 장 마감 수급 충격 필터링 (정규장 중반 집행 권장)",
        ),
    ]

    rows = []
    for name, category, fn, months, note in specs:
        target = next_event(today, fn, months)
        d_day = (target - today).days
        rows.append({
            "name": name,
            "category": category,
            "date": target.strftime("%Y-%m-%d (%a)"),
            "d_day": d_day,
            "note": note,
        })
    return sorted(rows, key=lambda x: x["d_day"])


def badge_html(d_day: int) -> str:
    if d_day == 0:
        return '<span class="badge danger">D-DAY (당일)</span>'
    if d_day <= 3:
        return f'<span class="badge danger">D-{d_day} 경계</span>'
    if d_day <= 7:
        return f'<span class="badge warn">D-{d_day} 주의</span>'
    return f'<span class="badge normal">D-{d_day}</span>'


def render_html(rows: list[dict], updated_str: str) -> str:
    near = [r for r in rows if r["d_day"] <= 7]
    if near:
        near_txt = " · ".join(f"{r['name']} ({r['date']}, D-{r['d_day']})" for r in near)
        alert_html = f'<div class="alert warn"><b>D-7 이내 수급 이벤트 임박:</b> {near_txt} — 장중·동시호가 노이즈를 펀더멘털 추세 이탈로 오인하지 않도록 주의.</div>'
    else:
        nxt = rows[0]
        alert_html = f'<div class="alert ok"><b>단기 수급 이벤트 공백기:</b> 가장 가까운 일정은 {nxt["name"]} ({nxt["date"]}, D-{nxt["d_day"]})입니다.</div>'

    tr_list = [
        f"""
        <tr>
          <td class="title">{r['name']}</td>
          <td><span class="tag">{r['category']}</span></td>
          <td class="mono">{r['date']}</td>
          <td>{badge_html(r['d_day'])}</td>
          <td class="note">{r['note']}</td>
        </tr>
        """
        for r in rows
    ]

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>한·미 파생 만기·수급 이벤트 트래커</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background: #191919;
    color: #e6e6e6;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans KR", sans-serif;
    padding: 12px;
  }}
  .card {{
    background: #202020;
    border: 1px solid #2e2e2e;
    border-radius: 10px;
    padding: 14px 16px;
  }}
  .header {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    margin-bottom: 10px;
  }}
  .header h2 {{ font-size: 14px; font-weight: 700; color: #f3f3f3; }}
  .updated {{ font-size: 11px; color: #8b949e; }}
  .alert {{
    background: #181818;
    border: 1px solid #2c2c2c;
    border-radius: 6px;
    padding: 7px 10px;
    margin-bottom: 10px;
    font-size: 11.5px;
    color: #d1d5db;
  }}
  .alert.ok {{ border-left: 3px solid #58a6ff; }}
  .alert.warn {{ border-left: 3px solid #e3b341; }}
  .alert b {{ color: #f3f4f6; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
  th {{
    text-align: left; color: #8b949e; font-weight: 600;
    padding: 7px 10px; border-bottom: 1px solid #30363d; font-size: 11px;
  }}
  td {{ padding: 9px 10px; border-bottom: 1px solid #2a2a2a; vertical-align: middle; }}
  tr:last-child td {{ border-bottom: none; }}
  .title {{ font-weight: 600; color: #f0f0f0; }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: #d0d7de; }}
  .note {{ color: #9ea7b3; font-size: 11.5px; }}
  .tag {{ background: #2b3036; color: #c9d1d9; padding: 2px 7px; border-radius: 4px; font-size: 10.5px; }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 10.5px; font-weight: 700; }}
  .danger {{ background: rgba(248, 81, 73, 0.18); color: #ff7b72; border: 1px solid rgba(248, 81, 73, 0.4); }}
  .warn {{ background: rgba(210, 153, 34, 0.18); color: #e3b341; border: 1px solid rgba(210, 153, 34, 0.4); }}
  .normal {{ background: rgba(56, 139, 253, 0.15); color: #79c0ff; border: 1px solid rgba(56, 139, 253, 0.3); }}
  .footnote {{ margin-top: 10px; font-size: 10.5px; color: #7d8590; line-height: 1.45; }}
</style>
</head>
<body>
  <div class="card">
    <div class="header">
      <h2>한·미 파생상품 만기 및 수급 이벤트 트래커</h2>
      <span class="updated">Updated: {updated_str}</span>
    </div>
    {alert_html}
    <table>
      <thead>
        <tr>
          <th>이벤트</th>
          <th>구분</th>
          <th>예정일</th>
          <th>남은 기간</th>
          <th>체크포인트</th>
        </tr>
      </thead>
      <tbody>
        {"".join(tr_list)}
      </tbody>
    </table>
    <div class="footnote">
      ※ 운용 규칙: D-8 이상(무시) · D-5 이내(장중·동시호가 노이즈 필터링) · MSCI/한국 동시만기 당일 월말 리밸런싱 시 15:20 동시호가 회피(10:15–14:30 집행) | 한·미 2026–2028 공식 휴장일 반영
    </div>
  </div>
</body>
</html>
"""


def main() -> None:
    now_kst = datetime.now(KST)
    rows = build_events(now_kst.date())
    html = render_html(rows, now_kst.strftime("%Y-%m-%d %H:%M KST"))

    out_path = Path("docs/derivatives_calendar.html")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    print(f"Generated {out_path}")


if __name__ == "__main__":
    main()
