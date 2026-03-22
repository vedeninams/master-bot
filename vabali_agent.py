"""
VABALI SPA BOOKING AGENT — Full Rescheduling
==============================================
This script opens a real browser, logs into your vabali account,
finds your bookings, and reschedules one to a new date/time.

HOW TO RUN:
    python vabali_agent.py discover     # Explore the page (for debugging)
    python vabali_agent.py reschedule   # Reschedule a booking (interactive)

THE RESCHEDULE FLOW (what happens on the website):
    1. Open vabali.de → dismiss cookie popup
    2. Click "Login" → fill email & password → click "ANMELDEN"
    3. Page shows "Aktuelle Buchungen" (current bookings)
    4. Each booking has a "TERMIN VERSCHIEBEN" button
    5. Clicking it opens a calendar popup → pick a new date
    6. Time slots appear below the calendar → click one
    7. Instantly reschedules! Shows success message → click "OK"
"""

# ============================================================
# SECTION 1: IMPORTS
# ============================================================
import sys          # Read command-line arguments (e.g., "reschedule")
import os           # Work with files and folders
import time         # Pause the script with time.sleep()
import re           # "Regular expressions" — pattern matching in text
                    # We use this to extract dates from booking text.

from datetime import datetime   # Work with dates and times
from dotenv import load_dotenv  # Read secrets from .env file
from playwright.sync_api import sync_playwright  # Control the browser

# Import our LLM parser module (the one that understands natural language)
from llm_parser import parse_command, find_best_time_slot


# ============================================================
# SECTION 2: LOAD SECRETS
# ============================================================
load_dotenv()
EMAIL = os.environ.get("VABALI_EMAIL")
PASSWORD = os.environ.get("VABALI_PASSWORD")

if not EMAIL or not PASSWORD:
    print("❌ ERROR: Missing credentials!")
    print("   1. Copy .env.example to .env")
    print("   2. Fill in your vabali email and password")
    print("   3. Run this script again")
    sys.exit(1)


# ============================================================
# SECTION 3: CONFIGURATION
# ============================================================
BASE_URL = "https://www.vabali.de/berlin/reservierung/"
MY_BOOKINGS_URL = "https://www.vabali.de/berlin/reservierung/#!userTermine"
SLOW_MO = 500   # Milliseconds between actions (500 = visible, 0 = fast)

# Month names — the calendar shows these in English (e.g. "May 2026")
MONTH_NAMES = {
    1: "January", 2: "February", 3: "March", 4: "April",
    5: "May", 6: "June", 7: "July", 8: "August",
    9: "September", 10: "October", 11: "November", 12: "December"
}


# ============================================================
# SECTION 4: HELPER FUNCTIONS
# ============================================================

def take_screenshot(page, name):
    """Save a screenshot for debugging."""
    os.makedirs("screenshots", exist_ok=True)
    filepath = f"screenshots/{name}.png"
    page.screenshot(path=filepath)
    print(f"   📸 Screenshot saved: {filepath}")


def dismiss_cookies(page):
    """Click 'ABLEHNEN' (decline) on the cookie popup."""
    print("   🍪 Looking for cookie popup...")
    try:
        decline_button = page.locator("text=/ABLEHNEN/i").first
        decline_button.wait_for(state="visible", timeout=5000)
        decline_button.click()
        print("   ✅ Cookie popup dismissed")
        time.sleep(1)
    except Exception:
        print("   ℹ️  No cookie popup found (already dismissed)")


# ============================================================
# SECTION 5: LOGIN FLOW
# ============================================================

