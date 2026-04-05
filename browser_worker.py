"""
BROWSER WORKER — Runs Playwright in a separate process
========================================================
Handles: fetch_bookings, reschedule, new_booking
Called by telegram_bot.py via subprocess.
"""

import sys
import os
import re
import json
import time
import warnings
warnings.filterwarnings("ignore")
import io
sys.stderr = io.StringIO()

from datetime import datetime
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

load_dotenv()

from shared_browser import (
    login, dismiss_cookies, navigate_calendar_to_month,
    click_calendar_day, get_available_time_slots, fetch_bookings,
    BOOKING_URL, MY_BOOKINGS_URL,
)
from llm_parser import find_best_time_slot


def click_time_slot(page, slot_time):
    """
    Click a time slot element by its HH:MM time string.
    The site may use either 'Z19:40' or 'Z1940' as the element ID,
    so we try both formats before giving up.
    """
    # Derive both ID variants from the normalized HH:MM time
    with_colon = slot_time           # "19:40"
    without_colon = slot_time.replace(":", "")  # "1940"

    for id_suffix in (with_colon, without_colon):
        slot = page.locator(f"li.zeit[id='Z{id_suffix}']").first
        if slot.count() > 0:
            slot.scroll_into_view_if_needed()
            time.sleep(0.5)
            slot.click()
            return True

    # Last resort: try clicking via JS text match
    page.evaluate(f"""
        const items = document.querySelectorAll('li.zeit');
        for (const item of items) {{
            const id = item.id;
            if (id === 'Z{with_colon}' || id === 'Z{without_colon}') {{
                item.click();
                break;
            }}
        }}
    """)
    return True


