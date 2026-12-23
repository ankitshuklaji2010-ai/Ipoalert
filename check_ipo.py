import os
import re
import sys
from difflib import SequenceMatcher
from datetime import datetime, timezone, timedelta
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

# --- Configuration ---
CHITTORGARH_URL = "https://www.chittorgarh.com/report/ipo-subscription-status-live-bidding-data-bse-nse/21/"
IPOMARKET_GMP_URL = "https://www.ipomarket.in/gmp"
IPO360_GMP_URL = "https://www.ipo360.in/gmp"
IPO4U_GMP_URL = "https://www.ipo4u.in/ipo-grey-market"
GROWW_IPO_URL = "https://groww.in/ipo"

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
QIB_THRESHOLD = float(os.environ.get("QIB_THRESHOLD", "60"))
TOTAL_SUB_THRESHOLD = float(os.environ.get("TOTAL_SUB_THRESHOLD", "50"))

IST = timezone(timedelta(hours=5, minutes=30))
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def send_alert(
    title: str,
    message: str,
    click_url: str = GROWW_IPO_URL,
    priority: str = "urgent",
    tags: str = "rotating_light,moneybag",
):
    if not NTFY_TOPIC:
        print("NTFY_TOPIC is not set. Printing alert instead:\n", title, "\n", message)
        return

    resp = requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={
            "Title": title,
            "Priority": priority,
            "Tags": tags,
            "Actions": f"view, Open Groww IPO, {click_url}",
        },
        timeout=15,
    )
    resp.raise_for_status()
    print(f"Alert sent successfully ({priority}): {title}")


def parse_float(val) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = re.sub(r"[^0-9.-]", "", str(val or ""))
    try:
        return float(cleaned) if cleaned and cleaned not in ("-", ".") else 0.0
    except ValueError:
        return 0.0


def parse_gmp_percent(val: str):
    """Extract percentage from strings like '+10.56%', '₹12 8.45%', or '₹52 (40.94%)'."""
    if not val:
        return None
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", val)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def clean_company_name(name: str) -> str:
    """Normalize company names so Chittorgarh and GMP source names match reliably."""
    s = name.lower()
    s = re.sub(r"ipol@.*$", "", s)
    s = re.sub(r"\bipo(?:ct|o|c|u|l)?\b", "", s)
    s = re.sub(
        r"\b(bse|nse|sme|mb|open|closed|upcoming|gmp|trend|full|details|limited|ltd|india|industries|technologies|tech|private|pvt|o|c|u|ct)\b",
        "",
        s,
    )
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def match_gmp_percent(company_name: str, gmp_map: dict):
    if not gmp_map:
        return None

    target = clean_company_name(company_name)
    if not target:
        return None

    if target in gmp_map:
        return gmp_map[target]

    target_tokens = set(target.split())
    best_score = 0.0
    best_val = None

    for g_name, g_pct in gmp_map.items():
        if not g_name:
            continue
        if target in g_name or g_name in target:
            score = 0.95
        else:
            seq_score = SequenceMatcher(None, target, g_name).ratio()
            g_tokens = set(g_name.split())
            overlap = len(target_tokens & g_tokens) / max(len(target_tokens), 1)
            score = max(seq_score, overlap * 0.9)

        if score > best_score:
            best_score = score
            best_val = g_pct

    return best_val if best_score >= 0.65 else None