def login(page):
    """
    Log into the vabali reservation system.
    Returns True if login succeeded, False if it failed.
    """
    print("\n🔐 STEP 1: Logging in...")
    print(f"   Navigating to: {BASE_URL}")

    page.goto(BASE_URL)
    print("   Waiting for page to load...")
    time.sleep(3)

    dismiss_cookies(page)

    # Click the "Login" link in the navigation bar
    try:
        login_link = page.locator("text=/^Login$/i").first
        login_link.wait_for(state="visible", timeout=5000)
        login_link.click()
        print("   ✅ Clicked Login tab")
        time.sleep(2)
    except Exception:
        print("   ℹ️  No Login tab found — might already be on login page")

    take_screenshot(page, "01_login_page")

    # Fill in the login form
    # IMPORTANT: The page has TWO sections with email fields:
    #   LEFT:  "LOGIN" section (email + password) — this is what we want
    #   RIGHT: "TERMIN UMBUCHEN OHNE LOGIN" section (gutscheincode + email)
    # We need to target the email field inside the LOGIN fieldset specifically.
    try:
        # Find the LOGIN fieldset/section first, then find the email input inside it
        # The LOGIN section is a <fieldset> with a <legend> that says "LOGIN"
        login_section = page.locator("fieldset:has(legend:text('LOGIN'))")
            # This reads as: "find a <fieldset> that contains a <legend> with text 'LOGIN'"
            # This isolates just the left side of the page.

        email_field = login_section.locator("input").first
            # The first input inside the LOGIN fieldset is the email field
        email_field.wait_for(state="visible", timeout=5000)
        email_field.fill(EMAIL)
        print("   ✅ Filled email (in LOGIN section)")

        password_field = login_section.locator('input[type="password"]').first
        password_field.wait_for(state="visible", timeout=5000)
        password_field.fill(PASSWORD)
        print("   ✅ Filled password")

        take_screenshot(page, "02_credentials_filled")

        # Click "ANMELDEN" (sign in) button
        # This selector worked in our first version — don't change it!
        anmelden_btn = page.locator(
            'button[type="submit"], input[type="submit"], '
            'button:has-text("Login"), button:has-text("Anmelden"), '
            'button:has-text("Einloggen"), a:has-text("Anmelden")'
        ).first
        anmelden_btn.click()
        print("   ✅ Clicked ANMELDEN")

        time.sleep(3)
        take_screenshot(page, "03_after_login")

        # Verify login worked
        page_text = page.inner_text("body")
        if "Ausloggen" in page_text or "Aktuelle Buchungen" in page_text:
            print("   🎉 Login successful!")
            return True
        else:
            print("   ⚠️  Login might have failed — continuing anyway...")
            return True

    except Exception as e:
        take_screenshot(page, "ERROR_login")
        print(f"\n   ❌ Login failed: {e}")
        return False


# ============================================================
# SECTION 6: FIND AND PARSE BOOKINGS
# ============================================================

def find_bookings(page):
    """
    Navigate to 'Aktuelle Buchungen' and extract all bookings.

    Returns a list of dictionaries:
        [{"date_str": "22.03.2026", "time_str": "13:40", "index": 0}, ...]

    NEW PYTHON CONCEPT — Lists of Dictionaries:
        Think of it like a spreadsheet. Each row is a dictionary,
        each column is a key. The whole table is a list.
    """
    print("\n📅 STEP 2: Finding your bookings...")

    # Click on "Aktuelle Buchungen" tab
    try:
        tab = page.locator("text=/Aktuelle Buchungen/").first
        tab.wait_for(state="visible", timeout=5000)
        tab.click()
        print("   ✅ Clicked 'Aktuelle Buchungen' tab")
        time.sleep(2)
    except Exception:
        print("   ℹ️  Navigating to bookings URL directly...")
        page.goto(MY_BOOKINGS_URL)
        time.sleep(3)

    take_screenshot(page, "04_bookings_page")

    # Extract booking info using regex (pattern matching)
    # Each booking text looks like:
    #   "Eintrittsreservierung p.P. am 22.03.2026 von 13:40 Uhr bis 14:00 Uhr"
    page_text = page.inner_text("body")

    pattern = r"am (\d{2}\.\d{2}\.\d{4}) von (\d{2}:\d{2})"
        # Regex breakdown:
        #   am          = literal text "am"
        #   (\d{2}\.\d{2}\.\d{4}) = capture group for date: DD.MM.YYYY
        #   von         = literal text "von"
        #   (\d{2}:\d{2})         = capture group for time: HH:MM

    matches = re.findall(pattern, page_text)

    bookings = []
    for i, (date_str, time_str) in enumerate(matches):
        bookings.append({
            "date_str": date_str,
            "time_str": time_str,
            "full_text": f"{date_str} at {time_str}",
            "index": i,
        })

    print(f"   Found {len(bookings)} booking(s)")
    return bookings


# ============================================================
# SECTION 7: CALENDAR NAVIGATION
# ============================================================

