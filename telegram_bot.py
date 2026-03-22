"""
TELEGRAM BOT — Chat interface for the Vabali Booking Agent
============================================================
This bot uses subprocess to run browser work in a separate process,
avoiding the async/sync conflict between Telegram and Playwright.

HOW TO RUN:
    python telegram_bot.py

ARCHITECTURE:
    telegram_bot.py (this file)  — handles Telegram messages (async)
    browser_worker.py            — handles browser automation (sync, separate process)
    llm_parser.py                — handles LLM parsing (sync)

    When you send a message:
    1. This bot receives it (async)
    2. Calls browser_worker.py via subprocess to fetch bookings
    3. Calls llm_parser.py to understand your message
    4. Shows you the interpretation, asks for confirmation
    5. Calls browser_worker.py via subprocess to perform reschedule
    6. Reports the result back to you
"""

import os
import sys
import json
import subprocess
    # "subprocess" lets us run another Python script as a separate process.
    # It's like opening a second terminal and running a command there.
    # The result comes back as text (JSON in our case).

from dotenv import load_dotenv
load_dotenv()

# ============================================================
# TELEGRAM IMPORTS
# ============================================================
try:
    from telegram import Update
    from telegram.ext import Application, CommandHandler, MessageHandler, filters
except ImportError:
    print("❌ Run: pip install python-telegram-bot")
    exit(1)

# Import LLM parser (this is fine — it doesn't use Playwright)
from llm_parser import parse_command, find_best_time_slot, interpret_confirmation, interpret_monitor_choice

# ============================================================
# CONFIGURATION
# ============================================================
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
if not TELEGRAM_BOT_TOKEN:
    print("❌ TELEGRAM_BOT_TOKEN not found in .env!")
    print("   Add: TELEGRAM_BOT_TOKEN=your-token-here")
    exit(1)

# Path to the browser worker script
WORKER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser_worker.py")
    # os.path.dirname(os.path.abspath(__file__)) = the folder this script is in.
    # We build the full path to browser_worker.py so subprocess can find it.

# Python executable inside the venv
PYTHON = sys.executable
    # sys.executable = the exact Python binary running this script.
    # This ensures subprocess uses the same Python (with all packages installed).

# Conversation state per user
user_states = {}


# ============================================================
# BROWSER HELPERS — Run browser_worker.py as a subprocess
# ============================================================

def run_browser_task(task, params_json=None):
    """
    Run a browser task in a separate process.
    
    Parameters:
        task        — "fetch_bookings" or "reschedule"
        params_json — JSON string with parameters (for reschedule)
    
    Returns:
        A dictionary with the result (parsed from JSON output).
    
    NEW PYTHON CONCEPT — subprocess:
        subprocess.run() starts a new process (like opening a new terminal),
        runs a command, waits for it to finish, and captures the output.
        We use it because Playwright can't run in the same process as
        the async Telegram bot.
    """
    cmd = [PYTHON, WORKER_SCRIPT, task]
    if params_json:
        cmd.append(params_json)

    try:
        result = subprocess.run(
            cmd,
                # The command to run: ["python", "browser_worker.py", "fetch_bookings"]
            capture_output=True,
                # Capture what the subprocess prints (stdout and stderr).
            text=True,
                # Return output as strings, not bytes.
            timeout=120,
                # Kill the process if it takes more than 120 seconds.
            cwd=os.path.dirname(os.path.abspath(__file__)),
                # Run in the same directory as this script.
        )

        if result.returncode != 0:
            # The subprocess crashed
            return {"error": f"Browser worker crashed: {result.stderr[:300]}"}

        # Parse the JSON output
        output = result.stdout.strip()
        if not output:
            return {"error": "Browser worker produced no output"}

        # The worker prints one JSON object as the last line.
        # Find it by looking at each line from the end.
        for line in reversed(output.split("\n")):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue

        return {"error": f"No valid JSON in output: {output[:200]}"}

    except subprocess.TimeoutExpired:
        return {"error": "Browser task timed out (120 seconds)"}
    except json.JSONDecodeError as e:
        return {"error": f"Invalid JSON from worker: {e}"}
    except Exception as e:
        return {"error": f"Failed to run browser worker: {e}"}


