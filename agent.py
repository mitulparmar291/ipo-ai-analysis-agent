import os
import re
import csv
import sys
import json
import time
from itertools import zip_longest
from datetime import datetime, date
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()
GEMINI_KEY = os.getenv("GEMINI_API_KEY")
REPORTS_DIR = "reports"
ACCURACY_LOG_FILE = "accuracy_log.csv"
BASE_URL = "https://ipomaster.net"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_PARAMS = {
    "ipo_type": "All (Mainboard + SME)",
    "min_gmp": 20,
    "min_total_sub": 2.0,
    "min_qib_sub": 1.0,
    "prefer_fresh": True,
    "strict_red_flags": True,
    "enable_crosscheck": True,
    "extra_rule": "",
}

LOG_FIELDNAMES = [
    "date",
    "slug",
    "company_name",
    "ipo_type",
    "price_band",
    "issue_price",
    "match_status",
    "safe_pct",
    "live_gmp",
    "total_sub",
    "listing_price",
    "actual_gain_pct",
    "verdict",
]


# 1. Auto-delete logic: 7 divas thi juni reports delete kari deshe (accuracy_log.csv safe raheshe)
def cleanup_old_reports(folder=REPORTS_DIR, days=7):
    if not os.path.exists(folder):
        return 0
    cutoff_time = time.time() - (days * 86400)
    deleted_count = 0
    for filename in os.listdir(folder):
        filepath = os.path.join(folder, filename)
        if os.path.isfile(filepath) and os.path.getmtime(filepath) < cutoff_time:
            os.remove(filepath)
            deleted_count += 1
    return deleted_count


# 2. Save Report (ek divas ni 1 latest file = max 7 files)
def save_report(report_text, folder=REPORTS_DIR):
    os.makedirs(folder, exist_ok=True)
    deleted = cleanup_old_reports(folder, days=7)
    if deleted:
        print(f"7 divas thi juni {deleted} report file(s) auto-delete thai gayi.")
    today_str = datetime.now().strftime("%Y-%m-%d")
    filepath = os.path.join(folder, f"ipo_report_{today_str}.md")
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(report_text)
    return filepath


# 3. Fast HTTP fetcher with automatic Playwright fallback
def fetch_html(url, wait_ms=3000, force_playwright=False):
    if not force_playwright:
        try:
            res = requests.get(
                url,
                headers={
                    "User-Agent": BROWSER_UA,
                    "Accept-Language": "en-IN,en;q=0.9",
                },
                timeout=18,
            )
            if res.status_code == 200 and len(res.text) > 2500:
                return res.text
        except Exception as e:
            print(f"[INFO] requests failed for {url} ({e}), trying Playwright...")

    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(user_agent=BROWSER_UA)
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(wait_ms)
            html = page.content()
            browser.close()
            return html
    except Exception as e:
        print(f"[WARN] Playwright failed for {url}: {e}")
        return ""


# 4. Parsing Helpers
def extract_slug_from_href(href):
    if not href:
        return None
    m = re.search(r"/ipos?/([a-z0-9-]+)", href.lower())
    return m.group(1) if m else None


def parse_table_with_slugs(table):
    rows_out = []
    headers = [th.get_text(" ", strip=True) for th in table.select("thead th")]
    if not headers:
        first_tr = table.select_one("tr")
        if first_tr:
            headers = [c.get_text(" ", strip=True) for c in first_tr.find_all(["th", "td"])]

    body_rows = table.select("tbody tr") or table.select("tr")[1:]
    for tr in body_rows:
        cols = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if not cols:
            continue
        row_dict = {}
        for idx, (hdr, val) in enumerate(zip_longest(headers, cols, fillvalue="")):
            key = hdr if hdr else f"col_{idx}"
            row_dict[key] = val

        for a in tr.select("a[href]"):
            slug = extract_slug_from_href(a["href"])
            if slug:
                row_dict["_slug"] = slug
                row_dict["_detail_url"] = f"{BASE_URL}/ipos/{slug}"
                break
        rows_out.append(row_dict)
    return rows_out


def parse_x_value(text):
    if not text:
        return None
    m = re.search(r"([\d,]+(?:\.\d+)?)\s*x", str(text), re.IGNORECASE)
    return float(m.group(1).replace(",", "")) if m else None


def parse_gmp_percent(text):
    if not text:
        return None
    m = re.search(r"([-+]?\d+(?:\.\d+)?)\s*%", str(text))
    return float(m.group(1)) if m else None


def parse_rupee_number(text):
    if not text:
        return None
    cleaned = str(text).replace(",", "").replace("₹", "").replace("−", "-")
    m = re.search(r"([-+]?\d+(?:\.\d+)?)", cleaned)
    return float(m.group(1)) if m else None


def extract_upper_price(price_band_text):
    if not price_band_text:
        return None
    nums = re.findall(r"[\d,]+(?:\.\d+)?", str(price_band_text))
    if not nums:
        return None
    try:
        return max(float(n.replace(",", "")) for n in nums)
    except ValueError:
        return None