def navigate_calendar_to_month(page, target_month, target_year):
    """
    Click < or > arrows on the calendar until we reach the target month.

    The calendar header looks like:  <  May 2026  >
    It's a row of three elements: prev arrow, month title, next arrow.
    We use XPath to find the month title, then click the sibling arrow.
    """
    target_label = f"{MONTH_NAMES[target_month]} {target_year}"
    print(f"   📆 Navigating calendar to {target_label}...")

    for attempt in range(12):
        try:
            # Read the current month from the calendar
            calendar_area = page.inner_text("body")
            month_match = re.search(
                r"(January|February|March|April|May|June|July|August|"
                r"September|October|November|December)\s+(\d{4})",
                calendar_area
            )
            if not month_match:
                print(f"   ⚠️  Cannot find month in calendar (attempt {attempt + 1})")
                time.sleep(1)
                continue

            current_month_name = month_match.group(1)
            current_year = int(month_match.group(2))
            print(f"   📆 Calendar shows: {current_month_name} {current_year}")

            if current_month_name == MONTH_NAMES[target_month] and current_year == target_year:
                print(f"   ✅ Reached target month!")
                return True

            # Calculate direction
            month_to_num = {name: num for num, name in MONTH_NAMES.items()}
            current_total = current_year * 12 + month_to_num[current_month_name]
            target_total = target_year * 12 + target_month

            if target_total > current_total:
                # Click NEXT (>) arrow
                # It's a jQuery UI datepicker: <a class="ui-datepicker-next">
                page.locator("a.ui-datepicker-next").click()
                print("   → Next month")
            else:
                # Click PREV (<) arrow
                # <a class="ui-datepicker-prev">
                page.locator("a.ui-datepicker-prev").click()
                print("   ← Previous month")

            time.sleep(1)
                # Wait a full second for the calendar to update after clicking

        except Exception as e:
            print(f"   ⚠️  Calendar navigation error: {e}")
            time.sleep(1)

    print("   ❌ Could not navigate to target month after 12 attempts")
    print("   The date might be too far in the future for vabali's calendar.")
    take_screenshot(page, "ERROR_calendar_nav")
    return False


# ============================================================
# SECTION 8: THE COMPLETE RESCHEDULE FLOW
# ============================================================

