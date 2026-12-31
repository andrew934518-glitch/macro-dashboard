#!/usr/bin/env python3
"""
Institutional 5-Period Macro Research Center Engine (v3.1)
- Auto-discovers live Gemini models via /v1beta/models (Gemini 3.8/3.6/4 compatible, no deprecated 2.0/2.5 404s)
- Recursively locates 6+1 modular playbooks (playbooks/, repo root, nested dirs, or playbooks*.zip fallback)
- Dynamic period-based + event-override playbook routing
- Collects live quantitative snapshots from macro-dashboard JSON/HTML artifacts (48KB budget, clean KPI/sector parsing)
- Collects strictly whitelisted Tier-1 official central bank RSS & global/KR financial news
- Generates deep, non-repetitive reports for Daily / Weekly / Monthly / Quarterly / Yearly
- Upserts structured properties & rich blocks into a single Notion Database + local archive JSON
"""

from __future__ import annotations

import calendar
import html as html_lib
import json
import os
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

KST = ZoneInfo("Asia/Seoul")
ROOT = Path(".")
PLAYBOOKS_DIR = ROOT / "playbooks"
ARCHIVE_PATH = ROOT / "docs/data/macro_reports_archive.json"

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"

# Priority fallback order (will be merged with live /v1beta/models discovery)
DEFAULT_GEMINI_CANDIDATES = [
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-4-hydrogen",
    "gemini-3.5-flash",
    "gemini-3.5-pro",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash",
]

ALL_PERIODS = ["Daily", "Weekly", "Monthly", "Quarterly", "Yearly"]

PLAYBOOK_FILES = {
    "00": ("00_desk_protocol_and_fallacies.md", "00 데스크 프로토콜"),
    "01": ("01_macro_indicators_and_surprises.md", "01 지표·서프라이즈"),
    "02": ("02_fed_plumbing_and_monetary.md", "02 연준배관·통화"),
    "03": ("03_risk_premia_and_regimes.md", "03 4사분면·방패"),
    "04": ("04_intermarket_and_sectors.md", "04 인터마켓·섹터"),
    "05": ("05_credit_and_big_debt_cycles.md", "05 신용·부채사이클"),
    "06": ("06_volatility_vrp_and_throttle.md", "06 변동성·스로틀"),
}

PERIOD_BASE_MODULES = {
    "Daily": ["00", "01", "02", "06"],
    "Weekly": ["00", "01", "04", "06"],
    "Monthly": ["00", "03", "04", "05"],
    "Quarterly": ["00", "02", "03", "05"],
    "Yearly": ["00", "03", "05"],
}

TIER1_OFFICIAL_FEEDS = [
    ("Federal Reserve (Press)", "https://www.federalreserve.gov/feeds/press_all.xml", 4),
    ("Federal Reserve (Speeches)", "https://www.federalreserve.gov/feeds/speeches.xml", 3),
    ("NY Fed", "https://www.newyorkfed.org/rss/newsevents.xml", 3),
]

TIER1_GNEWS_QUERIES = [
    (
        "Global Tier-1 (Fed/Rates/Macro)",
        '("Federal Reserve" OR FOMC OR Treasury OR inflation OR payrolls OR CPI OR PCE) '
        '(site:reuters.com OR site:bloomberg.com OR site:wsj.com OR site:ft.com OR site:cnbc.com OR site:economist.com)',
        "en-US",
        "US",
        "US:en",
        8,
    ),
    (
        "Global Tier-1 (Markets/Credit/FX)",
        '("Treasury yields" OR "credit spreads" OR VIX OR dollar OR crude OR copper OR "yield curve") '
        '(site:reuters.com OR site:bloomberg.com OR site:wsj.com OR site:ft.com OR site:cnbc.com)',
        "en-US",
        "US",
        "US:en",
        6,
    ),
    (
        "Official US Treasury / BOK",
        '(site:home.treasury.gov OR site:bok.or.kr) (Treasury OR auction OR 기준금리 OR 금융안정 OR 물가 OR 환율)',
        "ko",
        "KR",
        "KR:ko",
        4,
    ),
    (
        "Korea Tier-1 (Macro/FX/KOSPI)",
        '(연준 OR FOMC OR 미국채 OR 환율 OR 코스피 OR 한국은행 OR 수출 OR 물가) '
        '(site:yna.co.kr OR site:einfomax.co.kr OR site:hankyung.com OR site:mk.co.kr OR site:sedaily.com)',
        "ko",
        "KR",
        "KR:ko",
        8,
    ),
]

ALLOWED_PUBLISHER_KEYWORDS = [
    "federal reserve",
    "ny fed",
    "new york fed",
    "treasury",
    "reuters",
    "bloomberg",
    "wall street journal",
    "wsj",
    "financial times",
    "ft.com",
    "cnbc",
    "economist",
    "연합뉴스",
    "연합인포맥스",
    "한국경제",
    "매일경제",
    "서울경제",
    "한국은행",
    "bok",
]

SESSION = requests.Session()
SESSION.headers.update(
    {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
        )
    }
)