def normalize_date(date_str: str):
    cleaned = re.sub(r"\s+", " ", (date_str or "").replace(",", "").strip())
    for fmt in ("%d-%b-%Y", "%d %b %Y", "%b %d %Y", "%d-%m-%Y", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def fetch_page_html(context, url: str, wait_selector: str = "table tbody tr", timeout: int = 45000) -> str:
    """Open a fresh browser tab for each URL so a failed navigation never interrupts another site."""
    page = context.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        page.wait_for_selector(wait_selector, timeout=30000)
        return page.content()
    finally:
        page.close()


def parse_chittorgarh_html(html: str):
    soup = BeautifulSoup(html, "html.parser")
    ipos = []

    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if len(rows) < 2:
            continue

        header_cells = [c.get_text(" ", strip=True).lower() for c in rows[0].find_all(["th", "td"])]
        col_map = {}
        for idx, h in enumerate(header_cells):
            if "company" in h and "company" not in col_map:
                col_map["company"] = idx
            elif ("closing date" in h or "close date" in h) and "close_date" not in col_map:
                col_map["close_date"] = idx
            elif "qib" in h and "qib" not in col_map:
                col_map["qib"] = idx
            elif "total" in h and "amount" not in h and "total" not in col_map:
                col_map["total"] = idx

        if not {"company", "close_date", "qib"}.issubset(col_map.keys()):
            continue

        for row in rows[1:]:
            cells = [c.get_text(" ", strip=True) for c in row.find_all("td")]
            if len(cells) <= max(col_map.values()):
                continue

            name = cells[col_map["company"]].strip()
            close_date_str = cells[col_map["close_date"]].strip()
            qib = parse_float(cells[col_map["qib"]])
            total = parse_float(cells[col_map["total"]]) if "total" in col_map else 0.0

            if not name or not close_date_str:
                continue

            ipos.append(
                {
                    "name": name,
                    "close_date": close_date_str,
                    "qib": qib,
                    "total": total,
                    "gmp_pct": None,
                }
            )

        if ipos:
            break

    return ipos


def parse_ipomarket_gmp_html(html: str) -> dict:
    """Primary GMP parser for ipomarket.in/gmp (first table with GMP % is Mainboard IPOs)."""
    soup = BeautifulSoup(html, "html.parser")
    gmp_map = {}

    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if len(rows) < 2:
            continue

        header_cells = [c.get_text(" ", strip=True).lower() for c in rows[0].find_all(["th", "td"])]
        name_idx = None
        gmp_pct_idx = None
        for idx, h in enumerate(header_cells):
            if ("company" in h or "ipo" in h or "name" in h) and name_idx is None:
                name_idx = idx
            elif "gmp %" in h and gmp_pct_idx is None:
                gmp_pct_idx = idx

        if name_idx is None or gmp_pct_idx is None:
            continue

        for row in rows[1:]:
            cells = [c.get_text(" ", strip=True) for c in row.find_all("td")]
            if len(cells) <= max(name_idx, gmp_pct_idx):
                continue

            row_text_lower = " ".join(cells).lower()
            if re.search(r"\bsme\b", row_text_lower):
                continue

            raw_name = cells[name_idx]
            gmp_pct = parse_gmp_percent(cells[gmp_pct_idx])
            norm_name = clean_company_name(raw_name)
            if norm_name and gmp_pct is not None:
                gmp_map[norm_name] = gmp_pct

        # First matching table on ipomarket.in/gmp is Mainboard IPOs; stop before SME table
        if gmp_map:
            break

    return gmp_map


def parse_ipo360_gmp_html(html: str) -> dict:
    """Secondary GMP parser for ipo360.in/gmp."""
    soup = BeautifulSoup(html, "html.parser")
    gmp_map = {}

    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if len(rows) < 2:
            continue

        header_cells = [c.get_text(" ", strip=True).lower() for c in rows[0].find_all(["th", "td"])]
        name_idx = None
        gmp_idx = None
        for idx, h in enumerate(header_cells):
            if ("company" in h or "ipo" in h or "name" in h) and name_idx is None:
                name_idx = idx
            elif "gmp" in h and "est" not in h and gmp_idx is None:
                gmp_idx = idx

        if name_idx is None or gmp_idx is None:
            continue

        for row in rows[1:]:
            cells = [c.get_text(" ", strip=True) for c in row.find_all("td")]
            if len(cells) <= max(name_idx, gmp_idx):
                continue

            row_text_lower = " ".join(cells).lower()
            if re.search(r"\bsme\b", row_text_lower):
                continue

            raw_name = cells[name_idx]
            gmp_pct = parse_gmp_percent(cells[gmp_idx])
            if gmp_pct is None:
                for c in cells:
                    gmp_pct = parse_gmp_percent(c)
                    if gmp_pct is not None:
                        break

            norm_name = clean_company_name(raw_name)
            if norm_name and gmp_pct is not None:
                gmp_map[norm_name] = gmp_pct

        if gmp_map:
            break

    return gmp_map


def parse_ipo4u_gmp_html(html: str) -> dict:
    """Third fallback GMP parser for ipo4u.in/ipo-grey-market."""
    soup = BeautifulSoup(html, "html.parser")
    gmp_map = {}

    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if len(rows) < 2:
            continue

        for row in rows[1:]:
            cells = [c.get_text(" ", strip=True) for c in row.find_all("td")]
            if len(cells) < 2:
                continue

            row_text = " ".join(cells)
            if re.search(r"\bsme\b", row_text, re.IGNORECASE):
                continue

            raw_name = cells[0]
            gmp_pct = parse_gmp_percent(row_text)

            if gmp_pct is None:
                gmp_rs_match = re.search(r"₹\s*([+-]?\d+(?:\.\d+)?)", cells[1])
                price_matches = re.findall(r"₹\s*(\d+(?:\.\d+)?)", " ".join(cells[2:]))
                if gmp_rs_match and price_matches:
                    gmp_rs = float(gmp_rs_match.group(1))
                    upper_price = max(float(p) for p in price_matches)
                    if upper_price > 0:
                        gmp_pct = round((gmp_rs / upper_price) * 100.0, 2)

            norm_name = clean_company_name(raw_name)
            if norm_name and gmp_pct is not None:
                gmp_map[norm_name] = gmp_pct

        if gmp_map:
            break

    return gmp_map


def fetch_all_ipo_data():
    """Fetch live BSE+NSE subscription from Chittorgarh and GMP % from IPOMarket/IPO360/IPO4U."""
    gmp_source = "None"
    gmp_map = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=USER_AGENT)

        # 1. Fetch Chittorgarh Live BSE+NSE Mainboard Subscription
        chittorgarh_html = fetch_page_html(context, CHITTORGARH_URL)
        ipos = parse_chittorgarh_html(chittorgarh_html)

        # 2. Fetch Live GMP % from available sources (display only; does not block alerts)
        gmp_sources = [
            ("IPOMarket", IPOMARKET_GMP_URL, parse_ipomarket_gmp_html),
            ("IPO360", IPO360_GMP_URL, parse_ipo360_gmp_html),
            ("IPO4U", IPO4U_GMP_URL, parse_ipo4u_gmp_html),
        ]

        for source_name, url, parser_fn in gmp_sources:
            try:
                html = fetch_page_html(context, url)
                parsed = parser_fn(html)
                if parsed:
                    gmp_map = parsed
                    gmp_source = source_name
                    print(f"Fetched GMP data for {len(gmp_map)} Mainboard IPOs from {source_name}.")
                    break
            except Exception as e:
                print(f"Warning: Could not fetch GMP data from {source_name}: {e}")

        browser.close()

    for ipo in ipos:
        ipo["gmp_pct"] = match_gmp_percent(ipo["name"], gmp_map)

    return ipos, gmp_source