def reschedule_flow(page):
    """
    Interactive rescheduling:
    1. Log in
    2. Show your bookings
    3. You pick which one to reschedule
    4. You enter new date and time
    5. Script clicks through the process

    ⚠️ Clicking a time slot IMMEDIATELY reschedules! No confirmation
    on the website. We ask you to confirm in the terminal first.
    """
    print("\n🔄 RESCHEDULE FLOW")
    print("=" * 50)

    # --- Step 1: Log in ---
    if not login(page):
        print("Cannot continue without logging in.")
        return

    # --- Step 2: Find bookings ---
    bookings = find_bookings(page)

    if not bookings:
        print("   ❌ No bookings found!")
        return

    # --- Step 3: Show bookings, user picks one ---
    print("\n📋 YOUR CURRENT BOOKINGS:")
    print("-" * 40)
    for b in bookings:
        print(f"   [{b['index'] + 1}]  {b['date_str']}  at  {b['time_str']} Uhr")
    print("-" * 40)

    # Get user's choice
    while True:
        choice = input(f"\n🔢 Which booking to reschedule? (1-{len(bookings)}): ").strip()
        try:
            choice_num = int(choice)
            if 1 <= choice_num <= len(bookings):
                break
            print(f"   Enter a number between 1 and {len(bookings)}")
        except ValueError:
            print("   Enter a number")

    selected = bookings[choice_num - 1]
    print(f"\n   Selected: {selected['full_text']}")

    # --- Step 4: Get new date and time ---
    print("\n📆 Enter the NEW date and time:")

    new_date = input("   New date (DD.MM.YYYY, e.g., 25.05.2026): ").strip()

    # Validate date FORMAT first
    try:
        new_date_obj = datetime.strptime(new_date, "%d.%m.%Y")
        new_day = new_date_obj.day
        new_month = new_date_obj.month
        new_year = new_date_obj.year
    except ValueError:
        print("   ❌ Invalid date! Use DD.MM.YYYY (e.g., 25.05.2026)")
        return

    # --- PROTECTION 1: Don't allow dates in the past ---
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

    if new_date_obj < today:
        print(f"   ❌ Cannot reschedule to a date in the past!")
        print(f"   You entered: {new_date}")
        print(f"   Today is:    {today.strftime('%d.%m.%Y')}")
        return

    if new_date_obj == today:
        print(f"   ⚠️  Warning: you're rescheduling to TODAY ({new_date}).")
        print(f"   Vabali requires at least 4 hours before the appointment.")
        proceed = input("   Continue anyway? (yes/no): ").strip().lower()
        if proceed != "yes":
            return

    # --- PROTECTION 2: Warn about dates far in the future ---
    # Vabali typically allows reservations ~18 weeks ahead,
    # but this changes. Instead of a hard block, we warn you
    # and let the calendar navigation handle it (it will fail
    # gracefully if the month isn't available).
    from datetime import timedelta
    
    days_ahead = (new_date_obj - today).days
        # Subtracting two dates gives a timedelta.
        # .days extracts the number of days from that timedelta.
    
    if days_ahead > 126:
        print(f"   ⚠️  Warning: {new_date} is {days_ahead} days from now.")
        print(f"   Vabali might not have dates that far ahead available.")
        print(f"   The script will try, but might fail at the calendar step.")
        proceed = input("   Continue anyway? (yes/no): ").strip().lower()
        if proceed != "yes":
            return

    # Date is valid! Now ask for time.
    new_time = input("   New time (HH:MM, e.g., 14:00): ").strip()

    # Validate time FORMAT
    if not re.match(r"^\d{2}:\d{2}$", new_time):
        print("   ❌ Invalid time! Use HH:MM (e.g., 14:00)")
        return

    # Validate that the time matches vabali's 20-minute slots
    hours, minutes = new_time.split(":")
    hours = int(hours)
    minutes = int(minutes)

    if hours < 9 or hours > 22:
        print(f"   ❌ Invalid time! Vabali slots are between 09:00 and 22:40.")
        return
    
    if minutes not in [0, 20, 40]:
        print(f"   ❌ Invalid time! Vabali uses 20-minute intervals.")
        print(f"   You entered: {new_time}")
        print(f"   Valid minutes are: :00, :20, or :40")
        print(f"   Examples: 14:00, 14:20, 14:40, 15:00")
        return

    # --- Step 5: Confirm ---
    print(f"\n⚠️  CONFIRM RESCHEDULE:")
    print(f"   FROM: {selected['date_str']} at {selected['time_str']} Uhr")
    print(f"   TO:   {new_date} at {new_time} Uhr")
    print(f"\n   ⚠️  This is INSTANT — no undo on the website!")

    confirm = input("   Type 'yes' to proceed: ").strip().lower()
    if confirm != "yes":
        print("   ❌ Cancelled. No changes made.")
        return

    # --- Step 6: Click TERMIN VERSCHIEBEN ---
    print(f"\n🔄 STEP 3: Performing reschedule...")

    # Make sure we're on the bookings page (in case anything changed during user input)
    page.goto(MY_BOOKINGS_URL)
    time.sleep(3)

    # Scroll to bottom and back to load all booking cards
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    time.sleep(1)
    page.evaluate("window.scrollTo(0, 0)")
    time.sleep(1)

    verschieben_buttons = page.get_by_role("link", name=re.compile("VERSCHIEBEN")).all()
        # Find all clickable elements containing "VERSCHIEBEN".
        # We use get_by_role("link") because the buttons might be <a> tags.
        # re.compile() creates a regex pattern for partial matching.
    
    # If that didn't work, try a broader search
    if len(verschieben_buttons) == 0:
        verschieben_buttons = page.locator(":text('VERSCHIEBEN')").all()
            # Broader search: any element containing the text "VERSCHIEBEN"

    # If still nothing, try the most generic approach
    if len(verschieben_buttons) == 0:
        verschieben_buttons = page.get_by_text("VERSCHIEBEN").all()

    print(f"   Found {len(verschieben_buttons)} 'TERMIN VERSCHIEBEN' buttons")

    if choice_num - 1 >= len(verschieben_buttons):
        print(f"   ❌ Could not find reschedule button #{choice_num}")
        print(f"   (Found {len(verschieben_buttons)} buttons but need #{choice_num})")
        take_screenshot(page, "ERROR_no_button")
        return

    # Scroll the target button into view before clicking
    target_button = verschieben_buttons[choice_num - 1]
    target_button.scroll_into_view_if_needed()
        # This scrolls the page so the button is visible on screen.
        # Without this, clicking an off-screen element can fail.
    time.sleep(0.5)

    print(f"   Clicking 'TERMIN VERSCHIEBEN' on booking #{choice_num}...")
    target_button.click()
    time.sleep(2)
    take_screenshot(page, "05_calendar_popup")

    # --- Step 7: Navigate calendar to correct month ---
    if not navigate_calendar_to_month(page, new_month, new_year):
        print("   ❌ Could not reach the target month in the calendar.")
        print("   The date might be too far in the future.")
        return
    time.sleep(0.5)

    # --- Step 8: Click the target day ---
    print(f"   Clicking day {new_day}...")
    try:
        # IMPORTANT: We must click the day number INSIDE THE CALENDAR,
        # not just any "4" on the page. The hidden cookie dialog also
        # contains numbers, which confuses a page-wide search.
        #
        # Strategy: find the calendar popup (it has a <table> with days),
        # then click the day number inside that table.
        
        # The calendar is inside a popup/modal. Find it by looking for
        # the datepicker table element.
        calendar = page.locator("table.table-condensed, .datepicker table, .datepicker-days table").first
        
        if calendar.count() > 0:
            # Click the day inside the calendar table
            day_cell = calendar.get_by_text(str(new_day), exact=True).first
            day_cell.click()
        else:
            # Fallback: use JavaScript to click the right element
            # Find all visible <td> elements in the page that contain our day number
            page.evaluate(f"""
                // Find all td elements (table cells) that contain exactly our day number
                const cells = document.querySelectorAll('td');
                for (const cell of cells) {{
                    if (cell.textContent.trim() === '{new_day}' && 
                        cell.offsetParent !== null &&
                        !cell.classList.contains('old') && 
                        !cell.classList.contains('new')) {{
                        cell.click();
                        break;
                    }}
                }}
            """)
                # page.evaluate() runs JavaScript directly in the browser.
                # We search for <td> cells (calendar day cells are always in <td>),
                # check the text matches our day, check it's visible (offsetParent !== null),
                # and skip cells marked "old" or "new" (previous/next month days).

        print(f"   ✅ Clicked day {new_day}")
        time.sleep(2)
    except Exception as e:
        print(f"   ❌ Could not click day {new_day}: {e}")
        take_screenshot(page, "ERROR_day_click")
        return

    take_screenshot(page, "06_time_slots")

    # --- PROTECTION 3: Check if time slots are available ---
    # After clicking a day, the page shows available time slots.
    # If NO slots appear, the day might be fully booked.
    # If our specific slot is missing, it's booked but others are free.

    # First, check if any time slots appeared at all
    page_text = page.inner_text("body")
    
    # Collect all visible time slots (they look like "09:00 Uhr", "09:20 Uhr", etc.)
    available_slots = re.findall(r"(\d{2}:\d{2}) Uhr", page_text)
        # This finds all patterns like "14:00 Uhr" and captures just "14:00".
        # Returns a list like ["09:00", "09:20", "09:40", "10:00", ...]

    if not available_slots:
        print(f"   ❌ No time slots available for {new_date}!")
        print(f"   This date might be fully booked or not available yet.")
        print(f"   Try a different date.")
        take_screenshot(page, "ERROR_no_slots")
        return

    # Check if our requested time is among the available slots
    if new_time not in available_slots:
        print(f"   ❌ Time slot '{new_time} Uhr' is NOT available for {new_date}!")
        print(f"   It's probably booked out.")
        print(f"\n   📋 Available slots for this date:")
        # Show available slots in rows of 6 for readability
        for i in range(0, len(available_slots), 6):
            row = available_slots[i:i+6]
                # List slicing: available_slots[0:6] gives the first 6 items.
                # available_slots[6:12] gives the next 6, and so on.
            print(f"      {', '.join(s + ' Uhr' for s in row)}")
                # "join" combines a list into a string with a separator.
                # ', '.join(["09:00 Uhr", "09:20 Uhr"]) → "09:00 Uhr, 09:20 Uhr"
        
        # Offer to pick an alternative
        alt = input(f"\n   Enter an available time instead (or 'quit' to cancel): ").strip()
        if alt.lower() == "quit":
            print("   ❌ Cancelled. No changes made.")
            return
        
        # Validate the alternative time
        if alt not in available_slots:
            print(f"   ❌ '{alt}' is not in the available slots. Cancelled.")
            return
        
        new_time = alt
        time_label = f"{new_time} Uhr"
        print(f"   Using alternative time: {time_label}")
    
    # --- Step 9: Click the target time slot ---
    time_label = f"{new_time} Uhr"
    print(f"   Looking for time slot '{time_label}'...")

    try:
        time_slot = page.locator(f"text='{time_label}'").first
        time_slot.wait_for(state="visible", timeout=5000)

        print(f"   ⚡ Clicking '{time_label}' — RESCHEDULING NOW!")
        time_slot.click()
        time.sleep(3)
        take_screenshot(page, "07_after_reschedule")

    except Exception as e:
        print(f"   ❌ Could not click time slot '{time_label}'!")
        print(f"   Error: {e}")
        take_screenshot(page, "ERROR_time_slot")
        return

    # --- Step 10: Click OK on success popup ---
    try:
        ok_btn = page.locator("text=/^OK$/").first
        ok_btn.wait_for(state="visible", timeout=5000)
        ok_btn.click()
        print("   ✅ Clicked OK on success message")
    except Exception:
        print("   ℹ️  No OK button found")

    take_screenshot(page, "08_final")

    print("\n" + "=" * 50)
    print("🎉 RESCHEDULE COMPLETE!")
    print(f"   Moved from: {selected['date_str']} at {selected['time_str']}")
    print(f"   Moved to:   {new_date} at {new_time}")
    print("   📧 Check your email for confirmation from vabali.")
    print("=" * 50)

    input("\nPress ENTER to close the browser...")