# ---------------------------------------------------------------------------
# 1. Utilities & Sanitizer
# ---------------------------------------------------------------------------
def extract_notion_uuid(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    m = re.search(
        r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
        raw,
    )
    if m:
        return m.group(1).lower()
    path_part = raw.split("?")[0]
    m32 = re.findall(r"([0-9a-fA-F]{32})", path_part)
    if not m32:
        m32 = re.findall(r"([0-9a-fA-F]{32})", raw)
    if m32:
        h = m32[-1].lower()
        return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
    return raw


def compact_json_obj(obj: Any, max_list: int = 10, max_str: int = 450, depth: int = 0) -> Any:
    """Compact large dashboard JSON payloads while preserving recent tail values & multi-horizon anchors."""
    if depth > 6:
        return "..."
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in ("html", "svg", "chart_config"):
                continue
            out[k] = compact_json_obj(v, max_list=max_list, max_str=max_str, depth=depth + 1)
        return out
    if isinstance(obj, list):
        if len(obj) > max_list:
            if len(obj) >= 60 and all(isinstance(x, (int, float, type(None))) for x in obj[-10:]):
                non_null = [x for x in obj if isinstance(x, (int, float))]
                return {
                    "_len": len(obj),
                    "_t60": obj[-60],
                    "_t20": obj[-20],
                    "_t5": obj[-5],
                    "_latest": non_null[-1] if non_null else None,
                    "_tail": obj[-5:],
                }
            if len(obj) >= 20 and all(isinstance(x, str) for x in obj[-5:]):
                return {
                    "_len": len(obj),
                    "_first": obj[0],
                    "_t20": obj[-20],
                    "_tail": obj[-5:],
                }
            return [compact_json_obj(x, max_list=max_list, max_str=max_str, depth=depth + 1) for x in obj[-max_list:]]
        return [compact_json_obj(x, max_list=max_list, max_str=max_str, depth=depth + 1) for x in obj]
    if isinstance(obj, str):
        return obj[:max_str] + ("..." if len(obj) > max_str else "")
    return obj


def sanitize_text(text: str) -> str:
    """Remove prompt artifacts, raw snake_case variable tags, and awkward Korean phrasing."""
    if not text:
        return ""
    s = str(text)
    s = re.sub(r"\(\s*\d+\s*(?:[~–-]\s*\d+)?\s*(?:문장|줄|단어|자)\s*\)", "", s)
    s = re.sub(r"\s*\[cite:[^\]]+\]", "", s)
    s = re.sub(r"\s*\([a-z]+_[a-z0-9_]+\)", "", s)
    replacements = {
        "국산 변동성": "국내 변동성",
        "실효 변동성": "실현 변동성",
        "실효변동성": "실현변동성",
        "전통적(traditional)": "전통적",
        "방어적(defensive)": "방어적",
    }
    for old, new in replacements.items():
        s = s.replace(old, new)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


# ---------------------------------------------------------------------------
# 2. Dashboard Snapshot Collector & Accurate Stress Signal Extractor
# ---------------------------------------------------------------------------
def extract_html_summary(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8", errors="ignore")
    result: dict[str, Any] = {}

    for var_name in ("DATA", "RAW", "PAYLOAD", "BRIEF_DATA", "SECTOR_DATA", "CALENDAR_DATA"):
        m = re.search(rf"const\s+{var_name}\s*=\s*(\{{.*?\}}|\[.*?\]);", raw, flags=re.S)
        if m:
            try:
                parsed = json.loads(m.group(1))
                result[f"js_{var_name.lower()}"] = compact_json_obj(parsed, max_list=14)
                break
            except Exception:
                pass

    cleaned = re.sub(r"<script\b[^>]*>.*?</script>", " ", raw, flags=re.S | re.I)
    cleaned = re.sub(r"<style\b[^>]*>.*?</style>", " ", cleaned, flags=re.S | re.I)
    cleaned = re.sub(r"<[^>]+>", "\n", cleaned)
    cleaned = html_lib.unescape(cleaned)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in cleaned.splitlines()]
    lines = [ln for ln in lines if ln and len(ln) > 1]
    result["visible_text"] = "\n".join(lines[:100])[:3200]
    return result


def collect_dashboard_snapshot() -> tuple[dict[str, Any], dict[str, Any]]:
    json_sources = {
        "macro_data": ROOT / "macro_data.json",
        "institutional_macro": ROOT / "docs/data/institutional_macro.json",
        "fedwatch": ROOT / "fedwatch_latest.json",
        "macro_tracker": ROOT / "macro_tracker_latest.json",
        "fx_commodities": ROOT / "docs/data/fx_commodities.json",
        "cot_positioning": ROOT / "docs/data/cot_positioning.json",
    }
    html_sources = {
        "next_session_brief": ROOT / "docs/next_session_brief.html",
        "volatility_regime": ROOT / "docs/volatility_regime.html",
        "kr_volatility": ROOT / "docs/kr_volatility.html",
        "sector_rs": ROOT / "docs/sector_rs.html",
        "derivatives_calendar": ROOT / "docs/derivatives_calendar.html",
    }

    snapshot: dict[str, Any] = {"json": {}, "html": {}}
    loaded_json = 0
    loaded_html = 0

    for key, path in json_sources.items():
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                snapshot["json"][key] = compact_json_obj(data, max_list=12)
                loaded_json += 1
            except Exception as exc:
                snapshot["json"][key] = {"_error": str(exc)[:120]}

    for key, path in html_sources.items():
        if path.exists():
            try:
                snapshot["html"][key] = extract_html_summary(path)
                loaded_html += 1
            except Exception as exc:
                snapshot["html"][key] = {"_error": str(exc)[:120]}

    signals = extract_stress_signals(snapshot)
    print(f"[COLLECT] JSON {loaded_json}종 | HTML 위젯 {loaded_html}종 로드 완료 | signals={signals}")
    return snapshot, signals


def deep_find_metric(
    obj: Any,
    key_patterns: list[str],
    min_val: float | None = None,
    max_val: float | None = None,
) -> float | None:
    """Find latest numeric KPI/tail value for matching keys while ignoring thresholds/configs."""
    skip_keys = {"threshold", "thresholds", "limits", "levels", "ticks", "min", "max", "version", "days"}

    def _valid(x: Any) -> float | None:
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            return None
        v = float(x)
        if min_val is not None and v < min_val:
            return None
        if max_val is not None and v > max_val:
            return None
        return round(v, 3)

    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = k.lower()
            if kl in skip_keys or kl.startswith("_"):
                continue
            if any(p in kl for p in key_patterns):
                direct = _valid(v)
                if direct is not None:
                    return direct
                if isinstance(v, dict):
                    for subk in ("_latest", "latest", "current", "val", "value"):
                        if subk in v:
                            cand = _valid(v[subk])
                            if cand is not None:
                                return cand
                    if "_tail" in v and isinstance(v["_tail"], list):
                        for item in reversed(v["_tail"]):
                            cand = _valid(item)
                            if cand is not None:
                                return cand
                elif isinstance(v, list):
                    for item in reversed(v):
                        cand = _valid(item)
                        if cand is not None:
                            return cand
            res = deep_find_metric(v, key_patterns, min_val=min_val, max_val=max_val)
            if res is not None:
                return res
    elif isinstance(obj, list):
        for item in reversed(obj[-5:]):
            res = deep_find_metric(item, key_patterns, min_val=min_val, max_val=max_val)
            if res is not None:
                return res
    return None


def extract_stress_signals(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Extract quantitative triggers for Event-Override Playbook Routing."""
    signals: dict[str, Any] = {
        "hy_oas": None,
        "sofr_iorb_bp": None,
        "ivts": None,
        "vix": None,
        "vkospi": None,
        "kr_vrp": None,
        "spy_tlt_corr": None,
        "murphy_top_alarm": False,
    }

    md = snapshot["json"].get("macro_data", {})
    im = snapshot["json"].get("institutional_macro", {})
    vol_html = snapshot["html"].get("volatility_regime", {})
    kr_html = snapshot["html"].get("kr_volatility", {})
    sec_html = snapshot["html"].get("sector_rs", {})

    # Exclude visible_text from deep_find_metric so footnotes/legends never pollute numbers
    vol_js = {k: v for k, v in vol_html.items() if k.startswith("js_")}
    kr_js = {k: v for k, v in kr_html.items() if k.startswith("js_")}

    signals["hy_oas"] = deep_find_metric(md, ["hy_oas", "bamlh0a0hym2", "high_yield", "hy_spread"], 0.5, 25.0)
    signals["sofr_iorb_bp"] = deep_find_metric(im, ["sofr_iorb", "sofr_minus_iorb"], -50.0, 200.0)
    signals["spy_tlt_corr"] = deep_find_metric(im, ["spy_tlt", "stock_bond_corr"], -1.0, 1.0)
    signals["ivts"] = deep_find_metric(vol_js, ["ivts", "vix_ratio", "vix_vix3m", "term_ratio"], 0.4, 2.0)
    signals["vix"] = deep_find_metric(vol_js, ["vix_latest", "vix"], 5.0, 120.0)
    signals["vkospi"] = deep_find_metric(kr_js, ["vkospi"], 5.0, 120.0)
    signals["kr_vrp"] = deep_find_metric(kr_js, ["kr_vrp", "vrp"], -60.0, 60.0)

    # Check next_session_brief visible text for verified summary values if js extraction missed them
    brief_txt = snapshot["html"].get("next_session_brief", {}).get("visible_text", "")
    if signals["vkospi"] is None:
        m = re.search(r"VKOSPI[^0-9]{0,20}(\d{2}(?:\.\d+)?)", brief_txt, re.I)
        if m:
            signals["vkospi"] = float(m.group(1))
    if signals["ivts"] is None:
        m = re.search(r"(?:VIX/VIX3M|IVTS)\s*[:=]?\s*([01]\.\d{2,3})", brief_txt, re.I)
        if m:
            signals["ivts"] = float(m.group(1))

    # Murphy Top Alarm: XLE (Energy) & XLP (Consumer Staples) both in 3M/6M TOP 3
    sec_txt = json.dumps(sec_html, ensure_ascii=False)
    m_top = re.search(r"(?:강세\s*TOP\s*3|top3|top_3)(.{0,260})", sec_txt, re.I | re.S)
    if m_top:
        top_chunk = m_top.group(1).upper()
        has_energy = ("XLE" in top_chunk) or ("에너지" in top_chunk)
        has_staples = ("XLP" in top_chunk) or ("필수소비재" in top_chunk)
        signals["murphy_top_alarm"] = bool(has_energy and has_staples)

    return signals


# ---------------------------------------------------------------------------
# 3. 6+1 Modular Playbook Dynamic Router (Recursive + ZIP Auto-Discovery)
# ---------------------------------------------------------------------------
def build_playbook_file_index() -> dict[str, tuple[str, str]]:
    """
    Locate playbook markdown files regardless of where they were uploaded:
    - playbooks/<fname>
    - repo root/<fname>
    - nested folder e.g. playbooks_v2/playbooks/<fname>
    - or directly inside an unextracted playbooks*.zip file!
    Returns dict[fname -> (source_desc, text_content)]
    """
    index: dict[str, tuple[str, str]] = {}
    wanted = {fname for fname, _ in PLAYBOOK_FILES.values()}

    # 1) Direct expected path & repo root
    for fname in wanted:
        for cand in (PLAYBOOKS_DIR / fname, ROOT / fname):
            if cand.exists() and cand.is_file():
                index[fname] = (str(cand), cand.read_text(encoding="utf-8", errors="ignore").strip())
                break

    # 2) Recursive search anywhere in repo for any still-missing files
    missing = wanted - set(index.keys())
    if missing:
        for p in ROOT.rglob("*.md"):
            if ".git" in p.parts:
                continue
            if p.name in missing and p.is_file():
                index[p.name] = (str(p), p.read_text(encoding="utf-8", errors="ignore").strip())
        missing = wanted - set(index.keys())

    # 3) Fallback: read straight from playbooks*.zip if uploaded without unzipping
    if missing:
        for zpath in sorted(ROOT.rglob("playbooks*.zip")):
            try:
                with zipfile.ZipFile(zpath, "r") as zf:
                    for member in zf.namelist():
                        base = Path(member).name
                        if base in missing:
                            content = zf.read(member).decode("utf-8", errors="ignore").strip()
                            if content:
                                index[base] = (f"{zpath}!/{member}", content)
            except Exception as exc:
                print(f"[WARN] ZIP 플레이북 읽기 실패 ({zpath}): {exc}")

    if index:
        sample_src = next(iter(index.values()))[0]
        print(f"[PLAYBOOK-INDEX] {len(index)}/{len(wanted)}개 모듈 발견 (예: {sample_src})")
    else:
        top_entries = sorted(p.name for p in ROOT.iterdir() if not p.name.startswith("."))[:30]
        print(f"[WARN] 플레이북 .md 파일을 찾지 못함! 루트 목록={top_entries}")
    return index


def load_routed_playbooks(
    period: str,
    signals: dict[str, Any],
    playbook_index: dict[str, tuple[str, str]],
) -> tuple[str, list[str], list[str]]:
    selected = list(PERIOD_BASE_MODULES.get(period, ["00", "01", "02", "06"]))
    overrides: list[str] = []

    hy = signals.get("hy_oas")
    sofr_bp = signals.get("sofr_iorb_bp")
    ivts = signals.get("ivts")
    vix = signals.get("vix")
    vkospi = signals.get("vkospi")
    kr_vrp = signals.get("kr_vrp")

    if (hy is not None and hy >= 4.0) or (sofr_bp is not None and sofr_bp >= 10.0):
        for mod in ("03", "05"):
            if mod not in selected:
                selected.append(mod)
        overrides.append(f"CREDIT/PLUMBING_STRESS(HY={hy}, SOFR-IORB={sofr_bp}bp)")

    if signals.get("murphy_top_alarm"):
        if "04" not in selected:
            selected.append("04")
        overrides.append("MURPHY_TOP_ALARM(XLE+XLP)")

    if (
        (ivts is not None and ivts >= 0.95)
        or (vix is not None and vix >= 25.0)
        or (vkospi is not None and vkospi >= 30.0)
        or (kr_vrp is not None and kr_vrp < 0)
    ):
        if "06" not in selected:
            selected.append("06")
        overrides.append(f"VOL_STRESS(IVTS={ivts}, VIX={vix}, VKOSPI={vkospi}, KR_VRP={kr_vrp})")

    selected = sorted(set(selected))
    chunks = []
    module_labels = []

    for key in selected:
        fname, label = PLAYBOOK_FILES[key]
        if fname in playbook_index:
            _, txt = playbook_index[fname]
            chunks.append(f"=== PLAYBOOK MODULE [{label}] ({fname}) ===\n{txt}")
            if key != "00":
                module_labels.append(label)
        else:
            print(f"[WARN] Playbook module missing: {fname}")

    if not chunks and (ROOT / "macro_theory_playbook.md").exists():
        chunks.append((ROOT / "macro_theory_playbook.md").read_text(encoding="utf-8").strip())
        module_labels.append("01 지표·서프라이즈")

    combined = "\n\n".join(chunks)
    print(f"[PLAYBOOK] period={period} | modules={selected} | overrides={overrides or 'none'} | chars={len(combined)}")
    return combined, module_labels, overrides


# ---------------------------------------------------------------------------
# 4. Tier-1 Authoritative News Collector (Official RSS + Whitelist Filter)
# ---------------------------------------------------------------------------
def parse_rss_date(raw_date: str) -> str:
    if not raw_date:
        return ""
    try:
        dt = parsedate_to_datetime(raw_date)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)
        return dt.astimezone(KST).strftime("%Y-%m-%d")
    except Exception:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", raw_date)
        return m.group(1) if m else raw_date[:16]


def fetch_rss_xml(url: str, timeout: int = 12) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    try:
        resp = SESSION.get(url, timeout=timeout)
        if resp.status_code != 200:
            return items
        root = ET.fromstring(resp.content)
        entries = root.findall(".//item")
        if not entries:
            entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")
        for el in entries:
            title = (
                el.findtext("title")
                or el.findtext("{http://www.w3.org/2005/Atom}title")
                or ""
            ).strip()
            link = (
                el.findtext("link")
                or el.findtext("{http://www.w3.org/2005/Atom}id")
                or ""
            ).strip()
            pub = (
                el.findtext("pubDate")
                or el.findtext("{http://www.w3.org/2005/Atom}updated")
                or el.findtext("dc:date")
                or ""
            ).strip()
            source_el = el.find("source")
            source_name = source_el.text.strip() if (source_el is not None and source_el.text) else ""
            if title:
                items.append(
                    {
                        "title": html_lib.unescape(re.sub(r"\s+", " ", title)),
                        "source": source_name,
                        "date": parse_rss_date(pub),
                        "link": link,
                    }
                )
    except Exception:
        pass
    return items


def fetch_tier1_news(lookback_days: int = 7) -> list[dict[str, str]]:
    now_kst = datetime.now(KST)
    cutoff_str = (now_kst - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    collected: list[dict[str, str]] = []
    seen_titles: set[str] = set()

    def add_item(item: dict[str, str], default_source: str, tier: str, enforce_whitelist: bool = False) -> None:
        title = item["title"]
        src = item.get("source") or default_source
        if " - " in title and not item.get("source"):
            parts = title.rsplit(" - ", 1)
            if len(parts[1]) <= 40:
                title, src = parts[0].strip(), parts[1].strip()
        elif " - " in title and src and title.endswith(f" - {src}"):
            title = title[: -(len(src) + 3)].strip()

        if enforce_whitelist:
            check_str = f"{src} {item.get('link', '')}".lower()
            if not any(kw in check_str for kw in ALLOWED_PUBLISHER_KEYWORDS):
                return

        dt = item.get("date", "")
        if dt and re.match(r"^\d{4}-\d{2}-\d{2}$", dt) and dt < cutoff_str:
            return

        norm_key = re.sub(r"[^a-z0-9가-힣]", "", title.lower())[:50]
        if not norm_key or norm_key in seen_titles:
            return
        seen_titles.add(norm_key)
        collected.append(
            {
                "tier": tier,
                "source": src,
                "date": dt or now_kst.strftime("%Y-%m-%d"),
                "title": title,
                "link": item.get("link", ""),
            }
        )

    for label, url, limit in TIER1_OFFICIAL_FEEDS:
        rows = fetch_rss_xml(url)
        for row in rows[:limit]:
            add_item(row, label, "Official", enforce_whitelist=False)

    when_tag = f"when:{min(lookback_days, 30)}d"
    for label, query, hl, gl, ceid, limit in TIER1_GNEWS_QUERIES:
        q_encoded = urllib.parse.quote(f"{query} {when_tag}")
        url = f"https://news.google.com/rss/search?q={q_encoded}&hl={hl}&gl={gl}&ceid={ceid}"
        rows = fetch_rss_xml(url)
        added = 0
        for row in rows:
            before = len(collected)
            add_item(row, label, "Tier-1", enforce_whitelist=True)
            if len(collected) > before:
                added += 1
            if added >= limit:
                break

    collected.sort(key=lambda x: (x["date"], 1 if x["tier"] == "Official" else 0), reverse=True)
    result = collected[:22]
    print(f"[NEWS] Tier-1 공신력 뉴스 {len(result)}건 수집 완료 (lookback={lookback_days}d)")
    return result


# ---------------------------------------------------------------------------
# 5. Archive & 5-Period Scheduling Logic
# ---------------------------------------------------------------------------
def load_archive() -> dict[str, Any]:
    if ARCHIVE_PATH.exists():
        try:
            data = json.loads(ARCHIVE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"updated_kst": "", "reports": []}


def save_archive(archive: dict[str, Any]) -> None:
    ARCHIVE_PATH.parent.mkdir(parents=True, exist_ok=True)
    archive["updated_kst"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    archive["reports"] = archive.get("reports", [])[:180]
    ARCHIVE_PATH.write_text(json.dumps(archive, ensure_ascii=False, indent=2), encoding="utf-8")


def get_period_key(period: str, now_kst: datetime) -> str:
    if period == "Daily":
        return now_kst.strftime("%Y-%m-%d")
    if period == "Weekly":
        iso_year, iso_week, _ = now_kst.isocalendar()
        return f"{iso_year}-W{iso_week:02d}"
    if period == "Monthly":
        if now_kst.day <= 3:
            prev = now_kst.replace(day=1) - timedelta(days=1)
            return prev.strftime("%Y-%m")
        return now_kst.strftime("%Y-%m")
    if period == "Quarterly":
        ref = now_kst
        if now_kst.month in (1, 4, 7, 10) and now_kst.day <= 5:
            ref = now_kst.replace(day=1) - timedelta(days=1)
        q = (ref.month - 1) // 3 + 1
        return f"{ref.year}-Q{q}"
    if period == "Yearly":
        if now_kst.month == 1 and now_kst.day <= 7:
            return str(now_kst.year - 1)
        return str(now_kst.year)
    return now_kst.strftime("%Y-%m-%d")


def archive_has_key(archive: dict[str, Any], period: str, period_key: str) -> bool:
    for r in archive.get("reports", []):
        if r.get("period") == period and r.get("period_key") == period_key:
            return True
    return False


def get_previous_report_memory(archive: dict[str, Any], period: str, current_key: str) -> str:
    for r in archive.get("reports", []):
        if r.get("period") == period and r.get("period_key") != current_key:
            return (
                f"[직전 {period} 리포트 ({r.get('period_key', '')})]\n"
                f"- 제목: {r.get('title', '')}\n"
                f"- 판정: 4사분면={r.get('quadrant', '')} | 위성 스로틀={r.get('throttle', '')}\n"
                f"- 핵심 요약: {r.get('summary', '')}\n"
                "※ 위 직전 리포트에서 이미 설명한 배경·기조는 1줄('기존 기조 유지')로 압축하고, "
                "직전 발행 이후 새로 변한 수치(Δ)와 신규 촉매만 집중 분석하라."
            )
    return "직전 동일 주기 리포트 없음(최초 발행)."


def determine_target_periods(now_kst: datetime, archive: dict[str, Any]) -> list[str]:
    force_all = os.getenv("FORCE_ALL_PERIODS", "").strip().lower() in ("1", "true", "yes", "all")
    explicit = os.getenv("REPORT_PERIODS", "").strip()

    if force_all or explicit.lower() == "all":
        return list(ALL_PERIODS)

    if explicit and explicit.lower() != "auto":
        chosen = [p.strip() for p in explicit.split(",") if p.strip() in ALL_PERIODS]
        if chosen:
            return chosen

    targets: list[str] = []
    wd = now_kst.weekday()

    if wd == 0:
        targets.append("Weekly")
    else:
        targets.append("Daily")

    last_day = calendar.monthrange(now_kst.year, now_kst.month)[1]
    m_key = get_period_key("Monthly", now_kst)
    if now_kst.day >= last_day - 1 or (now_kst.day <= 3 and not archive_has_key(archive, "Monthly", m_key)):
        targets.append("Monthly")

    q_key = get_period_key("Quarterly", now_kst)
    if (now_kst.month in (3, 6, 9, 12) and now_kst.day >= last_day - 1) or (
        now_kst.month in (1, 4, 7, 10) and now_kst.day <= 5 and not archive_has_key(archive, "Quarterly", q_key)
    ):
        targets.append("Quarterly")

    y_key = get_period_key("Yearly", now_kst)
    if (now_kst.month == 12 and now_kst.day >= 30) or (
        now_kst.month == 1 and now_kst.day <= 7 and not archive_has_key(archive, "Yearly", y_key)
    ):
        targets.append("Yearly")

    return targets


# ---------------------------------------------------------------------------
# 6. Dynamic Gemini Model Discovery & Resilient Caller (No Deprecated 404s)
# ---------------------------------------------------------------------------
def rank_gemini_model_name(name: str) -> tuple[int, float, int, str]:
    """
    Higher tuple = higher priority.
    Prefers standard Flash (fast, strong, generous free quota) -> Pro -> Flash-Lite,
    ordered by highest version number first, excluding image/audio/tts/embedding/vision/live models.
    """
    nl = name.lower()
    excluded = (
        "embedding",
        "aqa",
        "imagen",
        "veo",
        "tts",
        "audio",
        "image",
        "robotics",
        "computer-use",
        "deep-research",
        "live",
        "learnlm",
        "gemma",
        "bison",
        "1.0",
        "1.5",
        "2.0",
    )
    if not nl.startswith("gemini-") or any(ex in nl for ex in excluded):
        return (-1, -1.0, -1, name)

    # Extract version number e.g. gemini-3.8-flash -> 3.8, gemini-4-hydrogen -> 4.0
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", nl)
    ver = float(m.group(1)) if m else 0.0

    # Tier preference: standard flash (3) > pro/hydrogen (2) > flash-lite (1)
    if "flash-lite" in nl or "lite" in nl:
        tier = 1
    elif "flash" in nl:
        tier = 3
    else:
        tier = 2

    # Prefer GA/stable over exp/preview slightly within same version
    stability = 0 if ("exp" in nl or "preview" in nl or "thinking" in nl) else 1
    return (tier, ver, stability, name)


def discover_gemini_models(api_key: str) -> list[str]:
    """Query /v1beta/models once to build an always-up-to-date priority list of live models."""
    candidates: list[str] = []
    env_model = os.getenv("GEMINI_MODEL", "").strip()
    if env_model:
        candidates.append(env_model)

    live_models: list[str] = []
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}&pageSize=100"
        resp = SESSION.get(url, timeout=20)
        if resp.status_code == 200:
            for m in resp.json().get("models", []):
                methods = m.get("supportedGenerationMethods", [])
                if "generateContent" not in methods:
                    continue
                short = m.get("name", "").replace("models/", "").strip()
                score = rank_gemini_model_name(short)
                if score[0] >= 0:
                    live_models.append(short)
            live_models.sort(key=rank_gemini_model_name, reverse=True)
            print(f"[GEMINI] 사용 가능 모델 탐색 완료 (상위 8개): {live_models[:8]}")
        else:
            print(f"[WARN] Gemini 모델 목록 조회 실패 HTTP {resp.status_code}: {resp.text[:160]}")
    except Exception as exc:
        print(f"[WARN] Gemini 모델 목록 조회 예외: {exc}")

    # Combine: env_model -> live discovered (ensure standard flash + pro + lite coverage) -> static defaults
    ordered: list[str] = []
    for m in candidates:
        if m and m not in ordered:
            ordered.append(m)

    # Pick top 4 flash, top 2 pro, top 2 lite from live discovery so flash-lite fallback is never truncated
    flashes = [m for m in live_models if rank_gemini_model_name(m)[0] == 3][:4]
    pros = [m for m in live_models if rank_gemini_model_name(m)[0] == 2][:2]
    lites = [m for m in live_models if rank_gemini_model_name(m)[0] == 1][:2]
    for m in flashes + pros + lites + DEFAULT_GEMINI_CANDIDATES:
        if m and m not in ordered:
            ordered.append(m)

    return ordered[:10]


def parse_json_response(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, flags=re.S)
        if m:
            return json.loads(m.group(0))
        raise


def call_gemini(prompt: str, api_key: str, model_candidates: list[str]) -> tuple[dict[str, Any], str]:
    errors: list[str] = []
    for model in model_candidates:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "maxOutputTokens": 8192,
                "responseMimeType": "application/json",
            },
        }
        for attempt in range(2):
            try:
                resp = SESSION.post(url, json=payload, timeout=55)
                if resp.status_code == 200:
                    data = resp.json()
                    cands = data.get("candidates") or []
                    if not cands:
                        raise RuntimeError(f"Empty candidates: {str(data)[:160]}")
                    parts = cands[0].get("content", {}).get("parts", [])
                    raw_text = "".join(p.get("text", "") for p in parts)
                    parsed = parse_json_response(raw_text)
                    return parsed, model
                if resp.status_code == 429:
                    wait_sec = 3 * (attempt + 1)
                    print(f"[GEMINI] {model} HTTP 429 (quota/rate), retry in {wait_sec}s...")
                    time.sleep(wait_sec)
                    if attempt == 1:
                        errors.append(f"{model}:429")
                    continue
                if resp.status_code in (500, 502, 503, 504):
                    time.sleep(3)
                    if attempt == 1:
                        errors.append(f"{model}:{resp.status_code}")
                    continue
                # 400/404 -> log & move to next model immediately
                short_msg = re.sub(r"\s+", " ", resp.text)[:140]
                print(f"[GEMINI] {model} skip HTTP {resp.status_code}: {short_msg}")
                errors.append(f"{model}:{resp.status_code}")
                break
            except Exception as exc:
                print(f"[GEMINI] {model} attempt {attempt+1} error: {str(exc)[:140]}")
                if attempt == 1:
                    errors.append(f"{model}:{type(exc).__name__}")
                time.sleep(2)
    raise RuntimeError(f"All Gemini models failed ({', '.join(errors)})")


# ---------------------------------------------------------------------------
# 7. Period-Specific Institutional Prompts
# ---------------------------------------------------------------------------
PERIOD_SECTION_BLUEPRINTS = {
    "Daily": {
        "lookback_days": 4,
        "role": "기관 매크로 데스크 데일리 브리프 (지난 24시간 1D 변화 Δ · 신규 촉매 · 자금배관 · 위성 스로틀)",
        "sections": [
            "1. 어제 대비 달라진 점 (1D Δ 핵심 3대 변화 & 당일 Tier-1 촉매)",
            "2. 거시·연준 배관·금리 (11대 지표 서프라이즈 · TIPS+BEI 분해 · SOFR−IORB/순유동성 · 커브 20D 추세 vs 1D 변동)",
            "3. 환율·원자재·섹터 전이 (DXY·USD/KRW 환노출 영향 · 구리/금·WTI 노이즈 필터 · 3M/6M 섹터 TOP3/BOTTOM3)",
            "4. 변동성·파생 수급 & 위성 리스크 스로틀 (VIX/IVTS/VRP · VKOSPI 한국 고유 스트레스 · 코어 격리 vs 위성 100/50/0%)",
            "5. 다음 거래일 체크포인트 · 양방향 시나리오 & 반증 조건",
        ],
    },
    "Weekly": {
        "lookback_days": 9,
        "role": "기관 매크로 데스크 위클리 리뷰 & 차주 프리뷰 (5거래일 결산 · 교차자산/섹터 승패 · 차주 핵심 일정 양방향 시나리오)",
        "sections": [
            "1. 주간 핵심 스토리 & 5거래일 자산군 성적표 (채권·주식·달러·원자재·한국장)",
            "2. 인터마켓 & 11개 섹터 로테이션 판독 (Murphy 5단계 · XLY/XLP · RSP/SPY 시장 폭 · 천장 경보 점검)",
            "3. 주간 거시 서프라이즈 · 연준 금리 경로(FedWatch) & 변동성/파생(COT·IVTS·VRP)",
            "4. 차주 핵심 거시·파생 일정 및 양방향 시나리오 (상회 Hot vs 하회 Cold 시 금리·주식·달러 반응)",
            "5. 주간 포트폴리오 거버넌스 (코어 격리 유지 · 위성 스로틀 및 반증 조건)",
        ],
    },
    "Monthly": {
        "lookback_days": 30,
        "role": "기관 매크로 데스크 먼슬리 전략 리포트 (20D 4사분면 궤적 · SPY-TLT 채권방패 · 신용 캘리브레이션 · 코어 월말 리밸런싱 해설)",
        "sections": [
            "1. 월간 거시 4사분면 궤적 & 레짐 판정 (Growth × Inflation 20D 이동 경로 · Ilmanen 프레임)",
            "2. 채권 방패(SPY–TLT 60D 상관) · 수익률 곡선(ACM 텀 프리미엄) · 연준 배관 종합",
            "3. 신용 사이클 & 시장 온도계 (Howard Marks 체크리스트 · HY OAS 분해 · NFCI · 공격성 vs 방어성 캘리브레이션)",
            "4. 인터마켓 · 글로벌/한국 전이 & 3개월 섹터 리더십 전환 여부",
            "5. 월말 코어 리밸런싱(TAA/Macro/CTA) 정합성 해설 · 위성 스로틀 & 월간 반증 조건",
        ],
    },
    "Quarterly": {
        "lookback_days": 30,
        "role": "기관 매크로 데스크 분기 전략 리포트 (60D 레짐 전환 평가 · 기대수익률 빌딩블록 · 통화정책/R* · 차분기 Top 3 리스크)",
        "sections": [
            "1. 분기 거시 레짐 결산 & 구조적 상관관계 변화 (Old Normal vs New Normal · 60D 궤적)",
            "2. 통화정책 시퀀싱 · 중립금리(R*) · 연준 대차대조표(QE/QT Stock View) 심층 평가",
            "3. 자산군 기대수익률 3대 빌딩블록 (Carry + 현금흐름 성장 + 밸류에이션) & 신용 OAS 누수 점검",
            "4. 장기 부채 사이클(Dalio) & 신용 창구(Marks) 분기 좌표 점검",
            "5. 차분기 핵심 꼬리 위험(Tail Risks) Top 3 · 포트폴리오 방어력 점검 & 분기 반증 조건",
        ],
    },
    "Yearly": {
        "lookback_days": 30,
        "role": "기관 매크로 데스크 연간 총결산 & 내년 전망 (장기 부채 대사이클 좌표 · 저기대수익률 환경 대응 · 내년 3대 시나리오)",
        "sections": [
            "1. 연간 거시 결산: 성장·물가·통화·자산군 대차대조표",
            "2. 레이 달리오 장기 부채 대사이클 7단계 좌표 & MP1/MP2/MP3 정책 조합 평가 (명목성장 vs 명목금리)",
            "3. 안티 일마넨 장기 기대수익률(3D 큐브) 및 60/40 vs 리스크패리티/CTA 구조적 우위 점검",
            "4. 하워드 막스 마켓 사이클 대좌표 & 내년 3대 시나리오(Base / Bull / Bear 확률 및 자산 반응)",
            "5. 내년 코어·위성 포트폴리오 구조 원칙 & 연간 핵심 반증 조건",
        ],
    },
}


def build_prompt(
    period: str,
    period_key: str,
    now_kst: datetime,
    playbook_text: str,
    overrides: list[str],
    snapshot: dict[str, Any],
    news_items: list[dict[str, str]],
    prev_memory: str,
) -> str:
    bp = PERIOD_SECTION_BLUEPRINTS[period]
    news_lines = "\n".join(
        f"- [{n['tier']} | {n['source']} | {n['date']}] {n['title']}" for n in news_items
    ) or "- 수집된 신규 Tier-1 뉴스 없음 (대시보드 정량 수치 중심으로 분석)"

    snapshot_str = json.dumps(snapshot, ensure_ascii=False)
    if len(snapshot_str) > 46000:
        snapshot_str = snapshot_str[:46000] + "\n... [truncated]"

    sections_spec = "\n".join(f"  - {s}" for s in bp["sections"])

    return f"""당신은 월가 탑티어 글로벌 매크로 헤지펀드의 시니어 전략가이자, 투자자의 개인 퀀트 포트폴리오(코어: TAA v2.2 + Macro v1.1 + DBMF/CTA / 위성: SEC Innovation · Bottleneck · KR SmallMid VQI)를 총괄하는 리서치 헤드다.

[발행 정보]
- 리포트 주기: {period}
- 기간키: {period_key}
- 생성 시각: {now_kst.strftime("%Y-%m-%d %H:%M KST")}
- 역할 정의: {bp["role"]}
- 자동 감지 이상신호 오버라이드: {", ".join(overrides) if overrides else "없음"}

[직전 동일 주기 리포트 메모리 (중복 방지)]
{prev_memory}

[적용해야 할 초전문가 플레이북 모듈 (9권 원서 기반 — 반드시 준수하고 인과·저자/원리를 자연스럽게 인용)]
{playbook_text}

[공신력 Tier-1 공식 기관 & 언론 뉴스 (이 목록 외 미확인 뉴스 창작 금지)]
{news_lines}

[실시간 매크로 대시보드 정량 스냅샷 (JSON + HTML 위젯)]
{snapshot_str}

[작성 필수 규칙]
1. 반드시 **순수 JSON 객체**만 출력하라.
2. 대시보드에 없는 수치를 절대 날조하지 마라. 결측·폴백 수치는 `(직전 확정치)`로 명시하라.
3. `00_desk_protocol_and_fallacies.md`의 모든 금지 규칙(상투어 금지, Level/Flow/Trend 분리, 환노출 계좌 손익 부호 고정, 코어 격리 vs 위성 스로틀 구분, 메타 문구·변수명 출력 금지)을 100% 준수하라.
4. 각 본문 섹션은 피상적 1~2줄 요약이 아니라 **정량 수치(1D/5D/20D 변화폭, TIPS+BEI 분해, 섹터 TOP3/BOTTOM3 수치 등) + 도서 이론 메커니즘 인용(Baumohl, Wang, Bernanke, Ilmanen, Murphy, Marks, Dalio, Sinclair) + 투자자 포트폴리오 함의**가 담긴 깊이 있는 기관 리포트 문체(한국어)로 작성하라.
5. 아래 지정된 5개 섹션 제목을 `sections` 배열에 정확히 순서대로 채워라:
{sections_spec}

[출력 JSON 스키마]
{{
  "title": "{period_key} | 핵심 거시 스토리 한 줄 헤드라인 (35자 이내)",
  "quadrant": "골디락스 | 리플레이션 | 스태그플레이션 | 침체/디스인플레 | 혼조 중 정확히 1개",
  "guardrail": "정상 | 경계 | 위험 중 정확히 1개",
  "throttle": "정상 100% | 경계 50% | 동결 0% 중 정확히 1개",
  "summary": "노션 DB 표에 표시될 핵심 요약 (수치와 결론 포함, 180자 이내)",
  "executive_bullets": [
    "핵심 결론 1 (가장 중요한 변화/국면 + 수치)",
    "핵심 결론 2 (도서 이론 프레임 기반 인과 진단)",
    "핵심 결론 3 (코어 격리 유지 + 위성 스로틀 실행 가이드)"
  ],
  "sections": [
    {{
      "heading": "지정된 섹션 제목",
      "body": "심층 분석 본문 (문단 및 불릿 '- ' 활용, 핵심 수치·이론·함의 포함)"
    }}
  ],
  "falsification_triggers": [
    "정량 반증 조건 1 (구체적 수치 기준과 달성 시 판정 변경 방향)",
    "정량 반증 조건 2"
  ],
  "cited_news_indices": [0, 1, 2]
}}
"""


def clean_report_dict(raw: dict[str, Any], period: str, period_key: str) -> dict[str, Any]:
    valid_quads = {"골디락스", "리플레이션", "스태그플레이션", "침체/디스인플레", "혼조"}
    valid_guards = {"정상", "경계", "위험"}
    valid_throttles = {"정상 100%", "경계 50%", "동결 0%"}

    quad = sanitize_text(raw.get("quadrant", "혼조"))
    if quad not in valid_quads:
        quad = "침체/디스인플레" if "침체" in quad else ("스태그플레이션" if "스태그" in quad else "혼조")

    guard = sanitize_text(raw.get("guardrail", "경계"))
    if guard not in valid_guards:
        guard = "위험" if "위험" in guard else ("정상" if "정상" in guard else "경계")

    throttle = sanitize_text(raw.get("throttle", "경계 50%"))
    if throttle not in valid_throttles:
        throttle = (
            "동결 0%"
            if ("0%" in throttle or "동결" in throttle)
            else ("정상 100%" if ("100%" in throttle or "정상" in throttle) else "경계 50%")
        )

    title = sanitize_text(raw.get("title", f"{period_key} | {period} 매크로 리포트"))
    if not title.startswith(period_key):
        title = f"{period_key} | {title}"

    sections = []
    for sec in raw.get("sections", []):
        if isinstance(sec, dict):
            sections.append(
                {
                    "heading": sanitize_text(sec.get("heading", "")),
                    "body": sanitize_text(sec.get("body", "")),
                }
            )

    return {
        "period": period,
        "period_key": period_key,
        "title": title[:110],
        "quadrant": quad,
        "guardrail": guard,
        "throttle": throttle,
        "summary": sanitize_text(raw.get("summary", ""))[:350],
        "executive_bullets": [sanitize_text(x) for x in raw.get("executive_bullets", []) if str(x).strip()],
        "sections": sections,
        "falsification_triggers": [
            sanitize_text(x) for x in raw.get("falsification_triggers", []) if str(x).strip()
        ],
        "cited_news_indices": raw.get("cited_news_indices", []),
    }


# ---------------------------------------------------------------------------
# 8. Notion Database Auto-Schema & Rich Block Upsert
# ---------------------------------------------------------------------------
def notion_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


def make_rich_text(text: str, bold: bool = False) -> list[dict[str, Any]]:
    text = text or ""
    if not text:
        return [{"type": "text", "text": {"content": " "}}]

    parts: list[dict[str, Any]] = []
    tokens = re.split(r"(\*\*[^*]+\*\*)", text)
    for tok in tokens:
        if not tok:
            continue
        is_bold = bold
        content = tok
        if tok.startswith("**") and tok.endswith("**") and len(tok) > 4:
            is_bold = True
            content = tok[2:-2]
        for i in range(0, len(content), 1850):
            chunk = content[i : i + 1850]
            item: dict[str, Any] = {"type": "text", "text": {"content": chunk}}
            if is_bold:
                item["annotations"] = {"bold": True}
            parts.append(item)
    return parts[:95]


def ensure_notion_schema(token: str, db_id: str) -> str:
    url = f"{NOTION_API_BASE}/databases/{db_id}"
    resp = SESSION.get(url, headers=notion_headers(token), timeout=30)
    if resp.status_code != 200:
        raise RuntimeError(f"Notion DB 조회 실패 (HTTP {resp.status_code}): {resp.text[:300]}")
    db = resp.json()
    props = db.get("properties", {})

    title_prop = "이름"
    for pname, pdef in props.items():
        if pdef.get("type") == "title":
            title_prop = pname
            break

    desired: dict[str, Any] = {
        "주기": {
            "select": {
                "options": [
                    {"name": "Daily", "color": "blue"},
                    {"name": "Weekly", "color": "purple"},
                    {"name": "Monthly", "color": "green"},
                    {"name": "Quarterly", "color": "orange"},
                    {"name": "Yearly", "color": "red"},
                ]
            }
        },
        "기간키": {"rich_text": {}},
        "날짜": {"date": {}},
        "4사분면": {
            "select": {
                "options": [
                    {"name": "골디락스", "color": "green"},
                    {"name": "리플레이션", "color": "yellow"},
                    {"name": "스태그플레이션", "color": "red"},
                    {"name": "침체/디스인플레", "color": "blue"},
                    {"name": "혼조", "color": "gray"},
                ]
            }
        },
        "가드레일": {
            "select": {
                "options": [
                    {"name": "정상", "color": "green"},
                    {"name": "경계", "color": "yellow"},
                    {"name": "위험", "color": "red"},
                ]
            }
        },
        "위성 스로틀": {
            "select": {
                "options": [
                    {"name": "정상 100%", "color": "green"},
                    {"name": "경계 50%", "color": "yellow"},
                    {"name": "동결 0%", "color": "red"},
                ]
            }
        },
        "핵심 요약": {"rich_text": {}},
        "적용 모듈": {
            "multi_select": {
                "options": [
                    {"name": label, "color": "default"}
                    for k, (_, label) in PLAYBOOK_FILES.items()
                    if k != "00"
                ]
            }
        },
    }

    patch_props = {}
    for k, v in desired.items():
        if k not in props:
            patch_props[k] = v
        elif k == "주기" and props[k].get("type") == "select":
            existing_names = {o.get("name") for o in props[k].get("select", {}).get("options", [])}
            if not set(ALL_PERIODS).issubset(existing_names):
                patch_props[k] = v

    if patch_props:
        p_resp = SESSION.patch(
            url,
            headers=notion_headers(token),
            json={"properties": patch_props},
            timeout=30,
        )
        if p_resp.status_code != 200:
            print(f"[WARN] Notion 스키마 자동 보강 실패: {p_resp.status_code} {p_resp.text[:250]}")
        else:
            print(f"[NOTION] DB 속성 자동 생성/갱신 완료: {list(patch_props.keys())}")

    return title_prop


def build_notion_blocks(
    report: dict[str, Any],
    module_labels: list[str],
    overrides: list[str],
    news_items: list[dict[str, str]],
    model_used: str,
    now_kst: datetime,
) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []

    meta_line = (
        f"주기: {report['period']} ({report['period_key']})  |  "
        f"4사분면: {report['quadrant']}  |  가드레일: {report['guardrail']}  |  "
        f"위성 스로틀: {report['throttle']}\n"
        f"적용 이론 모듈: {', '.join(module_labels) if module_labels else '기본 프로토콜'}"
        + (f"  |  이상신호 오버라이드: {', '.join(overrides)}" if overrides else "")
    )
    blocks.append(
        {
            "object": "block",
            "type": "callout",
            "callout": {
                "icon": {"type": "emoji", "emoji": "🏛️"},
                "color": "gray_background",
                "rich_text": make_rich_text(meta_line),
            },
        }
    )

    if report.get("executive_bullets"):
        blocks.append(
            {
                "object": "block",
                "type": "heading_2",
                "heading_2": {"rich_text": make_rich_text("핵심 요약 (Executive Brief)")},
            }
        )
        for b in report["executive_bullets"]:
            blocks.append(
                {
                    "object": "block",
                    "type": "bulleted_list_item",
                    "bulleted_list_item": {"rich_text": make_rich_text(b)},
                }
            )

    blocks.append({"object": "block", "type": "divider", "divider": {}})

    for sec in report.get("sections", []):
        if sec.get("heading"):
            blocks.append(
                {
                    "object": "block",
                    "type": "heading_2",
                    "heading_2": {"rich_text": make_rich_text(sec["heading"])},
                }
            )
        body = sec.get("body", "")
        for para in body.splitlines():
            line = para.strip()
            if not line:
                continue
            if line.startswith(("- ", "• ", "* ")):
                blocks.append(
                    {
                        "object": "block",
                        "type": "bulleted_list_item",
                        "bulleted_list_item": {"rich_text": make_rich_text(line[2:].strip())},
                    }
                )
            elif re.match(r"^\d+\.\s+", line):
                clean_item = re.sub(r"^\d+\.\s+", "", line)
                blocks.append(
                    {
                        "object": "block",
                        "type": "numbered_list_item",
                        "numbered_list_item": {"rich_text": make_rich_text(clean_item)},
                    }
                )
            else:
                blocks.append(
                    {
                        "object": "block",
                        "type": "paragraph",
                        "paragraph": {"rich_text": make_rich_text(line)},
                    }
                )

    if report.get("falsification_triggers"):
        blocks.append({"object": "block", "type": "divider", "divider": {}})
        blocks.append(
            {
                "object": "block",
                "type": "heading_3",
                "heading_3": {"rich_text": make_rich_text("반증 조건 (Falsification Triggers)")},
            }
        )
        for trig in report["falsification_triggers"]:
            blocks.append(
                {
                    "object": "block",
                    "type": "quote",
                    "quote": {"rich_text": make_rich_text(trig)},
                }
            )

    news_children = []
    for n in news_items[:15]:
        txt = f"[{n['tier']} | {n['source']} | {n['date']}] {n['title']}"
        rt: list[dict[str, Any]] = [{"type": "text", "text": {"content": txt[:1800]}}]
        if n.get("link", "").startswith("http"):
            rt[0]["text"]["link"] = {"url": n["link"]}
        news_children.append(
            {
                "object": "block",
                "type": "bulleted_list_item",
                "bulleted_list_item": {"rich_text": rt},
            }
        )
    if not news_children:
        news_children.append(
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": make_rich_text("수집된 신규 Tier-1 뉴스 없음.")},
            }
        )

    blocks.append(
        {
            "object": "block",
            "type": "toggle",
            "toggle": {
                "rich_text": make_rich_text(f"📰 참조한 공신력 Tier-1 출처 ({len(news_items[:15])}건)"),
                "children": news_children,
            },
        }
    )

    blocks.append(
        {
            "object": "block",
            "type": "paragraph",
            "paragraph": {
                "rich_text": make_rich_text(
                    f"생성 시각: {now_kst.strftime('%Y-%m-%d %H:%M KST')} | 모델: {model_used} | "
                    "※ 본 리포트는 정량 대시보드와 거시 이론 플레이북을 결합한 리서치 참고 자료이며, 최종 투자 결정은 투자자 본인에게 있습니다."
                )
            },
        }
    )
    return blocks


def find_existing_notion_page(token: str, db_id: str, period: str, period_key: str) -> str | None:
    url = f"{NOTION_API_BASE}/databases/{db_id}/query"
    payload = {
        "filter": {
            "and": [
                {"property": "주기", "select": {"equals": period}},
                {"property": "기간키", "rich_text": {"equals": period_key}},
            ]
        },
        "page_size": 5,
    }
    resp = SESSION.post(url, headers=notion_headers(token), json=payload, timeout=30)
    if resp.status_code != 200:
        return None
    results = resp.json().get("results", [])
    return results[0]["id"] if results else None


def clear_page_children(token: str, page_id: str) -> None:
    url = f"{NOTION_API_BASE}/blocks/{page_id}/children?page_size=100"
    resp = SESSION.get(url, headers=notion_headers(token), timeout=30)
    if resp.status_code != 200:
        return
    for blk in resp.json().get("results", []):
        bid = blk.get("id")
        if bid:
            SESSION.delete(f"{NOTION_API_BASE}/blocks/{bid}", headers=notion_headers(token), timeout=20)


def append_blocks_batched(token: str, page_id: str, blocks: list[dict[str, Any]]) -> None:
    url = f"{NOTION_API_BASE}/blocks/{page_id}/children"
    for i in range(0, len(blocks), 90):
        batch = blocks[i : i + 90]
        resp = SESSION.patch(url, headers=notion_headers(token), json={"children": batch}, timeout=45)
        if resp.status_code != 200:
            raise RuntimeError(f"Notion 블록 추가 실패: HTTP {resp.status_code} {resp.text[:300]}")


def upsert_notion_report(
    token: str,
    db_id: str,
    title_prop: str,
    report: dict[str, Any],
    module_labels: list[str],
    overrides: list[str],
    news_items: list[dict[str, str]],
    model_used: str,
    now_kst: datetime,
) -> None:
    icon_map = {
        "Daily": "📰",
        "Weekly": "📅",
        "Monthly": "🗓️",
        "Quarterly": "📊",
        "Yearly": "🏛️",
    }

    properties: dict[str, Any] = {
        title_prop: {"title": make_rich_text(report["title"])},
        "주기": {"select": {"name": report["period"]}},
        "기간키": {"rich_text": make_rich_text(report["period_key"])},
        "날짜": {"date": {"start": now_kst.strftime("%Y-%m-%d")}},
        "4사분면": {"select": {"name": report["quadrant"]}},
        "가드레일": {"select": {"name": report["guardrail"]}},
        "위성 스로틀": {"select": {"name": report["throttle"]}},
        "핵심 요약": {"rich_text": make_rich_text(report["summary"])},
        "적용 모듈": {"multi_select": [{"name": m} for m in module_labels]},
    }

    blocks = build_notion_blocks(report, module_labels, overrides, news_items, model_used, now_kst)
    existing_id = find_existing_notion_page(token, db_id, report["period"], report["period_key"])

    if existing_id:
        resp = SESSION.patch(
            f"{NOTION_API_BASE}/pages/{existing_id}",
            headers=notion_headers(token),
            json={"properties": properties, "icon": {"type": "emoji", "emoji": icon_map.get(report["period"], "📄")}},
            timeout=30,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Notion 페이지 속성 갱신 실패: HTTP {resp.status_code} {resp.text[:300]}")
        clear_page_children(token, existing_id)
        append_blocks_batched(token, existing_id, blocks)
        print(f"[NOTION] 기존 {report['period']} 리포트 덮어쓰기(Upsert) 완료: {report['title']}")
    else:
        payload = {
            "parent": {"database_id": db_id},
            "icon": {"type": "emoji", "emoji": icon_map.get(report["period"], "📄")},
            "properties": properties,
            "children": blocks[:90],
        }
        resp = SESSION.post(f"{NOTION_API_BASE}/pages", headers=notion_headers(token), json=payload, timeout=45)
        if resp.status_code != 200:
            raise RuntimeError(f"Notion 신규 페이지 생성 실패: HTTP {resp.status_code} {resp.text[:300]}")
        page_id = resp.json()["id"]
        if len(blocks) > 90:
            append_blocks_batched(token, page_id, blocks[90:])
        print(f"[NOTION] 신규 {report['period']} 리포트 생성 완료: {report['title']}")


# ---------------------------------------------------------------------------
# 9. Main Pipeline
# ---------------------------------------------------------------------------
def main() -> None:
    now_kst = datetime.now(KST)
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    notion_token = os.getenv("NOTION_TOKEN", "").strip()
    notion_db_id = extract_notion_uuid(os.getenv("NOTION_MACRO_REPORT_DB_ID", ""))

    if not gemini_key:
        raise RuntimeError("GEMINI_API_KEY 환경변수가 설정되지 않았습니다.")

    archive = load_archive()
    targets = determine_target_periods(now_kst, archive)
    print(f"[START] {now_kst.strftime('%Y-%m-%d %H:%M KST')} | 발행 대상 주기: {targets}")

    snapshot, signals = collect_dashboard_snapshot()
    playbook_index = build_playbook_file_index()
    model_candidates = discover_gemini_models(gemini_key)

    title_prop = None
    if notion_token and notion_db_id:
        try:
            title_prop = ensure_notion_schema(notion_token, notion_db_id)
        except Exception as exc:
            print(f"[WARN] Notion DB 연결 실패(아카이브 JSON은 계속 저장): {exc}")
            notion_db_id = ""
    else:
        print("[INFO] NOTION_TOKEN 또는 NOTION_MACRO_REPORT_DB_ID 미설정 -> 아카이브 JSON만 갱신")

    news_cache: dict[int, list[dict[str, str]]] = {}
    failures: list[str] = []

    for period in targets:
        try:
            period_key = get_period_key(period, now_kst)
            lookback = PERIOD_SECTION_BLUEPRINTS[period]["lookback_days"]
            if lookback not in news_cache:
                news_cache[lookback] = fetch_tier1_news(lookback_days=lookback)
            news_items = news_cache[lookback]

            playbook_text, module_labels, overrides = load_routed_playbooks(period, signals, playbook_index)
            prev_memory = get_previous_report_memory(archive, period, period_key)

            prompt = build_prompt(
                period=period,
                period_key=period_key,
                now_kst=now_kst,
                playbook_text=playbook_text,
                overrides=overrides,
                snapshot=snapshot,
                news_items=news_items,
                prev_memory=prev_memory,
            )

            raw_report, model_used = call_gemini(prompt, gemini_key, model_candidates)
            report = clean_report_dict(raw_report, period, period_key)
            print(
                f"[GEMINI] {period} ({period_key}) 생성 완료 | model={model_used} | "
                f"quad={report['quadrant']} | throttle={report['throttle']}"
            )

            if notion_token and notion_db_id and title_prop:
                upsert_notion_report(
                    token=notion_token,
                    db_id=notion_db_id,
                    title_prop=title_prop,
                    report=report,
                    module_labels=module_labels,
                    overrides=overrides,
                    news_items=news_items,
                    model_used=model_used,
                    now_kst=now_kst,
                )

            entry = {
                **report,
                "date": now_kst.strftime("%Y-%m-%d"),
                "updated_kst": now_kst.strftime("%Y-%m-%d %H:%M KST"),
                "model": model_used,
                "modules": module_labels,
                "overrides": overrides,
                "news_sources": [
                    {"tier": n["tier"], "source": n["source"], "date": n["date"], "title": n["title"]}
                    for n in news_items[:12]
                ],
            }
            existing_reports = [
                r
                for r in archive.get("reports", [])
                if not (r.get("period") == period and r.get("period_key") == period_key)
            ]
            archive["reports"] = [entry] + existing_reports
            save_archive(archive)

        except Exception as exc:
            msg = f"{period} 실패: {exc}"
            print(f"[ERROR] {msg}")
            failures.append(msg)

    if failures:
        raise RuntimeError(" | ".join(failures))
    print("[DONE] 모든 대상 주기 리포트 발행 완료.")


if __name__ == "__main__":
    main()