# ============================================================
# TELEGRAM HANDLERS
# ============================================================

async def start_command(update: Update, context):
    """Handle /start command."""
    await update.message.reply_text(
        "🧖 Vabali Booking Agent\n\n"
        "Send me a message to reschedule your booking. Examples:\n\n"
        "• reschedule my July booking to Sunday June 8 after 13\n"
        "• move the next one to Saturday, morning\n"
        "• change May 3rd to May 10th at 14:00\n\n"
        "I'll understand what you mean and handle the rest!\n\n"
        "Commands:\n"
        "/bookings — show your current bookings\n"
        "/help — show this message again"
    )


async def help_command(update: Update, context):
    """Handle /help command."""
    await start_command(update, context)


async def bookings_command(update: Update, context):
    """Handle /bookings — fetch and show current bookings."""
    await update.message.reply_text("📅 Fetching your bookings from vabali.de... (this takes ~30 sec)")

    # Run browser in separate process
    import asyncio
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, lambda: run_browser_task("fetch_bookings"))
        # run_in_executor runs the subprocess call in a thread so the bot
        # stays responsive while waiting.

    if "error" in result:
        await update.message.reply_text(f"❌ {result['error']}")
        return

    bookings = result.get("bookings", [])
    if not bookings:
        await update.message.reply_text("❌ No bookings found.")
        return

    lines = ["📋 Your current bookings:\n"]
    for b in bookings:
        lines.append(f"  {b['index'] + 1}. {b['date_str']} at {b['time_str']} Uhr")

    await update.message.reply_text("\n".join(lines))


async def monitor_loop(update, context, user_id, params, interval_seconds, action="reschedule"):
    """
    Background loop that checks for slot availability every X seconds.
    When a slot is found:
      - For reschedule: rebooks immediately
      - For new_booking: prepares the booking and sends payment link
    """
    import asyncio
    chat_id = update.effective_chat.id
    check_count = 0
    
    while True:
        if user_id not in user_states or not user_states[user_id].get("monitoring"):
            return

        check_count += 1
        user_states[user_id]["check_count"] = check_count
        
        loop = asyncio.get_event_loop()
        params_json = json.dumps(params)
        
        if action == "reschedule":
            # For reschedule: check and book in one step
            result = await loop.run_in_executor(
                None, lambda: run_browser_task("monitor_reschedule", params_json)
            )
            
            if "error" in result:
                if check_count % 5 == 0:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"⚠️ Check #{check_count} had an issue: {result['error'][:100]}\n"
                             f"Continuing to monitor..."
                    )
            elif result.get("found") and result.get("success"):
                user_states.pop(user_id, None)
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"🎉🎉🎉 SLOT FOUND AND RESCHEDULED!\n\n"
                         f"FROM: {result['from_date']} at {result['from_time']} Uhr\n"
                         f"TO: {result['to_date']} at {result['to_time']} Uhr\n\n"
                         f"📧 Check your email for confirmation.\n"
                         f"(Found after {check_count} checks)"
                )
                updated = await loop.run_in_executor(
                    None, lambda: run_browser_task("fetch_bookings")
                )
                if "error" not in updated and updated.get("bookings"):
                    lines = ["📋 Your current bookings:\n"]
                    for b in updated["bookings"]:
                        lines.append(f"  {b['index'] + 1}. {b['date_str']} at {b['time_str']} Uhr")
                    await context.bot.send_message(chat_id=chat_id, text="\n".join(lines))
                return
            elif not result.get("found"):
                if check_count % 5 == 0:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"🔍 Check #{check_count}: No slot yet. Still monitoring...\n"
                             f"Say \"stop\" to cancel."
                    )

        elif action == "new_booking":
            # For new booking: try the full booking flow
            result = await loop.run_in_executor(
                None, lambda: run_browser_task("new_booking", params_json)
            )
            
            if "error" in result:
                error_msg = result['error']
                if "No slot matching" in error_msg or "No time slots" in error_msg or "Fully booked" in error_msg:
                    # Still no slot — keep monitoring
                    if check_count % 5 == 0:
                        await context.bot.send_message(
                            chat_id=chat_id,
                            text=f"🔍 Check #{check_count}: No slot yet. Still monitoring...\n"
                                 f"Say \"stop\" to cancel."
                        )
                else:
                    # Different error — notify
                    if check_count % 5 == 0:
                        await context.bot.send_message(
                            chat_id=chat_id,
                            text=f"⚠️ Check #{check_count} had an issue: {error_msg[:100]}\n"
                                 f"Continuing to monitor..."
                        )
            elif result.get("success") and result.get("needs_payment"):
                # SLOT FOUND — booking prepared!
                user_states.pop(user_id, None)
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"🎉🎉🎉 SLOT FOUND! Booking prepared!\n\n"
                         f"📅 Date: {result['date']}\n"
                         f"🕐 Time: {result['time']} Uhr\n"
                         f"👥 People: {result['num_people']}\n"
                         f"💰 Total: {result['total_cost']}€\n\n"
                         f"✅ PayPal selected, terms accepted.\n\n"
                         f"👆 Click to complete payment:\n"
                         f"{result['payment_url']}\n\n"
                         f"Just click \"JETZT PER PAYPAL KAUFEN\" and confirm.\n"
                         f"⏰ You have 15 minutes.\n"
                         f"(Found after {check_count} checks)"
                )
                return

        await asyncio.sleep(interval_seconds)


