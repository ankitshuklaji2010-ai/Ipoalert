import os
import re
import sys
from datetime import datetime, timezone, timedelta
import requests
from bs4 import BeautifulSoup

# --- Configuration ---
GROWW_URL = "https://groww.in/ipo/subscription"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
QIB_THRESHOLD = float(os.environ.get("QIB_THRESHOLD", "100"))
MAINBOARD_ONLY = os.environ.get("MAINBOARD_ONLY", "true").lower() == "true"

IST = timezone(timedelta(hours=5, minutes=30))


def send_alert(title: str, message: str):
    if not NTFY_TOPIC:
        print("NTFY_TOPIC is not set. Printing alert instead:\n", title, "\n", message)
        return

    resp = requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={
            "Title": title,
            "Priority": "urgent",  # Level 5: max priority / urgent pop-over
            "Tags": "rotating_light,moneybag",
            "Click": GROWW_URL,    # Tapping the alert opens Groww's live page
        },
        timeout=15,
    )
    resp.raise_for_status()
    print(f"Alert sent successfully: {title}")


def fetch_groww_ipos():
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    }
    resp = requests.get(GROWW_URL, headers=headers, timeout=20)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    text = soup.get_text(" ", strip=True)

    # Matches Groww's rendered IPO card structure:
    # "<Name> Type Mainboard Close Date 14 Dec 2026 ... QIB 13.05x ... Total 4.35x"
    pattern = re.compile(
        r"([A-Za-z0-9&\.\-\(\)\s]{3,80}?)\s+"
        r"Type\s*(Mainboard|SME)\s+"
        r"Close Date\s*(\d{1,2}\s+[A-Za-z]{3}\s+\d{4}).*?"
        r"QIB\s*([\d,\.]+)x.*?"
        r"Total\s*([\d,\.]+)x",
        re.IGNORECASE,
    )

    ipos = []
    for match in pattern.finditer(text):
        name = match.group(1).strip()
        # Clean stray prefix words like "Done" or "Allotment" from adjacent UI elements
        name = re.sub(r"^(?:Done|Open|Closed|Allotment|Subscription)\s+", "", name).strip()
        ipo_type = match.group(2).strip()
        close_date_str = match.group(3).strip()
        qib = float(match.group(4).replace(",", ""))
        total = float(match.group(5).replace(",", ""))

        ipos.append(
            {
                "name": name,
                "type": ipo_type,
                "close_date": close_date_str,
                "qib": qib,
                "total": total,
            }
        )
    return ipos


def main():
    if "--test" in sys.argv:
        send_alert(
            "TEST: IPO LAST DAY QIB Alarm Working",
            "Sample IPO closes today | QIB: 124.5x | Total: 48.2x. Tap to open Groww.",
        )
        return

    today_ist = datetime.now(IST)
    # Normalize day without leading zero (e.g., "5 Dec 2026" and "05 Dec 2026" both match)
    today_normalized = f"{today_ist.day} {today_ist.strftime('%b %Y')}"

    ipos = fetch_groww_ipos()
    print(f"[{today_ist.strftime('%Y-%m-%d %H:%M IST')}] Found {len(ipos)} IPO entries.")

    matches = []
    for ipo in ipos:
        print(f" - {ipo['name']} ({ipo['type']}) | Close: {ipo['close_date']} | QIB: {ipo['qib']}x")

        if MAINBOARD_ONLY and ipo["type"].lower() != "mainboard":
            continue

        try:
            parsed_date = datetime.strptime(ipo["close_date"], "%d %b %Y")
            close_normalized = f"{parsed_date.day} {parsed_date.strftime('%b %Y')}"
        except ValueError:
            continue

        if close_normalized == today_normalized and ipo["qib"] >= QIB_THRESHOLD:
            matches.append(ipo)

    if matches:
        lines = [
            f"{m['name']} ({m['type']}): QIB {m['qib']}x | Total {m['total']}x"
            for m in matches
        ]
        send_alert(
            f"IPO LAST DAY: {len(matches)} QIB >= {int(QIB_THRESHOLD)}x!",
            "\n".join(lines) + "\n\nTap to verify GMP & apply before UPI cutoff.",
        )
    else:
        print("No IPO closing today meets the QIB threshold.")


if __name__ == "__main__":
    main()