def parse_date_safe(text):
    if not text:
        return None
    cleaned = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", str(text).strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned)
    formats = [
        "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y",
        "%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d", "%d %b, %Y",
        "%d %b %y", "%d-%b-%y",
    ]
    for fmt in formats:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    for fmt in ("%d %b", "%d-%b", "%b %d"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return date(date.today().year, dt.month, dt.day)
        except ValueError:
            continue
    return None


def safe_int(val, default=50):
    try:
        cleaned = re.sub(r"[^0-9]", "", str(val))
        return max(0, min(100, int(cleaned))) if cleaned else default
    except Exception:
        return default


# 5. DUAL-SOURCE CROSS-CHECK: Groww Live Subscription Fetcher & Comparator
def fetch_groww_subscription(slug):
    groww_slug = slug if slug.endswith("-ipo") else f"{slug}-ipo"
    url = f"https://groww.in/ipo/{groww_slug}"

    # Try fast requests first; if JS-only, fallback to Playwright
    html = fetch_html(url, wait_ms=2500, force_playwright=False)
    text = BeautifulSoup(html, "html.parser").get_text("\n", strip=True) if html else ""
    if "Subscription rate" not in text:
        html = fetch_html(url, wait_ms=3000, force_playwright=True)
        text = BeautifulSoup(html, "html.parser").get_text("\n", strip=True) if html else ""

    if not text or "Subscription rate" not in text:
        return {"source_url": url, "available": False}

    section = text.split("Subscription rate", 1)[1][:750]
    patterns = {
        "qib": r"Qualified Institutional Buyers\s*([\d.,]+x)",
        "nii": r"Non-Institutional Investors?\s*([\d.,]+x)",
        "retail": r"Retail Individual Investors?\s*([\d.,]+x)",
        "total": r"Total\s*([\d.,]+x)",
        "as_of": r"(As of\s+[^\n]+)",
    }
    result = {"source_url": url, "available": False}
    for key, pat in patterns.items():
        m = re.search(pat, section, re.IGNORECASE)
        if m:
            result[key] = m.group(1).strip()

    if "total" in result or "qib" in result:
        result["available"] = True
    return result


def cross_check_subscription(ipomaster_total, groww_sub):
    if not isinstance(groww_sub, dict) or not groww_sub.get("available"):
        return {
            "status": "Single Source",
            "ipomaster_total": ipomaster_total,
            "groww_total": None,
            "diff_pct": None,
            "note": "Groww par aa IPO no live subscription page na malyo (SME/unlisted on Groww), khali ipomaster.net use thayu.",
        }

    groww_total = parse_x_value(groww_sub.get("total"))
    if ipomaster_total is None and groww_total is not None:
        return {
            "status": "Groww Backup Used",
            "ipomaster_total": None,
            "groww_total": groww_total,
            "diff_pct": None,
            "note": f"ipomaster par Total Sub unavailable hatu, Groww live ({groww_total}x) use thayu.",
        }

    if ipomaster_total is None or groww_total is None:
        return {
            "status": "Single Source",
            "ipomaster_total": ipomaster_total,
            "groww_total": groww_total,
            "diff_pct": None,
            "note": "Banne sources mathi numeric comparison possible nathi.",
        }

    denom = max(ipomaster_total, groww_total, 0.01)
    diff_pct = round((abs(ipomaster_total - groww_total) / denom) * 100, 1)

    if diff_pct > 20.0:
        return {
            "status": "Mismatch Warning",
            "ipomaster_total": ipomaster_total,
            "groww_total": groww_total,
            "diff_pct": diff_pct,
            "note": (
                f"DATA MISMATCH ({diff_pct}% farak): ipomaster.net = {ipomaster_total}x vs "
                f"Groww = {groww_total}x ({groww_sub.get('as_of', 'Live')}). Closing day par live exchange/broker feed check karjo."
            ),
        }

    return {
        "status": "Verified",
        "ipomaster_total": ipomaster_total,
        "groww_total": groww_total,
        "diff_pct": diff_pct,
        "note": f"Verified ({diff_pct}% farak): ipomaster.net ({ipomaster_total}x) & Groww ({groww_total}x) match thay che.",
    }


# 6. Fetch Open IPOs List + Live Subscription + Live GMP from ipomaster.net
def fetch_ipomaster_open_data():
    open_url = f"{BASE_URL}/all-ipos?status=ongoing"
    sub_url = f"{BASE_URL}/ipo-subscription"
    gmp_url = f"{BASE_URL}/ipo-gmp"

    print("   -> Open IPOs list fetch thai rahi che...")
    open_html = fetch_html(open_url)
    print("   -> Live Subscription table fetch thai rahyo che...")
    sub_html = fetch_html(sub_url)
    print("   -> Live GMP table fetch thai rahyo che...")
    gmp_html = fetch_html(gmp_url)

    open_slugs = {}
    sub_by_slug = {}
    gmp_by_slug = {}

    if sub_html:
        soup = BeautifulSoup(sub_html, "html.parser")
        for table in soup.select("table"):
            for r in parse_table_with_slugs(table):
                slug = r.get("_slug")
                if not slug:
                    continue
                sub_by_slug[slug] = r
                row_str = " ".join(str(v).lower() for v in r.values())
                if (
                    ("today" in row_str or "open" in row_str or "closes" in row_str)
                    and "closed" not in row_str
                    and "opens " not in row_str
                ):
                    open_slugs[slug] = r.get("_detail_url")

    if open_html:
        soup = BeautifulSoup(open_html, "html.parser")
        main_tables = soup.select("table")
        if main_tables:
            for r in parse_table_with_slugs(main_tables[0]):
                slug = r.get("_slug")
                row_str = " ".join(str(v).lower() for v in r.values())
                if slug and "closed" not in row_str and "upcoming" not in row_str:
                    open_slugs[slug] = f"{BASE_URL}/ipos/{slug}"

    if gmp_html:
        soup = BeautifulSoup(gmp_html, "html.parser")
        for table in soup.select("table"):
            for r in parse_table_with_slugs(table):
                slug = r.get("_slug")
                if slug:
                    gmp_by_slug[slug] = r

    return open_slugs, sub_by_slug, gmp_by_slug


# 7. Extract 3-5 Day GMP History Trend
def extract_gmp_history_trend(soup):
    history_entries = []

    for table in soup.select("table"):
        headers = [th.get_text(" ", strip=True).lower() for th in table.select("thead th")]
        if not headers:
            first_tr = table.select_one("tr")
            if first_tr:
                headers = [c.get_text(" ", strip=True).lower() for c in first_tr.find_all(["th", "td"])]

        hdr_joined = " ".join(headers)
        if "gmp" in hdr_joined and ("date" in hdr_joined or "day" in hdr_joined or "updated" in hdr_joined):
            date_idx = next((i for i, h in enumerate(headers) if "date" in h or "day" in h), 0)
            gmp_idx = next((i for i, h in enumerate(headers) if "gmp" in h and "est" not in h), 1)
            pct_idx = next((i for i, h in enumerate(headers) if "%" in h or "gain" in h or "listing" in h), None)

            body_rows = table.select("tbody tr") or table.select("tr")[1:]
            for tr in body_rows[:7]:
                cols = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
                if len(cols) <= max(date_idx, gmp_idx):
                    continue
                dt_str = cols[date_idx]
                gmp_str = cols[gmp_idx]
                pct_str = cols[pct_idx] if (pct_idx is not None and pct_idx < len(cols)) else gmp_str
                val_rs = parse_rupee_number(gmp_str)
                val_pct = parse_gmp_percent(pct_str) or parse_gmp_percent(gmp_str)
                dt_obj = parse_date_safe(dt_str)

                if val_rs is not None or val_pct is not None:
                    history_entries.append({
                        "date": dt_str,
                        "_date_obj": dt_obj,
                        "gmp_text": gmp_str,
                        "gmp_rs": val_rs,
                        "gmp_pct": val_pct,
                    })
            if history_entries:
                break

    if len(history_entries) < 2:
        return {
            "direction": "Unavailable",
            "points_checked": len(history_entries),
            "summary": "GMP history table ma 2 thi ocha data points che",
            "recent_history": [{k: v for k, v in e.items() if k != "_date_obj"} for e in history_entries[:5]],
        }

    valid_dates = [e for e in history_entries if e["_date_obj"] is not None]
    if len(valid_dates) >= 2:
        ordered = sorted(valid_dates, key=lambda x: x["_date_obj"])[-5:]
    else:
        ordered = list(reversed(history_entries[:5]))

    vals = [e["gmp_pct"] for e in ordered if e["gmp_pct"] is not None]
    unit = "%"
    if len(vals) < 2:
        vals = [e["gmp_rs"] for e in ordered if e["gmp_rs"] is not None]
        unit = "₹"

    if len(vals) < 2:
        direction = "Unavailable"
        summary = "Numeric GMP trend parse nathi thayu"
    else:
        oldest_val, latest_val = vals[0], vals[-1]
        diff = round(latest_val - oldest_val, 2)
        threshold = 2.0 if unit == "%" else max(3.0, abs(oldest_val) * 0.12)
        direction = "Rising" if diff >= threshold else "Falling" if diff <= -threshold else "Stable"
        trail = " -> ".join(f"{v}{unit}" if unit == "%" else f"₹{v}" for v in vals)
        sign = "+" if diff > 0 else ""
        summary = f"{trail} ({sign}{diff}{unit} in last {len(vals)} updates)"

    clean_hist = [{k: v for k, v in e.items() if k != "_date_obj"} for e in ordered]
    return {
        "direction": direction,
        "points_checked": len(ordered),
        "summary": summary,
        "recent_history": clean_hist,
    }


# 8. Detect Current Bidding Day
def detect_bidding_day(clean_text, sub_row):
    today = date.today()
    combined_sub = " ".join(str(v).lower() for v in (sub_row or {}).values())

    if "closes today" in combined_sub or "last day" in combined_sub or "day 3" in combined_sub:
        return {"stage": "Day 3 (Closing Day)", "day_num": 3, "reason": "Live tracker ma 'Closes Today / Day 3' che"}
    if "day 2" in combined_sub:
        return {"stage": "Day 2 (Mid Day)", "day_num": 2, "reason": "Live tracker ma 'Day 2' che"}
    if "day 1" in combined_sub or "opens today" in combined_sub:
        return {"stage": "Day 1 (Opening Day)", "day_num": 1, "reason": "Live tracker ma 'Day 1 / Opens Today' che"}

    open_m = re.search(
        r"(?:IPO\s+Open\s+Date|Open\s+Date|Opens\s+on)[:\s]*([A-Za-z0-9,\-\s]{5,20}?)(?=\s*(?:IPO|Close|Closes|Listing|Face|\||$))",
        clean_text,
        re.IGNORECASE,
    )
    close_m = re.search(
        r"(?:IPO\s+Close\s+Date|Close\s+Date|Closes\s+on)[:\s]*([A-Za-z0-9,\-\s]{5,20}?)(?=\s*(?:IPO|Allotment|Listing|Basis|\||$))",
        clean_text,
        re.IGNORECASE,
    )
    open_dt = parse_date_safe(open_m.group(1)) if open_m else None
    close_dt = parse_date_safe(close_m.group(1)) if close_m else None

    if close_dt and today >= close_dt:
        return {"stage": "Day 3 (Closing Day)", "day_num": 3, "reason": f"Close date {close_dt} aaje che"}
    if open_dt:
        diff_days = (today - open_dt).days + 1
        if diff_days <= 1:
            return {"stage": "Day 1 (Opening Day)", "day_num": 1, "reason": f"Open date {open_dt} mujab Day 1 che"}
        elif diff_days == 2:
            return {"stage": "Day 2 (Mid Day)", "day_num": 2, "reason": f"Open date {open_dt} mujab Day 2 che"}
        else:
            return {"stage": "Day 3 (Closing Day)", "day_num": 3, "reason": f"Open date {open_dt} mujab Day {diff_days} (Final phase) che"}

    return {"stage": "Active (Day Unknown)", "day_num": 2, "reason": "Exact day date parse nathi thai, balanced weightage use thayu"}


# 9. Structural Red Flags Detector
def detect_preliminary_red_flags(ipo_type, clean_text, gmp_trend):
    flags = []
    penalty = 0

    if ipo_type == "SME":
        flags.append("SME IPO Risk: Minimum ₹1 Lakh+ lot size ane listing pachi liquidity/circuit risk vadhare hoy che.")
        penalty += 5

    if gmp_trend.get("direction") == "Falling":
        flags.append(f"Falling GMP Trend: Grey market demand ghati rahi che ({gmp_trend.get('summary')}).")
        penalty += 10

    fresh_m = re.search(r"Fresh\s+Issue[^₹\d]{0,25}₹?\s*([\d.,]+)\s*Cr", clean_text, re.IGNORECASE)
    ofs_m = re.search(r"Offer\s+for\s+Sale[^₹\d]{0,25}₹?\s*([\d.,]+)\s*Cr", clean_text, re.IGNORECASE)
    if fresh_m and ofs_m:
        try:
            fresh_val = float(fresh_m.group(1).replace(",", ""))
            ofs_val = float(ofs_m.group(1).replace(",", ""))
            total = fresh_val + ofs_val
            if total > 0:
                ofs_pct = round((ofs_val / total) * 100)
                if ofs_pct >= 60:
                    flags.append(f"Heavy OFS ({ofs_pct}%): Issue na motabhag na paisa company growth karta promoters/investors exit ma jay che.")
                    penalty += 8
        except ValueError:
            pass
    elif re.search(r"100%\s*(?:Offer\s+for\s+Sale|OFS)|entirely\s+an\s+offer\s+for\s+sale", clean_text, re.IGNORECASE):
        flags.append("100% OFS Issue: Company ma koi navo fresh growth capital nahi aave.")
        penalty += 10

    if re.search(r"repayment\s+(?:or\s+prepayment\s+)?of\s+(?:certain\s+)?(?:outstanding\s+)?borrowings", clean_text, re.IGNORECASE):
        flags.append("Debt Repayment Object: Fresh issue no hisso junu deva (borrowings) chukavva ma vaprashe—debt levels check karva jaruri che.")
        penalty += 4

    return flags, penalty


# 10. Fetch Individual IPO Detail Page
def fetch_ipo_detail_page(slug):
    url = f"{BASE_URL}/ipos/{slug}"
    html = fetch_html(url)
    if not html:
        return {"url": url, "error": "Page load failed"}

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer", "svg", "noscript"]):
        tag.decompose()

    gmp_trend = extract_gmp_history_trend(soup)
    main_el = soup.find("main") or soup.body
    clean_text = main_el.get_text(" ", strip=True) if main_el else soup.get_text(" ", strip=True)
    clean_text = re.sub(r"\s+", " ", clean_text)

    parsed = {"url": url, "gmp_trend": gmp_trend}
    header_slice = clean_text[:600].lower()
    parsed["ipo_type"] = "SME" if ("sme" in header_slice or "bse sme" in header_slice or "nse sme" in header_slice) else "Mainboard"

    gmp_m = re.search(r"latest\s+GMP\s+is\s+([+\-−]?₹?[\d.,]+)\s*\(([-+]?\d+(?:\.\d+)?%)\)", clean_text, re.IGNORECASE)
    if gmp_m:
        parsed["gmp_rs"] = gmp_m.group(1)
        parsed["gmp_pct"] = parse_gmp_percent(gmp_m.group(2))

    sub_m = re.search(r"subscribed\s+([\d.,]+x)\s+overall", clean_text, re.IGNORECASE)
    if sub_m:
        parsed["total_sub"] = sub_m.group(1)

    qib_m = re.search(r"QIB\s+([\d.,]+x)", clean_text, re.IGNORECASE)
    nii_m = re.search(r"NII\s+([\d.,]+x)", clean_text, re.IGNORECASE)
    ret_m = re.search(r"retail\s+([\d.,]+x)", clean_text, re.IGNORECASE)
    if qib_m:
        parsed["qib_sub"] = qib_m.group(1)
    if nii_m:
        parsed["nii_sub"] = nii_m.group(1)
    if ret_m:
        parsed["retail_sub"] = ret_m.group(1)

    parsed["page_summary_text"] = clean_text[:5200]
    return parsed


# 11. Evaluate IPO (Day-Wise + Dual-Source Cross-Check + Red Flags)
def evaluate_ipo(slug, detail, sub_row, gmp_row, groww_sub, params):
    clean_text = detail.get("page_summary_text", "")
    ipo_type = detail.get("ipo_type", "Mainboard")
    gmp_trend = detail.get("gmp_trend", {"direction": "Unavailable", "summary": "Unavailable"})
    bidding_day = detect_bidding_day(clean_text, sub_row)
    day_num = bidding_day["day_num"]

    # ipomaster Total Sub
    ipomaster_total = None
    if isinstance(sub_row, dict):
        for k, v in sub_row.items():
            if "total" in k.lower():
                ipomaster_total = parse_x_value(v)
                if ipomaster_total is not None:
                    break
    if ipomaster_total is None:
        ipomaster_total = parse_x_value(detail.get("total_sub"))

    # Dual-Source Cross-Check
    crosscheck = cross_check_subscription(ipomaster_total, groww_sub)

    # Use fresher/higher total_sub if Groww is available and ahead
    groww_total = crosscheck.get("groww_total")
    if ipomaster_total is not None and groww_total is not None:
        total_sub = max(ipomaster_total, groww_total)
    else:
        total_sub = groww_total if groww_total is not None else ipomaster_total

    # QIB Sub (prefer Groww if higher/available, else ipomaster)
    ipomaster_qib = None
    if isinstance(sub_row, dict):
        for k, v in sub_row.items():
            if "qib" in k.lower():
                ipomaster_qib = parse_x_value(v)
                if ipomaster_qib is not None:
                    break
    if ipomaster_qib is None:
        ipomaster_qib = parse_x_value(detail.get("qib_sub"))

    groww_qib = parse_x_value(groww_sub.get("qib")) if isinstance(groww_sub, dict) else None
    if ipomaster_qib is not None and groww_qib is not None:
        qib_sub = max(ipomaster_qib, groww_qib)
    else:
        qib_sub = groww_qib if groww_qib is not None else ipomaster_qib

    # GMP %
    gmp_pct = detail.get("gmp_pct")
    if gmp_pct is None and isinstance(gmp_row, dict):
        for k, v in gmp_row.items():
            if "gmp" in k.lower() and "%" in str(v):
                gmp_pct = parse_gmp_percent(v)
                if gmp_pct is not None:
                    break
    if gmp_pct is None and isinstance(sub_row, dict):
        for k, v in sub_row.items():
            if "gmp" in k.lower():
                gmp_pct = parse_gmp_percent(v)
                if gmp_pct is not None:
                    break

    # Parameter Pass / Fail Evaluation (Day-Aware)
    checks = []
    passed_count = 0
    total_checked = 0

    min_gmp = float(params.get("min_gmp", 20))
    total_checked += 1
    if gmp_pct is None:
        checks.append({"parameter": f"Min GMP >= {min_gmp}%", "status": "N/A", "actual": "Unavailable"})
    elif gmp_pct >= min_gmp:
        passed_count += 1
        checks.append({"parameter": f"Min GMP >= {min_gmp}%", "status": "PASS", "actual": f"{gmp_pct}% ({gmp_trend.get('direction')})"})
    else:
        checks.append({"parameter": f"Min GMP >= {min_gmp}%", "status": "FAIL", "actual": f"{gmp_pct}% ({gmp_trend.get('direction')})"})

    min_total = float(params.get("min_total_sub", 2.0))
    total_checked += 1
    if total_sub is None:
        checks.append({"parameter": f"Total Sub >= {min_total}x", "status": "N/A", "actual": "Unavailable"})
    elif total_sub >= min_total:
        passed_count += 1
        checks.append({"parameter": f"Total Sub >= {min_total}x", "status": "PASS", "actual": f"{total_sub}x"})
    elif day_num == 1:
        checks.append({"parameter": f"Total Sub >= {min_total}x", "status": "WAIT", "actual": f"{total_sub}x (Day 1)"})
    else:
        checks.append({"parameter": f"Total Sub >= {min_total}x", "status": "FAIL", "actual": f"{total_sub}x"})

    min_qib = float(params.get("min_qib_sub", 1.0))
    total_checked += 1
    if qib_sub is None:
        checks.append({"parameter": f"QIB Sub >= {min_qib}x", "status": "N/A", "actual": "Unavailable"})
    elif qib_sub >= min_qib:
        passed_count += 1
        checks.append({"parameter": f"QIB Sub >= {min_qib}x", "status": "PASS", "actual": f"{qib_sub}x"})
    elif day_num < 3:
        checks.append({"parameter": f"QIB Sub >= {min_qib}x", "status": "WAIT", "actual": f"{qib_sub}x (QIB mostly Day 3 par aave)"})
    else:
        checks.append({"parameter": f"QIB Sub >= {min_qib}x", "status": "FAIL", "actual": f"{qib_sub}x (Closing Day par weak QIB)"})

    # Day-Wise Dynamic Weightage
    if day_num == 1:
        w_gmp, w_total, w_qib = 55, 30, 15
    elif day_num == 2:
        w_gmp, w_total, w_qib = 45, 35, 20
    else:
        w_gmp, w_total, w_qib = 30, 35, 35

    earned = 0.0
    max_possible = 0.0
    if gmp_pct is not None:
        max_possible += w_gmp
        ratio = 0.95 if gmp_pct >= 30 else 0.80 if gmp_pct >= 20 else 0.60 if gmp_pct >= 10 else 0.42 if gmp_pct >= 5 else 0.25 if gmp_pct > 0 else 0.10
        earned += w_gmp * ratio
    if total_sub is not None:
        max_possible += w_total
        ratio = 0.95 if total_sub >= 15 else 0.80 if total_sub >= 5 else 0.62 if total_sub >= 2 else 0.40 if total_sub >= 1 else (0.45 if day_num == 1 else 0.15)
        earned += w_total * ratio
    if qib_sub is not None and (day_num == 3 or qib_sub > 0):
        max_possible += w_qib
        ratio = 0.95 if qib_sub >= 10 else 0.78 if qib_sub >= 2 else 0.55 if qib_sub >= 1 else 0.18
        earned += w_qib * ratio

    base_safe = round((earned / max_possible) * 100) if max_possible > 0 else 50
    trend_dir = gmp_trend.get("direction")
    if trend_dir == "Rising":
        base_safe += 5
    elif trend_dir == "Falling":
        base_safe -= 8

    prelim_flags, flag_penalty = detect_preliminary_red_flags(ipo_type, clean_text, gmp_trend)
    if params.get("strict_red_flags", True):
        base_safe -= flag_penalty

    safe_pct = max(5, min(95, base_safe))

    return {
        "ipo_type": ipo_type,
        "bidding_day": bidding_day,
        "weightage_used": f"GMP {w_gmp}% / Total Sub {w_total}% / QIB {w_qib}%",
        "gmp_trend": gmp_trend,
        "crosscheck": crosscheck,
        "preliminary_red_flags": prelim_flags,
        "parsed_metrics": {"total_sub": total_sub, "qib_sub": qib_sub, "gmp_pct": gmp_pct},
        "parameter_checks": checks,
        "params_passed": passed_count,
        "params_total": total_checked,
        "safe_pct": safe_pct,
        "risk_pct": 100 - safe_pct,
    }


# 12. BACKTEST TRACKER (accuracy_log.csv)
def load_accuracy_log(filepath=ACCURACY_LOG_FILE):
    if not os.path.exists(filepath):
        return []
    with open(filepath, "r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def save_accuracy_log(rows, filepath=ACCURACY_LOG_FILE):
    with open(filepath, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=LOG_FIELDNAMES)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in LOG_FIELDNAMES})


