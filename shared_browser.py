"""
SHARED BROWSER — Common browser utilities used by all skills
==============================================================
Login, cookie handling, calendar navigation — functions that
every vabali skill needs. Written once, imported everywhere.
"""

import os
import re
import time

from dotenv import load_dotenv
load_dotenv()

VABALI_EMAIL = os.environ.get("VABALI_EMAIL")
VABALI_PASSWORD = os.environ.get("VABALI_PASSWORD")
BASE_URL = "https://www.vabali.de/berlin/reservierung/"
MY_BOOKINGS_URL = "https://www.vabali.de/berlin/reservierung/#!userTermine"
BOOKING_URL = "https://www.vabali.de/berlin/reservierung/#!selectTicketingTermin"

# Month names in multiple languages — calendar may show EN, DE, or RU
MONTH_NAMES_TO_NUM = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
    "januar": 1, "februar": 2, "märz": 3, "mai": 5,
    "juni": 6, "juli": 7, "oktober": 10, "dezember": 12,
    "январь": 1, "февраль": 2, "март": 3, "апрель": 4,
    "май": 5, "июнь": 6, "июль": 7, "август": 8,
    "сентябрь": 9, "октябрь": 10, "ноябрь": 11, "декабрь": 12,
}


def dismiss_cookies(page):
    """Click 'ABLEHNEN' on the cookie popup."""
    try:
        page.locator("text=/ABLEHNEN/i").first.click()
        time.sleep(1)
    except Exception:
        pass


def login(page):
    """Log into vabali.de. Returns True on success."""
    page.goto(BASE_URL)
    time.sleep(3)
    dismiss_cookies(page)

    try:
        page.locator("text=/^Login$/i").first.click()
        time.sleep(2)
    except Exception:
        pass

    try:
        login_section = page.locator("fieldset:has(legend:text('LOGIN'))")
        login_section.locator("input").first.fill(VABALI_EMAIL)
        login_section.locator('input[type="password"]').first.fill(VABALI_PASSWORD)
        page.locator(
            'button[type="submit"], input[type="submit"], '
            'button:has-text("Login"), button:has-text("Anmelden"), '
            'button:has-text("Einloggen"), a:has-text("Anmelden")'
        ).first.click()
        time.sleep(3)
        page_text = page.inner_text("body")
        return "Ausloggen" in page_text or "Aktuelle Buchungen" in page_text
    except Exception as e:
        print(f"Login error: {e}")
        return False


def parse_calendar_month(page):
    """Read current month/year from calendar. Returns (month_num, year) or (None, None)."""
    try:
        calendar_text = page.inner_text("body").lower()
        for month_name, month_num in MONTH_NAMES_TO_NUM.items():
            pattern = month_name + r"\s*(\d{4})"
            match = re.search(pattern, calendar_text)
            if match:
                return month_num, int(match.group(1))
        return None, None
    except Exception:
        return None, None


def navigate_calendar_to_month(page, target_month, target_year):
    """Navigate jQuery UI datepicker to target month. Returns True if successful."""
    for attempt in range(12):
        current_month, current_year = parse_calendar_month(page)
        if current_month is None:
            time.sleep(1)
            continue
        if current_month == target_month and current_year == target_year:
            return True
        current_total = current_year * 12 + current_month
        target_total = target_year * 12 + target_month
        try:
            if target_total > current_total:
                page.locator("a.ui-datepicker-next").click()
            else:
                page.locator("a.ui-datepicker-prev").click()
            time.sleep(1)
        except Exception:
            time.sleep(1)
    return False


def click_calendar_day(page, day):
    """Click a day in the datepicker calendar. Returns True if successful."""
    try:
        calendar = page.locator(".ui-datepicker-calendar").first
        if calendar.count() > 0:
            calendar.get_by_text(str(day), exact=True).first.click()
        else:
            page.evaluate(f"""
                const cells = document.querySelectorAll('td');
                for (const cell of cells) {{
                    if (cell.textContent.trim() === '{day}' && 
                        cell.offsetParent !== null &&
                        !cell.classList.contains('ui-state-disabled')) {{
                        cell.click();
                        break;
                    }}
                }}
            """)
        time.sleep(2)
        return True
    except Exception as e:
        print(f"Could not click day {day}: {e}")
        return False


def get_available_time_slots(page):
    """
    Read all available time slots from the page.
    
    Time slots are <li class="zeit" id="Z08:00" role="button"> elements
    inside a <ul class="stepContent"> within div#uhrzeiten or div#uhrzeiten2.
    Each contains a <span>08:00 Uhr</span>.
    """
    slots = page.evaluate("""
        () => {
            const results = [];
            // Find all li.zeit elements — these are the clickable time slot buttons
            const items = document.querySelectorAll('li.zeit');
            for (const item of items) {
                // Only include visible ones
                if (item.offsetParent !== null) {
                    // The id is like "Z08:00" — extract the time
                    const id = item.id;
                    if (id && id.startsWith('Z')) {
                        results.push(id.substring(1));  // "Z08:00" → "08:00"
                    }
                }
            }
            return results;
        }
    """)
    return slots


def fetch_bookings(page):
    """Navigate to Aktuelle Buchungen and parse all bookings."""
    try:
        page.locator("text=/Aktuelle Buchungen/").first.click()
        time.sleep(2)
    except Exception:
        page.goto(MY_BOOKINGS_URL)
        time.sleep(3)

    page_text = page.inner_text("body")
    matches = re.findall(r"am (\d{2}\.\d{2}\.\d{4}) von (\d{2}:\d{2})", page_text)
    bookings = []
    for i, (date_str, time_str) in enumerate(matches):
        bookings.append({
            "date_str": date_str, "time_str": time_str,
            "full_text": f"{date_str} at {time_str}", "index": i,
        })
    return bookings
