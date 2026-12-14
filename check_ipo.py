import os
import re
import sys
from difflib import SequenceMatcher
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

# --- Configuration ---
GROWW_MAINBOARD_URL = "https://groww.in/ipo/mainboard"
INVESTORGAIN_GMP_URL = "https://www.investorgain.com/report/ipo-gmp-live/331/"

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
QIB_THRESHOLD = float(os.environ.get("QIB_THRESHOLD", "60"))
TOTAL_SUB_THRESHOLD = float(os.environ.get("TOTAL_SUB_THRESHOLD", "50"))
GMP_THRESHOLD = float(os.environ.get("GMP_THRESHOLD", "10"))

IST = timezone(timedelta(hours=5, minutes=30))
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def send_alert(title: str, message: str, priority: str = "urgent", tags: str = "rotating_light,moneybag"):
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
            "Click": GROWW_MAINBOARD_URL,
        },
        timeout=15,
    )
    resp.raise_for_status()
    print(f"Alert sent successfully: {title}")


def parse_float(val: str) -> float:
    cleaned = re.sub(r"[^0-9.-]", "", val or "")
    try:
        return float(cleaned) if cleaned and cleaned not in ("-", ".") else 0.0
    except ValueError:
        return 0.0


def parse_gmp_percent(val: str):
    """Extract percentage from strings like '₹52 (40.94%)' or '+22.99%'."""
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
    """Normalize company names so Groww and InvestorGain names match reliably."""
    s = name.lower()
    s = re.sub(r"ipol@.*$", "", s)
    s = re.sub(r"\bipo(?:ct|o|c|u|l)?\b", "", s)
    s = re.sub(r"\b(bse|nse|sme|limited|ltd|india|industries|technologies|tech|private|pvt)\b", "", s)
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
    """Handles formats like '15 Dec 2026', '15-Dec-2026', 'Dec 15, 2026'."""
    cleaned = re.sub(r"\s+", " ", (date_str or "").replace(",", "").strip())
    for fmt in ("%d %b %Y", "%d-%b-%Y", "%b %d %Y", "%d-%m-%Y"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def parse_groww_mainboard_open_ipos(html: str):
    """Extract Open Mainboard IPOs (name, close date, overall sub, detail URL) from groww.in/ipo/mainboard."""
    soup = BeautifulSoup(html, "html.parser")
    ipos = []
    seen_urls = set()

    # Groww renders each open IPO card/row with a link to /ipo/<slug>
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if not re.match(r"^/ipo/[a-z0-9-]+$", href):
            continue
        if href in ("/ipo/mainboard", "/ipo/sme", "/ipo/upcoming", "/ipo/subscription", "/ipo/allotment"):
            continue

        full_url = urljoin("https://groww.in", href)
        if full_url in seen_urls:
            continue

        # Walk up to find the card/row container holding Close Date & Overall Subscription
        container = a
        text = ""
        for _ in range(5):
            if container is None:
                break
            t = container.get_text(" ", strip=True)
            if "Close Date" in t and "Open Date" in t:
                text = t
                break
            container = container.parent

        if not text:
            continue

        # Skip Closed IPOs (they contain "Listing Date" or "Allotment Date")
        if "Listing Date" in text or "Allotment Date" in text:
            continue

        # Extract company name (text before "Type" or "Mainboard" or "Open Date")
        name_match = re.split(r"\b(?:Type|Mainboard|Open Date)\b", text, maxsplit=1)
        name = name_match[0].strip() if name_match else a.get_text(" ", strip=True)

        close_match = re.search(r"Close Date\s*(\d{1,2}\s+[A-Za-z]{3}\s+\d{4})", text)
        close_date = close_match.group(1).strip() if close_match else ""

        sub_match = re.search(r"Overall Subscription\s*([0-9.]+)\s*x", text, re.IGNORECASE)
        total_sub = float(sub_match.group(1)) if sub_match else 0.0

        if not name or not close_date:
            continue

        seen_urls.add(full_url)
        ipos.append(
            {
                "name": name,
                "close_date": close_date,
                "qib": 0.0,
                "total": total_sub,
                "gmp_pct": None,
                "url": full_url,
            }
        )

    return ipos


def parse_groww_ipo_detail_subscription(html: str):
    """Extract QIB and Total subscription from an individual Groww IPO page."""
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)

    qib = None
    total = None

    # Groww displays: "Qualified Institutional Buyers 22.02x" or "QIB 22.02x"
    qib_match = re.search(
        r"(?:Qualified Institutional Buyers|QIB)\s*[:\-]?\s*([0-9.,]+)\s*x",
        text,
        re.IGNORECASE,
    )
    if qib_match:
        qib = parse_float(qib_match.group(1))

    total_match = re.search(
        r"\bTotal\s*[:\-]?\s*([0-9.,]+)\s*x",
        text,
        re.IGNORECASE,
    )
    if total_match:
        total = parse_float(total_match.group(1))

    return qib, total


def parse_investorgain_gmp_html(html: str) -> dict:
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
            if ("name" in h or "ipo" in h or "company" in h) and name_idx is None:
                name_idx = idx
            elif "gmp" in h and "date" not in h and gmp_idx is None:
                gmp_idx = idx

        if name_idx is None or gmp_idx is None:
            continue

        for row in rows[1:]:
            cells = [c.get_text(" ", strip=True) for c in row.find_all("td")]
            if len(cells) <= max(name_idx, gmp_idx):
                continue

            raw_name = cells[name_idx]
            raw_gmp = cells[gmp_idx]

            if "sme" in raw_name.lower():
                continue

            gmp_pct = parse_gmp_percent(raw_gmp)
            norm_name = clean_company_name(raw_name)
            if norm_name and gmp_pct is not None:
                gmp_map[norm_name] = gmp_pct

        if gmp_map:
            break

    return gmp_map