def log_top_pick_to_csv(best_ipo, enriched_ipos, filepath=ACCURACY_LOG_FILE):
    if not isinstance(best_ipo, dict) or not best_ipo.get("company_name"):
        return None

    # Find matching slug from enriched_ipos
    target_name = best_ipo.get("company_name", "").lower()
    matched_slug = best_ipo.get("slug") or ""
    if not matched_slug and enriched_ipos:
        for item in enriched_ipos:
            s = item.get("slug", "")
            token = s.replace("-ipo", "").replace("-", " ")
            if token and (token in target_name or target_name.split()[0] in s):
                matched_slug = s
                break
        if not matched_slug:
            matched_slug = enriched_ipos[0].get("slug", "")
    if not matched_slug:
        matched_slug = re.sub(r"[^a-z0-9]+", "-", target_name).strip("-")

    rows = load_accuracy_log(filepath)
    today_str = datetime.now().strftime("%Y-%m-%d")
    upper_price = extract_upper_price(best_ipo.get("price_band"))

    new_entry = {
        "date": today_str,
        "slug": matched_slug,
        "company_name": best_ipo.get("company_name", ""),
        "ipo_type": best_ipo.get("ipo_type", "Mainboard"),
        "price_band": best_ipo.get("price_band", ""),
        "issue_price": str(upper_price) if upper_price else "",
        "match_status": best_ipo.get("match_status", ""),
        "safe_pct": str(safe_int(best_ipo.get("safe_pct"), 50)),
        "live_gmp": best_ipo.get("live_gmp", "Unavailable"),
        "total_sub": best_ipo.get("live_subscription", ""),
        "listing_price": "",
        "actual_gain_pct": "",
        "verdict": "Pending",
    }

    updated = False
    for r in rows:
        if r.get("slug") == matched_slug:
            # Don't overwrite if actual listing result is already recorded
            if r.get("verdict") in ("", "Pending"):
                r.update(new_entry)
            updated = True
            break

    if not updated:
        rows.append(new_entry)

    save_accuracy_log(rows, filepath)
    return matched_slug