def fetch_bookings_task():
    """Fetch real bookings and print as JSON."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 800}, locale="de-DE")
        page = context.new_page()
        try:
            if not login(page):
                print(json.dumps({"error": "Login failed"}))
                return
            bookings = fetch_bookings(page)
            print(json.dumps({"bookings": bookings}))
        except Exception as e:
            print(json.dumps({"error": str(e)}))
        finally:
            browser.close()


def reschedule_task(params):
    """Perform a reschedule."""
    booking_index = params["booking_index"]
    new_date = params["new_date"]
    new_time = params["new_time"]
    new_time_end = params.get("new_time_end")
    time_preference = params.get("time_preference", "exact")
    selected_date = params.get("selected_date", "?")
    selected_time = params.get("selected_time", "?")

    new_date_obj = datetime.strptime(new_date, "%d.%m.%Y")
    new_day = new_date_obj.day
    new_month = new_date_obj.month
    new_year = new_date_obj.year

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 800}, locale="de-DE")
        page = context.new_page()
        try:
            if not login(page):
                print(json.dumps({"error": "Login failed"}))
                return

            page.goto(MY_BOOKINGS_URL)
            time.sleep(3)
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(1)
            page.evaluate("window.scrollTo(0, 0)")
            time.sleep(1)

            verschieben_buttons = page.get_by_role("link", name=re.compile("VERSCHIEBEN")).all()
            if not verschieben_buttons:
                verschieben_buttons = page.locator(":text('VERSCHIEBEN')").all()
            if not verschieben_buttons:
                verschieben_buttons = page.get_by_text("VERSCHIEBEN").all()

            if booking_index - 1 >= len(verschieben_buttons):
                print(json.dumps({"error": f"Could not find button #{booking_index}"}))
                return

            verschieben_buttons[booking_index - 1].scroll_into_view_if_needed()
            time.sleep(0.5)
            verschieben_buttons[booking_index - 1].click()
            time.sleep(2)

            if not navigate_calendar_to_month(page, new_month, new_year):
                print(json.dumps({"error": "Could not navigate calendar"}))
                return

            if not click_calendar_day(page, new_day):
                print(json.dumps({"error": f"Could not click day {new_day}"}))
                return

            available_slots = get_available_time_slots(page)
            if not available_slots:
                print(json.dumps({"error": f"No time slots for {new_date}"}))
                return

            best_slot = find_best_time_slot(available_slots, new_time, time_preference, time_end=new_time_end)
            if not best_slot:
                slots_preview = ", ".join(s + " Uhr" for s in available_slots[:10])
                print(json.dumps({"error": f"No slot matching '{new_time}' ({time_preference}). Available: {slots_preview}"}))
                return

            # Click the time slot (tries both Z19:40 and Z1940 ID formats)
            click_time_slot(page, best_slot)
            time.sleep(3)

            try:
                page.locator("text=/^OK$/").first.click()
                time.sleep(1)
            except Exception:
                pass

            print(json.dumps({
                "success": True,
                "from_date": selected_date, "from_time": selected_time,
                "to_date": new_date, "to_time": best_slot,
            }))
        except Exception as e:
            print(json.dumps({"error": str(e)}))
        finally:
            browser.close()


def new_booking_task(params):
    """
    Make a new reservation on vabali.de with PayPal payment.
    
    Flow:
        1. Login
        2. Reservieren → select date
        3. Select number of people → WEITER
        4. Select time slot
        5. Review → RESERVIEREN
        6. Cart popup → ZUR KASSE
        7. Select PayPal → check terms → JETZT PER PAYPAL KAUFEN
        8. PayPal page → confirm payment
    """
    new_date = params["new_date"]
    new_time = params["new_time"]
    new_time_end = params.get("new_time_end") or params.get("time_end")
    time_preference = params.get("time_preference", "exact")
    num_people = params.get("num_people", 1)

    new_date_obj = datetime.strptime(new_date, "%d.%m.%Y")
    new_day = new_date_obj.day
    new_month = new_date_obj.month
    new_year = new_date_obj.year

    with sync_playwright() as pw:
        # For local testing change to headless=False
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 800}, locale="de-DE")
        page = context.new_page()
        try:
            # --- Step 1: Login ---
            if not login(page):
                print(json.dumps({"error": "Login failed"}))
                return

            # --- Step 2: Go to Reservieren and select date ---
            try:
                page.locator("text=/^Reservieren$/").first.click()
                time.sleep(2)
            except Exception:
                page.goto(BOOKING_URL)
                time.sleep(3)

            # Wait for calendar to appear
            time.sleep(2)

            # Navigate calendar to target month
            if not navigate_calendar_to_month(page, new_month, new_year):
                print(json.dumps({"error": "Could not navigate calendar to target month"}))
                return

            # Click the target day
            if not click_calendar_day(page, new_day):
                print(json.dumps({"error": f"Could not click day {new_day}. Date might not be available."}))
                return

            # --- Step 3: Select number of people ---
            time.sleep(1)

            if num_people >= 1:
                try:
                    page.evaluate(f"""
                        () => {{
                            const sel = document.getElementById('personenanzahlinput')
                                     || document.querySelector('select');
                            if (sel) {{
                                sel.value = '{num_people}';
                                sel.dispatchEvent(new Event('change', {{ bubbles: true }}));
                            }}
                        }}
                    """)
                    time.sleep(0.8)
                except Exception as e:
                    print(json.dumps({"error": f"Could not select {num_people} people: {e}"}))
                    return

            # Click "WEITER" (continue) — button text is "Weiter" in HTML, displayed as "WEITER" via CSS
            try:
                page.locator("button:has-text('Weiter')").first.click()
                time.sleep(2)
            except Exception as e:
                print(json.dumps({"error": f"Could not click WEITER: {e}"}))
                return

            # --- Step 4: Select time slot ---
            available_slots = get_available_time_slots(page)

            if not available_slots:
                print(json.dumps({"error": f"No time slots available for {new_date}. Fully booked!"}))
                return

            best_slot = find_best_time_slot(available_slots, new_time, time_preference, time_end=new_time_end)

            if not best_slot:
                slots_preview = ", ".join(s + " Uhr" for s in available_slots[:12])
                print(json.dumps({
                    "error": f"No slot matching '{new_time}' ({time_preference}). Available: {slots_preview}"
                }))
                return

            # Click the time slot (tries both Z19:40 and Z1940 ID formats)
            try:
                click_time_slot(page, best_slot)
                time.sleep(2)
            except Exception as e:
                print(json.dumps({"error": f"Could not click time slot {best_slot}: {e}"}))
                return

            # --- Step 5: Review page → click RESERVIEREN ---
            try:
                # Use button specifically — the nav tab is an <a>, the submit is a <button>
                page.locator("button:has-text('Reservieren')").first.click()
                time.sleep(3)
            except Exception as e:
                print(json.dumps({"error": f"Could not click RESERVIEREN: {e}"}))
                return

            # --- Step 6: Cart popup → click ZUR KASSE ---
            # The cart is a <dialog id="spkl-cart"> overlay.
            # "ZUR KASSE" exists both in the popup AND on the page behind it.
            # We must click the one INSIDE the popup dialog.
            try:
                # Wait for the cart dialog to appear
                page.wait_for_selector("#spkl-cart", timeout=15000)
                time.sleep(1)
                cart_dialog = page.locator("#spkl-cart")
                # Try multiple selectors for the checkout button
                clicked = False
                for selector in [
                    "text=/zur kasse/i",
                    "a:has-text('Kasse')",
                    "button:has-text('Kasse')",
                    "a[href*='kasse']",
                    ".cart-checkout",
                ]:
                    try:
                        btn = cart_dialog.locator(selector).first
                        if btn.count() > 0:
                            btn.click()
                            clicked = True
                            break
                    except Exception:
                        continue
                if not clicked:
                    # JS fallback — click any link/button containing "kasse"
                    page.evaluate("""
                        () => {
                            const el = document.querySelector('#spkl-cart');
                            if (!el) return;
                            const links = el.querySelectorAll('a, button');
                            for (const l of links) {
                                if (l.textContent.toLowerCase().includes('kasse')) {
                                    l.click(); return;
                                }
                            }
                        }
                    """)
                time.sleep(3)
            except Exception as e:
                print(json.dumps({"error": f"Could not click ZUR KASSE: {e}"}))
                return

            # --- Step 7: Payment page → select PayPal ---
            # Add human-like delays to avoid bot detection
            time.sleep(2)  # Wait like a human would while reading the page
            
            # Click PayPal radio button
            try:
                # Try clicking the label/image area for PayPal
                paypal_label = page.locator("label:has(img[alt*='PayPal']), label:has(text='PayPal')").first
                try:
                    paypal_label.click()
                except Exception:
                    # Fallback: use JavaScript to find and click the PayPal radio
                    page.evaluate("""
                        const radios = document.querySelectorAll('input[type="radio"]');
                        for (const radio of radios) {
                            const parent = radio.closest('label') || radio.parentElement;
                            if (parent && parent.textContent.includes('PayPal')) {
                                radio.click();
                                break;
                            }
                            // Also check sibling elements for PayPal image
                            const next = radio.nextElementSibling;
                            if (next && next.querySelector && next.querySelector('img[alt*="PayPal"]')) {
                                radio.click();
                                break;
                            }
                        }
                        // Last resort: click the second radio (PayPal is the second option)
                        if (radios.length >= 2) radios[1].click();
                    """)
                time.sleep(2)
                    # Wait for PayPal selection to register and payment button to update
            except Exception as e:
                print(json.dumps({"error": f"Could not select PayPal: {e}"}))
                return

            # Check the terms checkbox — MUST be done before clicking pay
            # The checkbox has id="agbcheck"
            try:
                checkbox = page.locator("#agbcheck")
                checkbox.scroll_into_view_if_needed()
                time.sleep(0.5)
                if not checkbox.is_checked():
                    checkbox.click()
                    time.sleep(1)
                    # Verify it got checked
                    if not checkbox.is_checked():
                        # Try JavaScript click as fallback
                        page.evaluate("document.getElementById('agbcheck').click()")
                        time.sleep(0.5)
            except Exception as e:
                print(json.dumps({"error": f"Could not check terms: {e}"}))
                return

            # --- STOP HERE — Don't click pay button ---
            # PayPal has bot detection (CAPTCHA). User clicks pay themselves.
            # The cart is tied to their vabali account, so opening the
            # warenkorb URL in their browser shows the same cart.

            total_cost = num_people * 3.50

            print(json.dumps({
                "success": True,
                "needs_payment": True,
                "payment_url": "https://www.vabali.de/berlin/reservierung/#!warenkorb",
                "date": new_date,
                "time": best_slot,
                "num_people": num_people,
                "total_cost": f"{total_cost:.2f}",
                "payment": "PayPal",
            }))

        except Exception as e:
            print(json.dumps({"error": str(e)}))
        finally:
            browser.close()


def check_slot_task(params):
    """
    Check if a specific time slot (or any slot matching preferences) is available
    for a reschedule. Does NOT book — just checks and reports.
    
    Used by the monitoring loop: check every X minutes, report availability.
    
    Returns JSON with:
        - "available": true/false
        - "best_slot": the matching slot if found
        - "all_slots": list of all available slots
    """
    booking_index = params["booking_index"]
    new_date = params["new_date"]
    new_time = params["new_time"]
    new_time_end = params.get("new_time_end")
    time_preference = params.get("time_preference", "exact")

    new_date_obj = datetime.strptime(new_date, "%d.%m.%Y")
    new_day = new_date_obj.day
    new_month = new_date_obj.month
    new_year = new_date_obj.year

    # For local testing change to headless=False
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 800}, locale="de-DE")
        page = context.new_page()
        try:
            if not login(page):
                print(json.dumps({"error": "Login failed"}))
                return

            page.goto(MY_BOOKINGS_URL)
            time.sleep(3)

            # Scroll to load all bookings
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(1)
            page.evaluate("window.scrollTo(0, 0)")
            time.sleep(1)

            # Find VERSCHIEBEN buttons
            verschieben_buttons = page.get_by_role("link", name=re.compile("VERSCHIEBEN")).all()
            if not verschieben_buttons:
                verschieben_buttons = page.locator(":text('VERSCHIEBEN')").all()
            if not verschieben_buttons:
                verschieben_buttons = page.get_by_text("VERSCHIEBEN").all()

            if booking_index - 1 >= len(verschieben_buttons):
                print(json.dumps({"error": f"Could not find button #{booking_index}"}))
                return

            # Click VERSCHIEBEN to open the calendar
            verschieben_buttons[booking_index - 1].scroll_into_view_if_needed()
            time.sleep(0.5)
            verschieben_buttons[booking_index - 1].click()
            time.sleep(2)

            # Navigate calendar
            if not navigate_calendar_to_month(page, new_month, new_year):
                print(json.dumps({"error": "Could not navigate calendar"}))
                return

            # Click the day
            if not click_calendar_day(page, new_day):
                print(json.dumps({"error": f"Could not click day {new_day}"}))
                return

            # Read available time slots
            available_slots = get_available_time_slots(page)

            if not available_slots:
                print(json.dumps({
                    "available": False,
                    "best_slot": None,
                    "all_slots": [],
                    "message": f"No slots at all for {new_date}"
                }))
                return

            # Check if our preferred slot is available
            best_slot = find_best_time_slot(available_slots, new_time, time_preference, time_end=new_time_end)

            print(json.dumps({
                "available": best_slot is not None,
                "best_slot": best_slot,
                "all_slots": available_slots,
                "message": f"Found {best_slot} Uhr" if best_slot else f"No slot matching {new_time} ({time_preference})"
            }))

            # IMPORTANT: close the calendar without clicking a slot
            # (we don't want to accidentally reschedule)
            try:
                # Click the X to close the popup, or click outside
                page.locator("text=/×/, .close, a[aria-label='Schließen']").first.click()
            except Exception:
                pass

        except Exception as e:
            print(json.dumps({"error": str(e)}))
        finally:
            browser.close()


def monitor_reschedule_task(params):
    """
    Check if a slot is available AND perform the reschedule if found.
    This is called by the monitoring loop when it's time to grab the slot.
    
    Same as reschedule_task but returns more detailed status.
    """
    booking_index = params["booking_index"]
    new_date = params["new_date"]
    new_time = params["new_time"]
    new_time_end = params.get("new_time_end")
    time_preference = params.get("time_preference", "exact")
    selected_date = params.get("selected_date", "?")
    selected_time = params.get("selected_time", "?")

    new_date_obj = datetime.strptime(new_date, "%d.%m.%Y")
    new_day = new_date_obj.day
    new_month = new_date_obj.month
    new_year = new_date_obj.year

    # For local testing change to headless=False
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 800}, locale="de-DE")
        page = context.new_page()
        try:
            if not login(page):
                print(json.dumps({"error": "Login failed"}))
                return

            page.goto(MY_BOOKINGS_URL)
            time.sleep(3)
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(1)
            page.evaluate("window.scrollTo(0, 0)")
            time.sleep(1)

            verschieben_buttons = page.get_by_role("link", name=re.compile("VERSCHIEBEN")).all()
            if not verschieben_buttons:
                verschieben_buttons = page.locator(":text('VERSCHIEBEN')").all()
            if not verschieben_buttons:
                verschieben_buttons = page.get_by_text("VERSCHIEBEN").all()

            if booking_index - 1 >= len(verschieben_buttons):
                print(json.dumps({"error": f"Could not find button #{booking_index}"}))
                return

            verschieben_buttons[booking_index - 1].scroll_into_view_if_needed()
            time.sleep(0.5)
            verschieben_buttons[booking_index - 1].click()
            time.sleep(2)

            if not navigate_calendar_to_month(page, new_month, new_year):
                print(json.dumps({"error": "Could not navigate calendar"}))
                return

            if not click_calendar_day(page, new_day):
                print(json.dumps({"error": f"Could not click day {new_day}"}))
                return

            available_slots = get_available_time_slots(page)

            if not available_slots:
                print(json.dumps({
                    "found": False,
                    "message": f"No slots for {new_date}"
                }))
                return

            best_slot = find_best_time_slot(available_slots, new_time, time_preference, time_end=new_time_end)

            if not best_slot:
                print(json.dumps({
                    "found": False,
                    "message": f"No slot matching {new_time} ({time_preference}). Available: {', '.join(available_slots[:8])}"
                }))
                return

            # SLOT FOUND! Click it to reschedule immediately (tries both Z19:40 and Z1940 ID formats)
            click_time_slot(page, best_slot)
            time.sleep(3)

            try:
                page.locator("text=/^OK$/").first.click()
                time.sleep(1)
            except Exception:
                pass

            print(json.dumps({
                "found": True,
                "success": True,
                "from_date": selected_date,
                "from_time": selected_time,
                "to_date": new_date,
                "to_time": best_slot,
            }))

        except Exception as e:
            print(json.dumps({"error": str(e)}))
        finally:
            browser.close()


def fetch_slots_for_reschedule_task(params):
    """
    Open the VERSCHIEBEN calendar for a booking and return ALL available time slots
    for the requested date. Does NOT book anything — just reads what's there.
    Used when the user didn't specify a time and we want to show them options.
    """
    booking_index = params["booking_index"]
    new_date = params["new_date"]

    new_date_obj = datetime.strptime(new_date, "%d.%m.%Y")
    new_day = new_date_obj.day
    new_month = new_date_obj.month
    new_year = new_date_obj.year

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 800}, locale="de-DE")
        page = context.new_page()
        try:
            if not login(page):
                print(json.dumps({"error": "Login failed"}))
                return

            page.goto(MY_BOOKINGS_URL)
            time.sleep(3)
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(1)
            page.evaluate("window.scrollTo(0, 0)")
            time.sleep(1)

            verschieben_buttons = page.get_by_role("link", name=re.compile("VERSCHIEBEN")).all()
            if not verschieben_buttons:
                verschieben_buttons = page.locator(":text('VERSCHIEBEN')").all()
            if not verschieben_buttons:
                verschieben_buttons = page.get_by_text("VERSCHIEBEN").all()

            if booking_index - 1 >= len(verschieben_buttons):
                print(json.dumps({"error": f"Could not find button #{booking_index}"}))
                return

            verschieben_buttons[booking_index - 1].scroll_into_view_if_needed()
            time.sleep(0.5)
            verschieben_buttons[booking_index - 1].click()
            time.sleep(2)

            if not navigate_calendar_to_month(page, new_month, new_year):
                print(json.dumps({"error": "Could not navigate calendar"}))
                return

            if not click_calendar_day(page, new_day):
                print(json.dumps({"error": f"Could not click day {new_day}"}))
                return

            available_slots = get_available_time_slots(page)

            if not available_slots:
                print(json.dumps({"error": f"No slots available for {new_date}. Fully booked!"}))
                return

            print(json.dumps({"slots": available_slots, "date": new_date}))

        except Exception as e:
            print(json.dumps({"error": str(e)}))
        finally:
            browser.close()


def fetch_slots_for_new_booking_task(params):
    """
    Navigate to the booking page for a given date and return ALL available time slots.
    Does NOT complete the booking — just reads what's there.
    Used when the user didn't specify a time and we want to show them options.
    """
    new_date = params["new_date"]
    num_people = params.get("num_people", 1)

    new_date_obj = datetime.strptime(new_date, "%d.%m.%Y")
    new_day = new_date_obj.day
    new_month = new_date_obj.month
    new_year = new_date_obj.year

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 800}, locale="de-DE")
        page = context.new_page()
        try:
            if not login(page):
                print(json.dumps({"error": "Login failed"}))
                return

            try:
                page.locator("text=/^Reservieren$/").first.click()
                time.sleep(2)
            except Exception:
                page.goto(BOOKING_URL)
                time.sleep(3)

            time.sleep(2)

            if not navigate_calendar_to_month(page, new_month, new_year):
                print(json.dumps({"error": "Could not navigate calendar to target month"}))
                return

            if not click_calendar_day(page, new_day):
                print(json.dumps({"error": f"Could not click day {new_day}"}))
                return

            time.sleep(1)

            if num_people >= 1:
                try:
                    page.evaluate(f"""
                        () => {{
                            const sel = document.getElementById('personenanzahlinput')
                                     || document.querySelector('select');
                            if (sel) {{
                                sel.value = '{num_people}';
                                sel.dispatchEvent(new Event('change', {{ bubbles: true }}));
                            }}
                        }}
                    """)
                    time.sleep(0.8)
                except Exception:
                    pass

            try:
                page.locator("button:has-text('Weiter')").first.click()
                time.sleep(2)
            except Exception as e:
                print(json.dumps({"error": f"Could not click WEITER: {e}"}))
                return

            available_slots = get_available_time_slots(page)

            if not available_slots:
                print(json.dumps({"error": f"No slots available for {new_date}. Fully booked!"}))
                return

            print(json.dumps({"slots": available_slots, "date": new_date, "num_people": num_people}))

        except Exception as e:
            print(json.dumps({"error": str(e)}))
        finally:
            browser.close()


# ============================================================
# MAIN
# ============================================================
if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(json.dumps({"error": "No task specified"}))
        sys.exit(1)

    task = sys.argv[1]

    if task == "fetch_bookings":
        fetch_bookings_task()
    elif task == "reschedule":
        if len(sys.argv) < 3:
            print(json.dumps({"error": "No params"}))
            sys.exit(1)
        reschedule_task(json.loads(sys.argv[2]))
    elif task == "new_booking":
        if len(sys.argv) < 3:
            print(json.dumps({"error": "No params"}))
            sys.exit(1)
        new_booking_task(json.loads(sys.argv[2]))
    elif task == "check_slot":
        if len(sys.argv) < 3:
            print(json.dumps({"error": "No params"}))
            sys.exit(1)
        check_slot_task(json.loads(sys.argv[2]))
    elif task == "monitor_reschedule":
        if len(sys.argv) < 3:
            print(json.dumps({"error": "No params"}))
            sys.exit(1)
        monitor_reschedule_task(json.loads(sys.argv[2]))
    elif task == "fetch_slots_for_reschedule":
        if len(sys.argv) < 3:
            print(json.dumps({"error": "No params"}))
            sys.exit(1)
        fetch_slots_for_reschedule_task(json.loads(sys.argv[2]))
    elif task == "fetch_slots_for_new_booking":
        if len(sys.argv) < 3:
            print(json.dumps({"error": "No params"}))
            sys.exit(1)
        fetch_slots_for_new_booking_task(json.loads(sys.argv[2]))
    else:
        print(json.dumps({"error": f"Unknown task: {task}"}))