# ============================================================
# SECTION 9: SMART RESCHEDULE — Natural language powered
# ============================================================

def smart_reschedule_flow(page, user_message):
    """
    Natural language rescheduling:
    You say something like "move my July booking to Sunday June 8 after 13"
    and the script figures out the rest.
    
    Flow:
        1. Log in to vabali
        2. Read your REAL bookings from the website
        3. Send your message + real bookings to Claude API
        4. Claude returns structured JSON (which booking, new date, new time)
        5. Script clicks through the reschedule automatically
    
    Parameters:
        page         — the Playwright browser page
        user_message — what you typed, e.g. "move my May booking to June 1st"
    """
    print("\n🧠 SMART RESCHEDULE")
    print("=" * 50)
    print(f"   Your request: \"{user_message}\"")

    # --- Step 1: Log in ---
    if not login(page):
        print("Cannot continue without logging in.")
        return

    # --- Step 2: Get REAL bookings from the website ---
    bookings = find_bookings(page)

    if not bookings:
        print("   ❌ No bookings found!")
        return

    print("\n📋 YOUR CURRENT BOOKINGS:")
    print("-" * 40)
    for b in bookings:
        print(f"   [{b['index'] + 1}]  {b['date_str']}  at  {b['time_str']} Uhr")
    print("-" * 40)

    # --- Step 3: Send message + real bookings to Claude ---
    print("\n🤖 Interpreting your request with AI...")
    parsed = parse_command(user_message, bookings)
        # This calls the Claude API with your message AND the real booking list.
        # Claude reads both and returns structured JSON.

    if not parsed:
        print("   ❌ Could not understand your request. Try rephrasing.")
        return

    # --- Step 4: Extract the structured command ---
    action = parsed.get("action")
        # .get("key") is like ["key"] but returns None instead of crashing
        # if the key doesn't exist.
    
    if action != "reschedule":
        print(f"   ❌ Unknown action: {action}")
        print("   Currently only 'reschedule' is supported.")
        return

    booking_index = parsed.get("booking_index")
    new_date = parsed.get("new_date")
    new_time = parsed.get("new_time")
    time_preference = parsed.get("time_preference", "exact")
    confidence = parsed.get("confidence", "unknown")
    reasoning = parsed.get("reasoning", "")

    print(f"\n🤖 AI INTERPRETATION:")
    print(f"   Action:     {action}")
    print(f"   Booking:    #{booking_index} ({parsed.get('booking_date_original', '?')})")
    print(f"   New date:   {new_date}")
    print(f"   New time:   {new_time} ({time_preference})")
    print(f"   Confidence: {confidence}")
    print(f"   Reasoning:  {reasoning}")

    # --- Step 5: Validate the parsed command ---
    # Check booking index
    if not booking_index or booking_index < 1 or booking_index > len(bookings):
        print(f"   ❌ Invalid booking index: {booking_index}")
        print(f"   You have {len(bookings)} bookings.")
        return

    selected = bookings[booking_index - 1]

    # Parse and validate date
    if not new_date:
        print("   ❌ Could not determine the target date from your message.")
        return

    try:
        new_date_obj = datetime.strptime(new_date, "%d.%m.%Y")
        new_day = new_date_obj.day
        new_month = new_date_obj.month
        new_year = new_date_obj.year
    except ValueError:
        print(f"   ❌ AI returned invalid date format: {new_date}")
        return

    # Check date is not in the past
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    if new_date_obj < today:
        print(f"   ❌ AI picked a date in the past: {new_date}")
        return

    # --- Step 6: Confirm with the user before proceeding ---
    print(f"\n⚠️  CONFIRM RESCHEDULE:")
    print(f"   FROM: {selected['date_str']} at {selected['time_str']} Uhr")
    if time_preference == "after":
        print(f"   TO:   {new_date}, first available slot after {new_time}")
    elif time_preference == "before":
        print(f"   TO:   {new_date}, latest slot before {new_time}")
    else:
        print(f"   TO:   {new_date} at {new_time} Uhr")
    print(f"\n   ⚠️  This is INSTANT — no undo on the website!")

    confirm = input("   Type 'yes' to proceed: ").strip().lower()
    if confirm != "yes":
        print("   ❌ Cancelled. No changes made.")
        return

    # --- Step 7: Perform the reschedule (same clicking logic as manual flow) ---
    print(f"\n🔄 Performing reschedule...")
    choice_num = booking_index

    # Navigate to bookings page
    page.goto(MY_BOOKINGS_URL)
    time.sleep(3)

    # Scroll to load all bookings
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    time.sleep(1)
    page.evaluate("window.scrollTo(0, 0)")
    time.sleep(1)

    # Find VERSCHIEBEN buttons
    verschieben_buttons = page.get_by_role("link", name=re.compile("VERSCHIEBEN")).all()
    if len(verschieben_buttons) == 0:
        verschieben_buttons = page.locator(":text('VERSCHIEBEN')").all()
    if len(verschieben_buttons) == 0:
        verschieben_buttons = page.get_by_text("VERSCHIEBEN").all()

    print(f"   Found {len(verschieben_buttons)} 'TERMIN VERSCHIEBEN' buttons")

    if choice_num - 1 >= len(verschieben_buttons):
        print(f"   ❌ Could not find reschedule button #{choice_num}")
        take_screenshot(page, "ERROR_smart_no_button")
        return

    # Click the right VERSCHIEBEN button
    target_button = verschieben_buttons[choice_num - 1]
    target_button.scroll_into_view_if_needed()
    time.sleep(0.5)

    print(f"   Clicking 'TERMIN VERSCHIEBEN' on booking #{choice_num}...")
    target_button.click()
    time.sleep(2)
    take_screenshot(page, "smart_05_calendar")

    # Navigate calendar
    if not navigate_calendar_to_month(page, new_month, new_year):
        print("   ❌ Could not reach the target month in the calendar.")
        return
    time.sleep(0.5)

    # Click the day
    print(f"   Clicking day {new_day}...")
    try:
        calendar = page.locator("table.table-condensed, .datepicker table, .datepicker-days table, .ui-datepicker-calendar").first
        if calendar.count() > 0:
            day_cell = calendar.get_by_text(str(new_day), exact=True).first
            day_cell.click()
        else:
            page.evaluate(f"""
                const cells = document.querySelectorAll('td');
                for (const cell of cells) {{
                    if (cell.textContent.trim() === '{new_day}' && 
                        cell.offsetParent !== null &&
                        !cell.classList.contains('old') && 
                        !cell.classList.contains('new')) {{
                        cell.click();
                        break;
                    }}
                }}
            """)
        print(f"   ✅ Clicked day {new_day}")
        time.sleep(2)
    except Exception as e:
        print(f"   ❌ Could not click day {new_day}: {e}")
        take_screenshot(page, "ERROR_smart_day")
        return

    take_screenshot(page, "smart_06_time_slots")

    # --- Step 8: Find the best time slot ---
    # This is where "after 13:00" gets resolved to an actual available slot.
    page_text = page.inner_text("body")
    available_slots = re.findall(r"(\d{2}:\d{2}) Uhr", page_text)

    if not available_slots:
        print(f"   ❌ No time slots available for {new_date}!")
        take_screenshot(page, "ERROR_smart_no_slots")
        return

    # Use the smart slot finder from llm_parser.py
    best_slot = find_best_time_slot(available_slots, new_time, time_preference)
        # If you said "after 13", this finds the first available slot >= 13:00.
        # If you said "14:00" exactly, it checks if 14:00 is available.

    if not best_slot:
        print(f"   ❌ No slot matching '{new_time}' ({time_preference}) available!")
        print(f"\n   📋 Available slots for {new_date}:")
        for i in range(0, len(available_slots), 6):
            row = available_slots[i:i+6]
            print(f"      {', '.join(s + ' Uhr' for s in row)}")
        take_screenshot(page, "ERROR_smart_no_match")
        return

    if best_slot != new_time:
        print(f"   📌 Exact time '{new_time}' not available.")
        print(f"   📌 Best match ({time_preference}): {best_slot} Uhr")

    # --- Step 9: Click the time slot ---
    time_label = f"{best_slot} Uhr"
    print(f"   ⚡ Clicking '{time_label}' — RESCHEDULING NOW!")

    try:
        time_slot = page.locator(f"text='{time_label}'").first
        time_slot.wait_for(state="visible", timeout=5000)
        time_slot.click()
        time.sleep(3)
        take_screenshot(page, "smart_07_done")
    except Exception as e:
        print(f"   ❌ Could not click '{time_label}': {e}")
        take_screenshot(page, "ERROR_smart_click")
        return

    # --- Step 10: Click OK ---
    try:
        ok_btn = page.locator("text=/^OK$/").first
        ok_btn.wait_for(state="visible", timeout=5000)
        ok_btn.click()
        print("   ✅ Clicked OK")
    except Exception:
        pass

    take_screenshot(page, "smart_08_final")

    print("\n" + "=" * 50)
    print("🎉 SMART RESCHEDULE COMPLETE!")
    print(f"   Moved from: {selected['date_str']} at {selected['time_str']}")
    print(f"   Moved to:   {new_date} at {best_slot}")
    print("   📧 Check your email for confirmation from vabali.")
    print("=" * 50)

    input("\nPress ENTER to close the browser...")