def auto_fetch_listing_price(slug):
    url = f"{BASE_URL}/ipos/{slug}"
    html = fetch_html(url, wait_ms=2500)
    if not html:
        return None

    soup = BeautifulSoup(html, "html.parser")
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    patterns = [
        r"listed\s+at\s+₹?\s*([\d,]+(?:\.\d+)?)",
        r"listing\s+price[:\s]+₹?\s*([\d,]+(?:\.\d+)?)",
        r"BSE\s+Listing\s+Price[:\s]+₹?\s*([\d,]+(?:\.\d+)?)",
        r"NSE\s+Listing\s+Price[:\s]+₹?\s*([\d,]+(?:\.\d+)?)",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            try:
                val = float(m.group(1).replace(",", ""))
                if val > 0:
                    return val
            except ValueError:
                continue
    return None


def update_listing_result(slug, issue_price, listing_price, filepath=ACCURACY_LOG_FILE):
    rows = load_accuracy_log(filepath)
    if not issue_price or issue_price <= 0 or not listing_price or listing_price <= 0:
        return False, "Issue price ane Listing price 0 karta vadhare hova joiye."

    for r in rows:
        if r.get("slug") == slug:
            gain_pct = round(((listing_price - issue_price) / issue_price) * 100, 2)
            safe_val = safe_int(r.get("safe_pct"), 50)
            # Transparent rule: Safe >= 60% predicts positive listing; Safe < 60% predicts flat/negative
            if (safe_val >= 60 and gain_pct > 0) or (safe_val < 60 and gain_pct <= 0):
                verdict = "Accurate"
            else:
                verdict = "Missed"

            r["issue_price"] = str(round(issue_price, 2))
            r["listing_price"] = str(round(listing_price, 2))
            r["actual_gain_pct"] = f"{gain_pct:+.2f}%"
            r["verdict"] = verdict
            save_accuracy_log(rows, filepath)
            return True, f"Updated! Actual Gain: {gain_pct:+.2f}% | Verdict: {verdict}"

    return False, "Selected IPO log ma na malyo."


# 13. Gemini API Structured Comparison & Audit
def analyze_with_gemini(enriched_ipos, params):
    client = genai.Client(api_key=GEMINI_KEY)
    compact_data = json.dumps(enriched_ipos, separators=(",", ":"), ensure_ascii=False)[:30000]

    prompt = f"""
    Tame ek senior equity research analyst cho. Khali study ane analysis mate (buy/sell salah vagar),
    niche aapela hal ma CHALU (currently running open) IPOs na live data ne mara parameters mujab
    compare karo, financial red flags ane dual-source data mismatches check karo, ane badha running IPOs mathi sauthi saro IPO select karo.

    USER PARAMETERS:
    - IPO Category Filter: {params.get("ipo_type")}
    - Minimum GMP %: {params.get("min_gmp")}%
    - Minimum Total Subscription: {params.get("min_total_sub")}x
    - Minimum QIB Subscription: {params.get("min_qib_sub")}x
    - Prefer Fresh Issue over OFS: {"Yes" if params.get("prefer_fresh") else "No"}
    - Strict Financial Red-Flag Audit: {"Yes" if params.get("strict_red_flags") else "No"}
    - Extra Rules: {params.get("extra_rule") or "None"}

    SPECIAL HIGH-ACCURACY RULES:
    1. **Dual-Source Cross-Check:** Darek IPO ma `evaluation.crosscheck` check karo. Jo `status` = `"Mismatch Warning"` hoy to clearly mention karo (`ipomaster vs Groww` banne numbers) ane live subscription mate fresher/higher number use karo.
    2. **Day-Wise QIB Rule:** Jo Day 1 ke Day 2 hoy ane QIB ochu hoy to status `WAIT` rakho (hard FAIL nahi). Day 3 par weak QIB hoy to `FAIL` + Red Flag.
    3. **3-5 Day GMP Trend:** `detail_page.gmp_trend` mathi Rising / Stable / Falling trend batavo.
    4. **Financial Red Flags Detector:** Pre-IPO profit spike (window dressing), high P/E vs peers, 60%+ OFS / debt repayment, concentration / SME risk check karo.
    5. **Formatting & Truthfulness:** Romanized Gujarati ma lakho. NO HTML tags (`<br>`, `<b>`). Koypan number invent na karso.
    6. **Score Integrity:** `safe_pct` + `risk_pct` = 100 (`evaluation.safe_pct` ne baseline rakho, max +/- 10% adjust).

    RETURN STRICT JSON matching this exact schema:
    {{
      "best_ipo": {{
        "slug": "exact-slug-from-input",
        "company_name": "Company Name",
        "ipo_type": "Mainboard or SME",
        "bidding_day": "e.g. Day 3 (Closing Day)",
        "match_status": "Full Match or Partial Match",
        "matched_parameters_summary": "e.g. 3/4 Parameters Matched",
        "price_band": "e.g. ₹134 - ₹142",
        "issue_size": "e.g. ₹400 Cr (Fresh / OFS detail)",
        "dates": "e.g. 22 Dec - 24 Dec 2026",
        "live_gmp": "e.g. ₹25 (+17.6%) or Unavailable",
        "gmp_trend_direction": "Rising or Stable or Falling or Unavailable",
        "gmp_trend_detail": "e.g. ₹15 -> ₹20 -> ₹25",
        "live_subscription": "e.g. Total 13.06x (QIB 3.42x, NII 37.42x, Retail 8.12x)",
        "crosscheck_status": "Verified or Mismatch Warning or Single Source",
        "crosscheck_note": "Short note comparing ipomaster vs Groww",
        "red_flag_level": "Low or Medium or High",
        "red_flags": ["Specific red flag 1", "Red flag 2"],
        "safe_pct": 74,
        "risk_pct": 26,
        "why_best": ["Reason 1", "Reason 2", "Reason 3"],
        "key_strengths": ["Strength 1", "Strength 2"],
        "parameter_checks": [
          {{"parameter": "Min GMP", "status": "PASS or FAIL or WAIT or N/A", "detail": "Actual value vs target"}},
          {{"parameter": "Min Total Sub", "status": "PASS or FAIL or WAIT or N/A", "detail": "Actual value vs target"}},
          {{"parameter": "Min QIB Sub (Day-Aware)", "status": "PASS or FAIL or WAIT or N/A", "detail": "Actual value + day context"}},
          {{"parameter": "Fresh Issue vs OFS", "status": "PASS or FAIL or N/A", "detail": "Fresh vs OFS detail"}}
        ]
      }},
      "comparison_table": [
        {{
          "Company": "Name",
          "Type": "Mainboard/SME",
          "Day": "Day 1/2/3",
          "Price Band": "₹...",
          "Total Sub": "Xx",
          "QIB Sub": "Xx",
          "Data Check": "Verified/Mismatch/Single",
          "Live GMP": "₹... (X%)",
          "GMP Trend": "Rising/Stable/Falling",
          "Red Flags": "Low/Medium/High",
          "Params Match": "3/4",
          "Safe %": 74,
          "Risk %": 26,
          "Status": "Top Pick / Watch / Risky"
        }}
      ],
      "detailed_analysis_md": "Romanized Gujarati ma clean Markdown deep-dive: darek running IPO na Financials, P/E vs Peer valuation, Dual-Source cross-check notes, GMP trend ane Day-wise QIB context.",
      "disclaimer": "Aa khali educational study ane rule-based analysis che, koi guaranteed profit/loss ke buy/sell recommendation nathi."
    }}

    LIVE RUNNING OPEN IPOS DATA (Sources: ipomaster.net + Groww Cross-Check):
    {compact_data}
    """

# Auto-retry + Fallback models (503 high demand handle karva mate)
    candidate_models = [
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash",
        "gemini-2.5-flash-lite",
    ]
    wait_seconds = [3, 6, 10]
    response = None
    last_error = None

    for model_name in candidate_models:
        for attempt in range(3):
            try:
                print(f"   -> Gemini call ({model_name}, attempt {attempt + 1}/3)...")
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(response_mime_type="application/json"),
                )
                break
            except Exception as e:
                last_error = e
                err_str = str(e)
                # Jo model available na hoy (404) to sidho next model try karo
                if "404" in err_str or "NOT_FOUND" in err_str:
                    print(f"   -> {model_name} unavailable (404), trying next model...")
                    break
                # Jo 503 / 429 temporary overload hoy to thodi var wait kari retry karo
                if "503" in err_str or "429" in err_str or "UNAVAILABLE" in err_str:
                    delay = wait_seconds[attempt]
                    print(f"   -> {model_name} busy (503/429). {delay}s pachi retry...")
                    time.sleep(delay)
                else:
                    raise
        if response is not None:
            break

    # Jo badha Gemini models temporarily busy hoy, to crash thava na badle Live Data table batavo
    if response is None:
        fallback_table = []
        for item in enriched_ipos:
            ev = item.get("evaluation", {})
            pm = ev.get("parsed_metrics", {})
            fallback_table.append({
                "Company": item.get("slug", "").replace("-ipo", "").replace("-", " ").title(),
                "Type": ev.get("ipo_type", "-"),
                "Day": ev.get("bidding_day", {}).get("stage", "-"),
                "Total Sub": f"{pm.get('total_sub')}x" if pm.get("total_sub") is not None else "N/A",
                "QIB Sub": f"{pm.get('qib_sub')}x" if pm.get("qib_sub") is not None else "N/A",
                "Data Check": ev.get("crosscheck", {}).get("status", "-"),
                "Live GMP": f"{pm.get('gmp_pct')}%" if pm.get("gmp_pct") is not None else "N/A",
                "GMP Trend": ev.get("gmp_trend", {}).get("direction", "-"),
                "Params Match": f"{ev.get('params_passed', 0)}/{ev.get('params_total', 3)}",
                "Safe %": ev.get("safe_pct", 50),
                "Risk %": ev.get("risk_pct", 50),
                "Status": "AI Busy (Live Data Only)",
            })
        return {
            "best_ipo": None,
            "comparison_table": fallback_table,
            "detailed_analysis_md": (
                f"Gemini server par hal heavy traffic che (`{last_error}`). "
                "Upar nu comparison table live fetched data ane Python scoring par thi batavelu che — "
                "1-2 minute pachi fari run karsho to full AI audit pan aavi jashe."
            ),
            "disclaimer": "Aa khali educational study ane live data tracking mate che.",
        }

    raw_text = response.text.strip()
    raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
    raw_text = re.sub(r"\s*```$", "", raw_text)

    try:
        return json.loads(raw_text)
    except Exception as e:
        print(f"[WARN] JSON parse failed ({e}), returning fallback structure.")
        return {
            "best_ipo": None,
            "comparison_table": [],
            "detailed_analysis_md": raw_text,
            "disclaimer": "Aa khali educational study ane analysis mate che, buy/sell recommendation nathi.",
        }
    except Exception as e:
        print(f"[WARN] JSON parse failed ({e}), returning fallback structure.")
        return {
            "best_ipo": None,
            "comparison_table": [],
            "detailed_analysis_md": raw_text,
            "disclaimer": "Aa khali educational study ane analysis mate che, buy/sell recommendation nathi.",
        }