async def handle_message(update: Update, context):
    """
    Handle any text message — the main intelligence.
    """
    user_id = update.message.from_user.id
    text = update.message.text.strip()
    import asyncio
    loop = asyncio.get_event_loop()

    # --- Check if waiting for monitor choice ---
    if user_id in user_states and user_states[user_id].get("waiting_monitor_choice"):
        # Use Claude to interpret the user's choice
        choice = interpret_monitor_choice(text)
        
        if choice == "monitor":
            state = user_states.pop(user_id)
            params = state["params"]
            parsed = state["parsed"]
            monitor_action = state.get("action", "reschedule")
            
            check_interval = 120  # 2 minutes
            
            action_desc = "reschedule instantly" if monitor_action == "reschedule" else "prepare the booking"
            
            await update.message.reply_text(
                f"🔍 Monitoring started!\n\n"
                f"Looking for: {params['new_date']}, {params['new_time']} ({params['time_preference']})\n"
                f"Checking every 2 minutes.\n\n"
                f"I'll message you the moment a slot opens up and {action_desc}.\n"
                f"Say anything like \"stop\" or \"cancel\" to stop monitoring."
            )
            
            user_states[user_id] = {
                "monitoring": True,
                "action": monitor_action,
                "params": params,
                "parsed": parsed,
                "bookings": state.get("bookings", []),
                "check_count": 0,
            }
            
            asyncio.create_task(
                monitor_loop(update, context, user_id, params, check_interval, monitor_action)
            )
            return
        elif choice == "done":
            user_states.pop(user_id, None)
            await update.message.reply_text("👍 No worries! Let me know if you need anything else.")
            return
        elif choice == "unclear":
            await update.message.reply_text(
                "I couldn't tell — would you like me to:\n"
                "🔍 Monitor for the slot\n"
                "📅 Try a different date/time\n"
                "Or just say \"forget it\" if you're done"
            )
            return
        else:
            # choice == "different" — user gave a new date/time
            # Clear old state and fall through to process their message as a new request
            user_states.pop(user_id, None)

    # --- Check if user wants to stop monitoring ---
    if user_id in user_states and user_states[user_id].get("monitoring"):
        # Use Claude to check if user wants to stop
        answer = interpret_confirmation(text)
            # Reuse the yes/no interpreter:
            # "stop" / "cancel" / "enough" → interpreted as "no" (= stop)
            # "how's it going" / "status" → unclear (= show status)
        
        if answer == "no":
            user_states.pop(user_id, None)
            await update.message.reply_text("🛑 Monitoring stopped. No changes made.")
            return
        else:
            state = user_states[user_id]
            await update.message.reply_text(
                f"🔍 Still monitoring... (checked {state.get('check_count', 0)} times)\n"
                f"Looking for: {state['params']['new_date']}, {state['params']['new_time']}\n\n"
                f"Say anything like \"stop\" or \"cancel\" to stop monitoring."
            )
            return

    # --- New request ---
    await update.message.reply_text("🤖 Understanding your request... (fetching bookings, ~30 sec)")

    # Step 1: Fetch real bookings via subprocess
    result = await loop.run_in_executor(None, lambda: run_browser_task("fetch_bookings"))

    if "error" in result:
        await update.message.reply_text(f"❌ Could not fetch bookings: {result['error']}")
        return

    bookings = result.get("bookings", [])

    # Step 2: Parse with Claude API
    parsed = parse_command(text, bookings)
    if not parsed:
        await update.message.reply_text(
            "❌ I couldn't understand that. Try something like:\n"
            "\"reschedule my July booking to June 8 after 13\"\n"
            "or \"show me my bookings\""
        )
        return

    action = parsed.get("action")

    # --- Handle: view_bookings ---
    if action == "view_bookings":
        if not bookings:
            await update.message.reply_text("📋 You have no current bookings.")
            return

        lines = ["📋 Your current bookings:\n"]
        for b in bookings:
            lines.append(f"  {b['index'] + 1}. {b['date_str']} at {b['time_str']} Uhr")
        await update.message.reply_text("\n".join(lines))
        return

    # --- Handle: help ---
    if action == "help":
        await update.message.reply_text(
            "🧖 Vabali Booking Agent\n\n"
            "I can help you with:\n\n"
            "📋 View bookings:\n"
            "  \"show me my bookings\"\n\n"
            "🔄 Reschedule:\n"
            "  \"reschedule my July booking to Sunday June 8 after 13\"\n\n"
            "🆕 New booking:\n"
            "  \"book vabali for Saturday, 2 people, afternoon\"\n"
            "  \"reserve a slot for next Sunday morning\"\n\n"
            "Just talk to me naturally!"
        )
        return

    # --- Handle: chat (casual conversation) ---
    if action == "chat":
        reply = parsed.get("reply", "👍")
        await update.message.reply_text(reply)
        return

    # --- Handle: new_booking ---
    if action == "new_booking":
        new_date = parsed.get("date")
        new_time = parsed.get("time")
        new_time_end = parsed.get("time_end")
        time_pref = parsed.get("time_preference", "after")
        num_people = parsed.get("num_people", 1)
        reasoning = parsed.get("reasoning", "")

        if not new_date:
            await update.message.reply_text("❌ Could not determine the date. Try again with a specific date.")
            return

        time_desc = f"{new_time} Uhr"
        if time_pref == "after":
            time_desc = f"first available after {new_time}"
        elif time_pref == "before":
            time_desc = f"latest before {new_time}"
        elif time_pref == "between":
            time_desc = f"between {new_time} and {new_time_end}"

        cost = f"{3.50 * num_people:.2f}€"

        await update.message.reply_text(
            f"🆕 Preparing your reservation...\n\n"
            f"📅 Date: {new_date}\n"
            f"🕐 Time: {time_desc}\n"
            f"👥 People: {num_people}\n"
            f"💡 {reasoning}\n\n"
            f"This takes about 60 seconds..."
        )

        params = {
            "new_date": new_date,
            "new_time": new_time,
            "new_time_end": new_time_end,
            "time_preference": time_pref,
            "num_people": num_people,
        }
        params_json = json.dumps(params)

        result = await loop.run_in_executor(
            None, lambda: run_browser_task("new_booking", params_json)
        )

        if "error" in result:
            error_msg = result['error']
            
            if "No slot matching" in error_msg or "No time slots" in error_msg or "Fully booked" in error_msg:
                await update.message.reply_text(
                    f"❌ {error_msg}\n\n"
                    f"You can send me a different date/time, "
                    f"or I can keep checking every 2 minutes until a slot opens up — just let me know!"
                )
                
                user_states[user_id] = {
                    "waiting_monitor_choice": True,
                    "action": "new_booking",
                    "parsed": parsed,
                    "bookings": bookings,
                    "params": params,
                }
            else:
                await update.message.reply_text(f"❌ {error_msg}")
        elif result.get("success") and result.get("needs_payment"):
            await update.message.reply_text(
                f"🛒 Almost done! Everything is ready:\n\n"
                f"📅 Date: {result['date']}\n"
                f"🕐 Time: {result['time']} Uhr\n"
                f"👥 People: {result['num_people']}\n"
                f"💰 Total: {result['total_cost']}€\n\n"
                f"✅ PayPal selected, terms accepted.\n\n"
                f"👆 Click to complete payment:\n"
                f"{result['payment_url']}\n\n"
                f"Just click \"JETZT PER PAYPAL KAUFEN\" and confirm.\n"
                f"⏰ You have 15 minutes."
            )
        else:
            await update.message.reply_text(f"❌ Unexpected result: {result}")
        return

    # --- Handle: reschedule ---
    if action != "reschedule":
        await update.message.reply_text(
            f"I understood you want to '{action}', but I don't support that yet."
        )
        return

    if not bookings:
        await update.message.reply_text("❌ No bookings found to reschedule.")
        return

    booking_index = parsed.get("booking_index")
    new_date = parsed.get("new_date")
    new_time = parsed.get("new_time")
    new_time_end = parsed.get("new_time_end")
    time_pref = parsed.get("time_preference", "exact")
    reasoning = parsed.get("reasoning", "")

    if not booking_index or booking_index < 1 or booking_index > len(bookings):
        await update.message.reply_text(
            f"❌ Could not match your request to a booking.\n"
            f"Reasoning: {reasoning}"
        )
        return

    selected = bookings[booking_index - 1]

    time_desc = f"{new_time} Uhr"
    if time_pref == "after":
        time_desc = f"first available after {new_time}"
    elif time_pref == "before":
        time_desc = f"latest before {new_time}"
    elif time_pref == "between":
        time_desc = f"between {new_time} and {new_time_end}"

    # No confirmation — show what we understood and act immediately
    await update.message.reply_text(
        f"🔄 Rescheduling...\n\n"
        f"📌 Moving booking #{booking_index}:\n"
        f"   FROM: {selected['date_str']} at {selected['time_str']} Uhr\n"
        f"   TO: {new_date}, {time_desc}\n"
        f"💡 {reasoning}\n\n"
        f"This takes about 30-60 seconds.\n"
        f"Send me a message if I got it wrong!"
    )

    # Execute immediately
    params = {
        "booking_index": booking_index,
        "new_date": new_date,
        "new_time": new_time,
        "new_time_end": new_time_end,
        "time_preference": time_pref,
        "selected_date": selected["date_str"],
        "selected_time": selected["time_str"],
    }
    params_json = json.dumps(params)

    result = await loop.run_in_executor(
        None, lambda: run_browser_task("reschedule", params_json)
    )

    if "error" in result:
        error_msg = result['error']

        # Check if the error is about unavailable slots
        if "No slot matching" in error_msg or "No time slots" in error_msg:
            await update.message.reply_text(
                f"❌ {error_msg}\n\n"
                f"You can send me a different date/time, "
                f"or I can keep checking every 2 minutes until the slot opens up — just let me know!"
            )

            user_states[user_id] = {
                "waiting_monitor_choice": True,
                "action": "reschedule",
                "parsed": parsed,
                "bookings": bookings,
                "params": params,
            }
        else:
            await update.message.reply_text(f"❌ {error_msg}")

    elif result.get("success"):
        await update.message.reply_text(
            f"🎉 Reschedule complete!\n\n"
            f"FROM: {result['from_date']} at {result['from_time']} Uhr\n"
            f"TO: {result['to_date']} at {result['to_time']} Uhr\n\n"
            f"📧 Check your email for confirmation.\n\n"
            f"Fetching your updated bookings..."
        )

        updated = await loop.run_in_executor(
            None, lambda: run_browser_task("fetch_bookings")
        )
        if "error" not in updated and updated.get("bookings"):
            lines = ["📋 Your current bookings:\n"]
            for b in updated["bookings"]:
                lines.append(f"  {b['index'] + 1}. {b['date_str']} at {b['time_str']} Uhr")
            await update.message.reply_text("\n".join(lines))
    else:
        await update.message.reply_text(f"❌ Unexpected result: {result}")


# ============================================================
# MAIN
# ============================================================

def main():
    print("🤖 Starting Vabali Telegram Bot...")
    print("   Send a message to your bot on Telegram!")
    print("   Press Ctrl+C to stop.\n")

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("bookings", bookings_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    app.run_polling()


if __name__ == "__main__":
    main()