def meets_thresholds(ipo) -> bool:
    """Alert condition checks subscription ratios only (QIB and Total)."""
    return ipo["qib"] > QIB_THRESHOLD and ipo["total"] > TOTAL_SUB_THRESHOLD


def format_notification_table(closing_ipos) -> str:
    """Build a compact mobile table of all IPOs closing today (with GMP % for info)."""
    lines = ["IPO | QIB | Total | GMP", "-----------------------------"]
    for ipo in closing_ipos:
        short_name = ipo["name"][:22]
        flag = "✅ " if meets_thresholds(ipo) else ""
        gmp_str = f"{ipo['gmp_pct']:+.1f}%" if ipo["gmp_pct"] is not None else "N/A"
        lines.append(f"{flag}{short_name} | {ipo['qib']:.1f}x | {ipo['total']:.1f}x | {gmp_str}")
    lines.append("")
    lines.append(f"Rule: QIB>{QIB_THRESHOLD:g}x, Total>{TOTAL_SUB_THRESHOLD:g}x (GMP info only)")
    lines.append("Tap notification to silence; use button to open Groww.")
    return "\n".join(lines)


def print_summary_table(ipos, today_iso: str, gmp_source: str):
    print(f"Data Source: Chittorgarh (Live BSE+NSE) + {gmp_source} (GMP %)")
    header = f"{'Company':<34} | {'Close Date':<11} | {'QIB':>8} | {'Total':>8} | {'GMP %':>8} | {'Status'}"
    sep = "-" * len(header)
    print("\n" + sep)
    print(header)
    print(sep)

    for ipo in ipos[:20]:
        name = ipo["name"][:33]
        qib_str = f"{ipo['qib']:.2f}x"
        total_str = f"{ipo['total']:.2f}x"
        gmp_str = f"{ipo['gmp_pct']:+.2f}%" if ipo["gmp_pct"] is not None else "N/A"

        close_iso = normalize_date(ipo["close_date"])
        is_today = close_iso == today_iso
        if is_today and meets_thresholds(ipo):
            status = "ALERT!"
        elif is_today:
            status = "CLOSING TODAY"
        else:
            status = "-"

        print(f"{name:<34} | {ipo['close_date']:<11} | {qib_str:>8} | {total_str:>8} | {gmp_str:>8} | {status}")

    print(sep + "\n")