# 14. Markdown Formatter (for 7-day saved reports & CLI)
def format_markdown_report(result_data):
    lines = []
    best = result_data.get("best_ipo")
    if best:
        lines.append(f"## Top Pick (Running Open IPO): {best.get('company_name')} [{best.get('match_status')}]")
        lines.append(
            f"- **Type:** {best.get('ipo_type')} | **Bidding Day:** {best.get('bidding_day')} | "
            f"**Price Band:** {best.get('price_band')} | **Issue Size:** {best.get('issue_size')}"
        )
        lines.append(
            f"- **Live GMP:** {best.get('live_gmp')} | **GMP Trend:** {best.get('gmp_trend_direction')} ({best.get('gmp_trend_detail')})"
        )
        lines.append(f"- **Live Subscription:** {best.get('live_subscription')}")
        lines.append(f"- **Dual-Source Verification:** `{best.get('crosscheck_status')}` — {best.get('crosscheck_note')}")
        lines.append(f"- **Parameters Matched:** {best.get('matched_parameters_summary')}")
        lines.append(
            f"- **Estimated Safe Score:** {best.get('safe_pct')}% | **Risk Score:** {best.get('risk_pct')}% | "
            f"**Red Flag Level:** {best.get('red_flag_level')}"
        )
        lines.append("\n### Kem Aa IPO Bija Running IPOs Karta Saro Che:")
        for r in best.get("why_best", []):
            lines.append(f"- {r}")
        lines.append("\n### Financial & Risk Red Flags:")
        for rf in best.get("red_flags", []):
            lines.append(f"- {rf}")
        lines.append("")

    comp = result_data.get("comparison_table") or []
    if comp:
        lines.append("## Running Open IPOs Comparison Table")
        headers = list(comp[0].keys())
        lines.append("| " + " | ".join(headers) + " |")
        lines.append("| " + " | ".join(["---"] * len(headers)) + " |")
        for row in comp:
            vals = [str(row.get(h, "-")).replace("\n", " ") for h in headers]
            lines.append("| " + " | ".join(vals) + " |")
        lines.append("")

    if result_data.get("detailed_analysis_md"):
        lines.append("## Detailed Analysis, Valuation & Red-Flag Audit")
        lines.append(result_data["detailed_analysis_md"])
        lines.append("")

    if result_data.get("disclaimer"):
        lines.append(f"> **Disclaimer:** {result_data['disclaimer']}")

    return "\n".join(lines)