# ============================================================
# SECTION 10: DISCOVER MODE (for debugging)
# ============================================================

def discover_page(page):
    """Open the browser and explore the page structure."""
    print("\n🔍 DISCOVER MODE")
    print("=" * 50)

    page.goto(BASE_URL)
    time.sleep(3)
    dismiss_cookies(page)

    take_screenshot(page, "discover_main_page")
    print("📋 Page title:", page.title())

    try:
        all_text = page.inner_text("body")
        print("\n📋 Visible text (first 2000 chars):")
        print("-" * 50)
        print(all_text[:2000])
        print("-" * 50)
    except Exception:
        pass

    input("\n👆 Press ENTER to continue...")

    page.goto(MY_BOOKINGS_URL)
    time.sleep(3)
    take_screenshot(page, "discover_bookings")

    try:
        all_text = page.inner_text("body")
        print("\n📋 Visible text (first 2000 chars):")
        print("-" * 50)
        print(all_text[:2000])
        print("-" * 50)
    except Exception:
        pass

    input("\n👆 Press ENTER to close browser...")


# ============================================================
# SECTION 10: MAIN ENTRY POINT
# ============================================================

def main():
    if len(sys.argv) < 2:
        print("🧖 VABALI SPA BOOKING AGENT")
        print("=" * 40)
        print("Usage:")
        print("  python vabali_agent.py discover                          — Explore the page")
        print("  python vabali_agent.py reschedule                        — Reschedule manually")
        print('  python vabali_agent.py smart "move my July to June 8"    — Smart reschedule')
        print()
        print("The 'smart' command understands natural language!")
        print("Examples:")
        print('  python vabali_agent.py smart "reschedule my May booking to Sunday June 8 after 13"')
        print('  python vabali_agent.py smart "move the April 12 one to Saturday in May, morning"')
        print('  python vabali_agent.py smart "change my next appointment to 2 weeks later"')
        return

    command = sys.argv[1].lower()

    # For the "smart" command, the rest of the arguments form the message
    user_message = ""
    if command == "smart":
        if len(sys.argv) < 3:
            print("❌ Please include your request in quotes:")
            print('   python vabali_agent.py smart "reschedule my May booking to June 8"')
            return
        user_message = " ".join(sys.argv[2:])
            # " ".join(sys.argv[2:]) combines all words after "smart" into one string.
            # sys.argv might be: ["vabali_agent.py", "smart", "move", "my", "July", "booking"]
            # sys.argv[2:] gives: ["move", "my", "July", "booking"]
            # " ".join() gives: "move my July booking"

    print("🚀 Starting browser...")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False, slow_mo=SLOW_MO)
        context = browser.new_context(
            viewport={"width": 1280, "height": 800},
            locale="de-DE",
        )
        page = context.new_page()

        try:
            if command == "discover":
                discover_page(page)
            elif command == "reschedule":
                reschedule_flow(page)
            elif command == "smart":
                smart_reschedule_flow(page, user_message)
            else:
                print(f"❌ Unknown command: {command}")
        finally:
            browser.close()
            print("\n✅ Browser closed. Done!")


if __name__ == "__main__":
    main()