def main():
    if "--test" in sys.argv:
        sample_ipos = [
            {"name": "Sample Alpha Tech Ltd", "qib": 74.5, "total": 58.2, "gmp_pct": 14.5},
            {"name": "Sample Beta Infra Ltd", "qib": 18.4, "total": 12.1, "gmp_pct": None},
        ]
        send_alert(
            "TEST: IPO LAST DAY (1 Match / 2 Closing)",
            format_notification_table(sample_ipos),
            click_url=GROWW_IPO_URL,
            priority="urgent",
        )
        return

    today_ist = datetime.now(IST)
    today_iso = today_ist.strftime("%Y-%m-%d")

    print(
        f"[{today_ist.strftime('%Y-%m-%d %H:%M IST')}] Active Alert Rule -> "
        f"QIB > {QIB_THRESHOLD:g}x & Total > {TOTAL_SUB_THRESHOLD:g}x (GMP % displayed for reference)"
    )

    try:
        ipos, gmp_source = fetch_all_ipo_data()
    except Exception as e:
        print(f"Error fetching IPO data: {e}")
        send_alert(
            "IPO Script Warning: Fetch Failed",
            f"Could not fetch live IPO data: {e}",
            click_url=CHITTORGARH_URL,
            priority="default",
            tags="warning",
        )
        sys.exit(1)

    print(f"Found {len(ipos)} Mainboard IPO entries.")

    if not ipos:
        send_alert(
            "IPO Script Warning: 0 Entries Found",
            "Live IPO table returned 0 entries. Check GitHub Actions logs.",
            click_url=CHITTORGARH_URL,
            priority="default",
            tags="warning",
        )
        return

    print_summary_table(ipos, today_iso, gmp_source)

    closing_today = [ipo for ipo in ipos if normalize_date(ipo["close_date"]) == today_iso]
    matches = [ipo for ipo in closing_today if meets_thresholds(ipo)]

    if not closing_today:
        print(f"No Mainboard IPOs closing today ({today_iso}). No notification sent.")
        return

    table_msg = format_notification_table(closing_today)

    if matches:
        send_alert(
            f"IPO LAST DAY: {len(matches)} Match! ({len(closing_today)} Closing)",
            table_msg,
            click_url=GROWW_IPO_URL,
            priority="urgent",
            tags="rotating_light,moneybag",
        )
    else:
        send_alert(
            f"IPO Closing Today ({len(closing_today)}) - No Threshold Match",
            table_msg,
            click_url=GROWW_IPO_URL,
            priority="default",
            tags="bar_chart",
        )


if __name__ == "__main__":
    main()
