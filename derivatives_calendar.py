import calendar
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))


def nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """특정 연·월의 n번째 요일 반환 (월=0 ... 목=3, 금=4)"""
    first_day = date(year, month, 1)
    offset = (weekday - first_day.weekday()) % 7
    return first_day + timedelta(days=offset + (n - 1) * 7)


def last_business_day(year: int, month: int) -> date:
    """특정 연·월의 마지막 평일 반환 (공휴일 미반영 근사)"""
    last_day = calendar.monthrange(year, month)[1]
    d = date(year, month, last_day)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def vix_expiration(year: int, month: int) -> date:
    """CBOE 공식 규칙: 익월 셋째 주 금요일(SPX 월간 만기)로부터 30일 전 수요일"""
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
    next_spx_exp = nth_weekday(next_year, next_month, 4, 3)
    return next_spx_exp - timedelta(days=30)


def next_event(today: date, generator_fn, months: tuple[int, ...]) -> date:
    for year in (today.year, today.year + 1):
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
            lambda y, m: nth_weekday(y, m, 4, 3),
            (3, 6, 9, 12),
            "대규모 미결제약정 소멸·익주 Unpinning 경계",
        ),
        (
            "미국 월간 옵션 만기 (Monthly OPEX)",
            "US 파생",
            lambda y, m: nth_weekday(y, m, 4, 3),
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
            lambda y, m: nth_weekday(y, m, 3, 2),
            (3, 6, 9, 12),
            "동시호가 프로그램 차익거래·베이시스 점검",
        ),
        (
            "MSCI 정기 리밸런싱 (종가 기준)",
            "글로벌 수급",
            last_business_day,
            (2, 5, 8, 11),
            "편입·편출 종목 장 마감 수급 충격 필터링",
        ),
    ]

    rows = []
    for name, category, fn, months, note in specs:
        target = next_event(today, fn, months)
        d_day = (target - today).days
        rows.append(
            {
                "name": name,
                "category": category,
                "date": target.strftime("%Y-%m-%d (%a)"),
                "d_day": d_day,
                "note": note,
            }
        )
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
    tr_list = []
    for r in rows:
        tr_list.append(
            f"""
            <tr>
              <td class="title">{r['name']}</td>
              <td><span class="tag">{r['category']}</span></td>
              <td class="mono">{r['date']}</td>
              <td>{badge_html(r['d_day'])}</td>
              <td class="note">{r['note']}</td>
            </tr>
            """
        )

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>한·미 파생 만기·수급 이벤트 트래커</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background: #191919;
    color: #e6e6e6;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans KR", sans-serif;
    padding: 14px;
  }}
  .card {{
    background: #202020;
    border: 1px solid #2e2e2e;
    border-radius: 10px;
    padding: 16px 18px;
  }}
  .header {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    margin-bottom: 12px;
  }}
  .header h2 {{
    font-size: 14px;
    font-weight: 700;
    color: #f3f3f3;
  }}
  .updated {{
    font-size: 11px;
    color: #8b949e;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 12.5px;
  }}
  th {{
    text-align: left;
    color: #8b949e;
    font-weight: 600;
    padding: 8px 10px;
    border-bottom: 1px solid #30363d;
    font-size: 11.5px;
  }}
  td {{
    padding: 10px;
    border-bottom: 1px solid #2a2a2a;
    vertical-align: middle;
  }}
  tr:last-child td {{ border-bottom: none; }}
  .title {{ font-weight: 600; color: #f0f0f0; }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: #d0d7de; }}
  .note {{ color: #9ea7b3; font-size: 12px; }}
  .tag {{
    background: #2b3036;
    color: #c9d1d9;
    padding: 2px 7px;
    border-radius: 4px;
    font-size: 11px;
  }}
  .badge {{
    display: inline-block;
    padding: 3px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
  }}
  .danger {{ background: rgba(248, 81, 73, 0.18); color: #ff7b72; border: 1px solid rgba(248, 81, 73, 0.4); }}
  .warn {{ background: rgba(210, 153, 34, 0.18); color: #e3b341; border: 1px solid rgba(210, 153, 34, 0.4); }}
  .normal {{ background: rgba(56, 139, 253, 0.15); color: #79c0ff; border: 1px solid rgba(56, 139, 253, 0.3); }}
  .footnote {{
    margin-top: 10px;
    font-size: 11px;
    color: #7d8590;
  }}
</style>
</head>
<body>
  <div class="card">
    <div class="header">
      <h2>한·미 파생상품 만기 및 수급 이벤트 트래커</h2>
      <span class="updated">Updated: {updated_str}</span>
    </div>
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
    <div class="footnote">※ 규칙 기반 산출치이며 미국 성금요일·한국 공휴일과 겹치는 경우 실제 만기일이 직전 영업일로 앞당겨질 수 있음.</div>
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
