import os
import re
import sys
from datetime import datetime, timezone, timedelta
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

# --- Configuration ---
CHITTORGARH_URL = "https://www.chittorgarh.com/report/ipo-subscription-status-live-bidding-data-bse-nse/21/"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
QIB_THRESHOLD = float(os.environ.get("QIB_THRESHOLD", "100"))

IST = timezone(timedelta(hours=5, minutes=30))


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
            "Click": CHITTORGARH_URL,
        },
        timeout=15,
    )
    resp.raise_for_status()
    print(f"Alert sent successfully: {title}")


def parse_float(val: str) -> float:
    cleaned = re.sub(r"[^0-9.]", "", val or "")
    try:
        return float(cleaned) if cleaned else 0.0
    except ValueError:
        return 0.0


def fetch_rendered_html(url: str) -> str:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        # Wait for the JS-rendered table rows to appear
        page.wait_for_selector("table tbody tr", timeout=30000)
        html = page.content()
        browser.close()
        return html


def fetch_chittorgarh_mainboard_ipos():
    html = fetch_rendered_html(CHITTORGARH_URL)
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
                    "type": "Mainboard",
                    "close_date": close_date_str,
                    "qib": qib,
                    "total": total,
                }
            )

        if ipos:
            break

    return ipos


def normalize_date(date_str: str):
    cleaned = re.sub(r"\s+", " ", date_str.replace(",", "").strip())
    for fmt in ("%d-%b-%Y", "%d %b %Y", "%b %d %Y", "%d-%m-%Y"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def main():
    if "--test" in sys.argv:
        send_alert(
            "TEST: IPO LAST DAY QIB Alarm Working",
            "Sample Mainboard IPO closes today | QIB: 124.5x | Total: 48.2x. Tap to open live data.",
        )
        return

    today_ist = datetime.now(IST)
    today_iso = today_ist.strftime("%Y-%m-%d")

    try:
        ipos = fetch_chittorgarh_mainboard_ipos()
    except Exception as e:
        print(f"Error fetching IPO data: {e}")
        send_alert(
            "IPO Script Warning: Fetch Failed",
            f"Could not fetch live IPO data: {e}",
            priority="default",
            tags="warning",
        )
        sys.exit(1)

    print(f"[{today_ist.strftime('%Y-%m-%d %H:%M IST')}] Found {len(ipos)} Mainboard IPO entries.")

    if not ipos:
        send_alert(
            "IPO Script Warning: 0 Entries Found",
            "Live IPO table returned 0 entries. Check GitHub Actions logs.",
            priority="default",
            tags="warning",
        )
        return

    matches = []
    for ipo in ipos[:15]:
        print(f" - {ipo['name']} | Close: {ipo['close_date']} | QIB: {ipo['qib']}x | Total: {ipo['total']}x")

    for ipo in ipos:
        close_iso = normalize_date(ipo["close_date"])
        if close_iso == today_iso and ipo["qib"] >= QIB_THRESHOLD:
            matches.append(ipo)

    if matches:
        lines = [
            f"{m['name']}: QIB {m['qib']}x | Total {m['total']}x"
            for m in matches
        ]
        send_alert(
            f"IPO LAST DAY: {len(matches)} QIB >= {int(QIB_THRESHOLD)}x!",
            "\n".join(lines) + "\n\nTap to verify live status & apply before UPI cutoff.",
        )
    else:
        print(f"No Mainboard IPO closing today ({today_iso}) meets QIB >= {QIB_THRESHOLD}x.")


if __name__ == "__main__":
    main()