def fetch_all_ipo_data():
    """Fetch Open Mainboard IPOs & QIB/Total from Groww, and GMP % from InvestorGain."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=USER_AGENT)
        page = context.new_page()

        # 1. Fetch Groww Mainboard Open IPOs
        page.goto(GROWW_MAINBOARD_URL, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(4000)
        mainboard_html = page.content()
        ipos = parse_groww_mainboard_open_ipos(mainboard_html)

        # 2. Visit each Open IPO's Groww detail page to get live QIB & Total
        for ipo in ipos:
            try:
                page.goto(ipo["url"], wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2500)
                qib, total = parse_groww_ipo_detail_subscription(page.content())
                if qib is not None:
                    ipo["qib"] = qib
                if total is not None and total > 0:
                    ipo["total"] = total
            except Exception as e:
                print(f"Warning: Could not fetch Groww detail for {ipo['name']}: {e}")

        # 3. Fetch InvestorGain Live GMP %
        gmp_map = {}
        try:
            page.goto(INVESTORGAIN_GMP_URL, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_selector("table tbody tr", timeout=30000)
            gmp_html = page.content()
            gmp_map = parse_investorgain_gmp_html(gmp_html)
            print(f"Fetched GMP data for {len(gmp_map)} Mainboard IPOs from InvestorGain.")
        except Exception as e:
            print(f"Warning: Could not fetch GMP data from InvestorGain: {e}")

        browser.close()

    for ipo in ipos:
        ipo["gmp_pct"] = match_gmp_percent(ipo["name"], gmp_map)

    return ipos


def print_summary_table(ipos, today_iso: str):
    header = f"{'Company (Groww)':<34} | {'Close Date':<11} | {'QIB':>8} | {'Total':>8} | {'GMP %':>8} | {'Status'}"
    sep = "-" * len(header)
    print("\n" + sep)
    print(header)
    print(sep)

    for ipo in ipos:
        name = ipo["name"][:33]
        qib_str = f"{ipo['qib']:.2f}x"
        total_str = f"{ipo['total']:.2f}x"
        gmp_str = f"{ipo['gmp_pct']:.2f}%" if ipo["gmp_pct"] is not None else "N/A"

        close_iso = normalize_date(ipo["close_date"])
        is_today = close_iso == today_iso
        meets_all = (
            is_today
            and ipo["qib"] > QIB_THRESHOLD
            and ipo["total"] > TOTAL_SUB_THRESHOLD
            and (ipo["gmp_pct"] is not None and ipo["gmp_pct"] > GMP_THRESHOLD)
        )

        if meets_all:
            status = "ALERT!"
        elif is_today:
            status = "CLOSING TODAY"
        else:
            status = "-"

        print(f"{name:<34} | {ipo['close_date']:<11} | {qib_str:>8} | {total_str:>8} | {gmp_str:>8} | {status}")

    print(sep + "\n")


def main():
    if "--test" in sys.argv:
        send_alert(
            "TEST: Groww IPO LAST DAY Alert Working",
            (
                f"Sample Mainboard IPO closes today\n"
                f"QIB: 74.5x (>{QIB_THRESHOLD:g}x) | Total: 58.2x (>{TOTAL_SUB_THRESHOLD:g}x) | GMP: 22.5% (>{GMP_THRESHOLD:g}%)"
            ),
        )
        return

    today_ist = datetime.now(IST)
    today_iso = today_ist.strftime("%Y-%m-%d")

    print(
        f"[{today_ist.strftime('%Y-%m-%d %H:%M IST')}] Active Thresholds -> "
        f"QIB > {QIB_THRESHOLD:g}x | Total > {TOTAL_SUB_THRESHOLD:g}x | GMP > {GMP_THRESHOLD:g}%"
    )

    try:
        ipos = fetch_all_ipo_data()
    except Exception as e:
        print(f"Error fetching Groww IPO data: {e}")
        send_alert(
            "IPO Script Warning: Groww Fetch Failed",
            f"Could not fetch live IPO data from Groww: {e}",
            priority="default",
            tags="warning",
        )
        sys.exit(1)

    print(f"Found {len(ipos)} Open Mainboard IPO entries on Groww.")

    if not ipos:
        print("No Open Mainboard IPOs found on Groww right now.")
        return

    print_summary_table(ipos, today_iso)

    matches = []
    for ipo in ipos:
        close_iso = normalize_date(ipo["close_date"])
        if (
            close_iso == today_iso
            and ipo["qib"] > QIB_THRESHOLD
            and ipo["total"] > TOTAL_SUB_THRESHOLD
            and ipo["gmp_pct"] is not None
            and ipo["gmp_pct"] > GMP_THRESHOLD
        ):
            matches.append(ipo)

    if matches:
        lines = [
            f"{m['name']}: QIB {m['qib']:.2f}x | Total {m['total']:.2f}x | GMP {m['gmp_pct']:.2f}%"
            for m in matches
        ]
        send_alert(
            f"IPO LAST DAY (Groww): {len(matches)} Match All 3 Conditions!",
            "\n".join(lines) + "\n\nTap to verify live status & apply before UPI cutoff.",
        )
    else:
        print(
            f"No Mainboard IPO closing today ({today_iso}) matches all 3 conditions "
            f"(QIB > {QIB_THRESHOLD:g}x, Total > {TOTAL_SUB_THRESHOLD:g}x, GMP > {GMP_THRESHOLD:g}%)."
        )


if __name__ == "__main__":
    main()