def run_agent(params=None, debug=False):
    if not isinstance(params, dict):
        params = {}
    active_params = {**DEFAULT_PARAMS, **params}

    print("1. ipomaster.net par thi hal na Running Open IPOs fetch thai rahya che...")
    open_slugs, sub_by_slug, gmp_by_slug = fetch_ipomaster_open_data()

    if not open_slugs:
        print("Hal ma koi Running Open IPO na malyo athva ipomaster.net fetch nathi thayu.")
        return None, None, None

    print(f"2. Total {len(open_slugs)} Running Open IPOs malya: {list(open_slugs.keys())}")
    enriched = []
    ipo_type_filter = active_params.get("ipo_type", "All (Mainboard + SME)")
    enable_crosscheck = active_params.get("enable_crosscheck", True)

    for slug in list(open_slugs.keys())[:8]:
        print(f"   -> Detail + GMP History fetch: /ipos/{slug}")
        detail = fetch_ipo_detail_page(slug)
        sub_row = sub_by_slug.get(slug)
        gmp_row = gmp_by_slug.get(slug)

        groww_sub = None
        if enable_crosscheck:
            print(f"   -> Groww Dual-Source Cross-Check: {slug}")
            groww_sub = fetch_groww_subscription(slug)

        evaluation = evaluate_ipo(slug, detail, sub_row, gmp_row, groww_sub, active_params)

        detected_type = evaluation["ipo_type"]
        if ipo_type_filter == "Mainboard Only" and detected_type != "Mainboard":
            continue
        if ipo_type_filter == "SME Only" and detected_type != "SME":
            continue

        enriched.append({
            "slug": slug,
            "live_subscription_table": sub_row,
            "live_gmp_table": gmp_row,
            "groww_crosscheck_raw": groww_sub,
            "detail_page": detail,
            "evaluation": evaluation,
        })

    if not enriched:
        print(f"Selected filter ({ipo_type_filter}) ma hal koi open IPO nathi.")
        return {"empty_filter": True, "filter_name": ipo_type_filter}, None, None

    enriched.sort(
        key=lambda x: (
            x["evaluation"]["params_passed"],
            x["evaluation"]["safe_pct"],
            x["evaluation"]["parsed_metrics"]["total_sub"] or 0,
        ),
        reverse=True,
    )

    if debug:
        print("\n=== DEBUG: CROSS-CHECK + GMP TREND + RED FLAGS ===")
        for item in enriched:
            ev = item["evaluation"]
            cc = ev["crosscheck"]
            print(
                f"{item['slug']} ({ev['ipo_type']}) | {ev['bidding_day']['stage']} | "
                f"CrossCheck: {cc['status']} ({cc['note']}) | "
                f"GMP Trend: {ev['gmp_trend']['direction']} | Safe: {ev['safe_pct']}%"
            )
        print("==================================================\n")

    print("3. Gemini AI Dual-Source Audit ane Comparison kari rahyu che...")
    result_data = analyze_with_gemini(enriched, active_params)
    markdown_report = format_markdown_report(result_data)
    saved_path = save_report(markdown_report)

    # Auto-log Top Pick to accuracy_log.csv for Listing Day Backtest
    if result_data.get("best_ipo"):
        logged_slug = log_top_pick_to_csv(result_data["best_ipo"], enriched)
        print(f"4. Top Pick Backtest Log ma save thai gayo: {logged_slug} -> {ACCURACY_LOG_FILE}")

    print(f"5. Report save thai gayi: {saved_path}")
    return result_data, markdown_report, saved_path


if __name__ == "__main__":
    debug_flag = "--debug" in sys.argv
    result_data, md_report, path = run_agent(debug=debug_flag)
    if md_report:
        print("\n" + md_report)
    else:
        print("Koi matching open IPO data na malyo.")