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
    2. Sets executing=True IMMEDIATELY so "stop" works right away
    3. Kicks off a background task that:
       a. Calls browser_worker.py via subprocess to fetch bookings
       b. Calls llm_parser.py to understand your message
       c. Calls browser_worker.py via subprocess to perform the action
    4. "stop" at any point KILLS the running subprocess immediately
    5. Reports the result back to you
"""

import os
import sys
import json
import subprocess
import tempfile
import asyncio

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

# OpenAI for Whisper speech-to-text (voice messages)
try:
    import openai
    OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
    if OPENAI_API_KEY:
        openai_client = openai.OpenAI(api_key=OPENAI_API_KEY)
    else:
        openai_client = None
        print("⚠️ OPENAI_API_KEY not found — voice messages disabled")
except ImportError:
    openai_client = None
    print("⚠️ openai package not installed — voice messages disabled")
    print("   Run: pip install openai")

# Import LLM parser (this is fine — it doesn't use Playwright)
from llm_parser import parse_command, find_best_time_slot, interpret_confirmation, interpret_monitor_choice, interpret_interrupt, interpret_time_choice, extract_time_constraint, interpret_monitoring_intent

def friendly_error(raw: str) -> str:
    """
    Turn raw Playwright / technical error strings into short, readable Telegram messages.
    """
    r = raw or ""
    # People select failure
    if "Could not select" in r and "people" in r:
        return "❌ Couldn't set the number of guests on the booking page. Please try again."
    # Login
    if "Login failed" in r or "login" in r.lower():
        return "❌ Login failed — check your credentials in .env."
    # No slots / fully booked
    if "No time slots" in r or "Fully booked" in r or "No slot matching" in r:
        return "❌ " + r  # already human-readable
    # Playwright timeout / locator noise — strip after first newline
    if "Timeout" in r or "locator" in r.lower() or "Locator" in r:
        first_line = r.split("\n")[0].split("Call log")[0].strip()
        return f"❌ Something went wrong on the booking page. ({first_line[:120]})"
    # Generic — just cap length
    return "❌ " + r[:200]


def format_bookings_list(bookings):
    """
    Format a bookings list for display in Telegram.
    Paid (confirmed) bookings are numbered for reschedule.
    Unpaid (pending payment) bookings are shown separately with a warning.
    """
    if not bookings:
        return "📋 You have no current bookings."

    confirmed = [b for b in bookings if b.get("paid", True)]
    pending   = [b for b in bookings if b.get("pending", False)]

    lines = ["📋 Your current bookings:\n"]

    if confirmed:
        for b in confirmed:
            idx = b.get("verschieben_index") or (confirmed.index(b) + 1)
            lines.append(f"  {idx}. {b['date_str']} at {b['time_str']} Uhr ✅")

    if pending:
        lines.append("\n⏳ Pending payment (not yet confirmed):")
        for b in pending:
            lines.append(f"  • {b['date_str']} at {b['time_str']} Uhr 💳 — pay to confirm!")

    return "\n".join(lines)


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

# Python executable inside the venv
PYTHON = sys.executable

# Conversation state per user
user_states = {}


# ============================================================
# BROWSER HELPERS
# ============================================================

async def run_browser_task_async(task, params_json=None):
    """
    Run a browser task in a separate process — async version that can be
    TRULY CANCELLED. When this coroutine is cancelled (e.g. user says "stop"),
    it kills the subprocess immediately so nothing happens on vabali.de.

    Previously we used subprocess.run() in a thread executor — that can't be
    interrupted. asyncio.create_subprocess_exec() gives us a process handle
    we can call .kill() on.

    Returns:
        A dictionary with the result, same as before.
    """
    cmd = [PYTHON, WORKER_SCRIPT, task]
    if params_json:
        cmd.append(params_json)

    cwd = os.path.dirname(os.path.abspath(__file__))

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
        )

        try:
            # Wait for the process — this is an awaitable, so it can be cancelled
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)

        except asyncio.CancelledError:
            # "stop" was sent — kill the subprocess immediately
            proc.kill()
            await proc.wait()
            raise  # re-raise so the caller knows it was cancelled

        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return {"error": "Browser task timed out (120 seconds)"}

        if proc.returncode != 0:
            return {"error": f"Browser worker crashed: {stderr.decode()[:300]}"}

        output = stdout.decode().strip()
        if not output:
            return {"error": "Browser worker produced no output"}

        # Find the JSON result line
        for line in reversed(output.split("\n")):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue

        return {"error": f"No valid JSON in output: {output[:200]}"}

    except asyncio.CancelledError:
        raise  # propagate
    except Exception as e:
        return {"error": f"Failed to run browser worker: {e}"}


def run_browser_task(task, params_json=None):
    """
    Synchronous version — kept for the /bookings command and monitor_loop
    which don't need cancellation support.
    """
    cmd = [PYTHON, WORKER_SCRIPT, task]
    if params_json:
        cmd.append(params_json)

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=os.path.dirname(os.path.abspath(__file__)),
        )

        if result.returncode != 0:
            return {"error": f"Browser worker crashed: {result.stderr[:300]}"}

        output = result.stdout.strip()
        if not output:
            return {"error": "Browser worker produced no output"}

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

    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, lambda: run_browser_task("fetch_bookings"))

    if "error" in result:
        await update.message.reply_text(f"❌ {result['error']}")
        return

    bookings = result.get("bookings", [])
    if not bookings:
        await update.message.reply_text("❌ No bookings found.")
        return

    await update.message.reply_text(format_bookings_list(bookings))


async def monitor_loop(update, context, user_id, params, interval_seconds, action="reschedule"):
    """
    Background loop that checks for slot availability every X seconds.
    When a slot is found:
      - For reschedule: rebooks immediately
      - For new_booking: prepares the booking and sends payment link
    """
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
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=format_bookings_list(updated["bookings"])
                    )
                return
            elif not result.get("found"):
                if check_count % 5 == 0:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"🔍 Check #{check_count}: No slot yet. Still monitoring...\n"
                             f"Just message me anytime to cancel."
                    )

        elif action == "new_booking":
            result = await loop.run_in_executor(
                None, lambda: run_browser_task("new_booking", params_json)
            )

            if "error" in result:
                error_msg = result['error']
                if "No slot matching" in error_msg or "No time slots" in error_msg or "Fully booked" in error_msg:
                    if check_count % 5 == 0:
                        await context.bot.send_message(
                            chat_id=chat_id,
                            text=f"🔍 Check #{check_count}: No slot yet. Still monitoring...\n"
                                 f"Just message me anytime to cancel."
                        )
                else:
                    if check_count % 5 == 0:
                        await context.bot.send_message(
                            chat_id=chat_id,
                            text=f"⚠️ Check #{check_count} had an issue: {error_msg[:100]}\n"
                                 f"Continuing to monitor..."
                        )
            elif result.get("success") and result.get("needs_payment"):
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


async def handle_voice(update: Update, context):
    """
    Handle voice messages — convert speech to text, then process as normal text.
    """
    if not openai_client:
        await update.message.reply_text(
            "🎙️ Voice messages aren't set up yet.\n"
            "Add OPENAI_API_KEY to your .env file to enable them."
        )
        return

    await update.message.reply_text("🎙️ Got your voice message, transcribing...")

    try:
        voice = update.message.voice
        file = await context.bot.get_file(voice.file_id)

        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
            tmp_path = tmp.name
            await file.download_to_drive(tmp_path)

        with open(tmp_path, "rb") as audio_file:
            transcript = openai_client.audio.transcriptions.create(
                model="whisper-1",
                file=audio_file,
            )

        os.unlink(tmp_path)

        text = transcript.text.strip()

        if not text:
            await update.message.reply_text("🎙️ Couldn't understand the audio. Try again?")
            return

        await update.message.reply_text(f"🎙️ I heard: \"{text}\"")

        await handle_message(update, context, text_override=text)

    except Exception as e:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass
        await update.message.reply_text(f"🎙️ Voice processing error: {str(e)[:200]}")


async def execute_booking_action(update, context, user_id, action, params, bookings, parsed):
    """
    Run a reschedule or new_booking browser task with fully known params and handle the result.
    Called both from process_new_request (after parsing) and from the
    waiting_time_choice handler (after user picks a time slot).

    Expects user_states[user_id] to already have executing=True set by the caller.
    """
    chat_id = update.effective_chat.id
    task_name = "reschedule" if action == "reschedule" else "new_booking"
    params_json = json.dumps(params)

    browser_task = asyncio.create_task(run_browser_task_async(task_name, params_json))
    if user_id in user_states:
        user_states[user_id]["current_task"] = browser_task

    try:
        result = await browser_task
    except asyncio.CancelledError:
        return

    if user_id in user_states:
        user_states[user_id].pop("current_task", None)
    if user_id not in user_states or user_states[user_id].get("cancelled"):
        return
    user_states.pop(user_id, None)

    if "error" in result:
        error_msg = result["error"]
        if "No slot matching" in error_msg or "No time slots" in error_msg or "Fully booked" in error_msg:
            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"❌ {error_msg}\n\n"
                    f"You can send me a different date/time, "
                    f"or I can keep checking every 2 minutes until a slot opens up — just let me know!"
                )
            )
            user_states[user_id] = {
                "waiting_monitor_choice": True,
                "action": action,
                "parsed": parsed,
                "bookings": bookings,
                "params": params,
            }
        else:
            await context.bot.send_message(chat_id=chat_id, text=friendly_error(error_msg))
        return

    if action == "reschedule":
        if result.get("success"):
            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"🎉 Reschedule complete!\n\n"
                    f"FROM: {result['from_date']} at {result['from_time']} Uhr\n"
                    f"TO: {result['to_date']} at {result['to_time']} Uhr\n\n"
                    f"📧 Check your email for confirmation.\n\n"
                    f"Fetching your updated bookings..."
                )
            )
            loop = asyncio.get_event_loop()
            updated = await loop.run_in_executor(None, lambda: run_browser_task("fetch_bookings"))
            if updated and "error" not in updated and updated.get("bookings"):
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=format_bookings_list(updated["bookings"])
                )
            else:
                err = (updated or {}).get("error", "unknown error")
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"✅ Done! (Couldn't refresh bookings list: {err})"
                )
        else:
            await context.bot.send_message(chat_id=chat_id, text=f"❌ Unexpected result: {result}")

    else:  # new_booking
        if result.get("success") and result.get("needs_payment"):
            await context.bot.send_message(
                chat_id=chat_id,
                text=(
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
            )
        else:
            await context.bot.send_message(chat_id=chat_id, text=f"❌ Unexpected result: {result}")


async def process_new_request(update, context, user_id, text):
    """
    Background task that handles the FULL request flow.

    Optimized flow:
        - new_booking / chat / help → parse only (no browser fetch needed)
        - reschedule / view_bookings → fetch_bookings first, then parse

    Uses run_browser_task_async() so that saying "stop" at any point
    KILLS the subprocess immediately — no phantom bookings, no wasted
    browser sessions.
    """
    chat_id = update.effective_chat.id

    # ── Step 1: Quick pre-parse to decide if we need existing bookings ──────
    # new_booking doesn't reference existing bookings, so we can skip the
    # browser fetch entirely and go straight to booking — one browser session
    # instead of two.

    if user_id not in user_states or user_states[user_id].get("cancelled"):
        return

    pre_parsed = parse_command(text, None)

    if not pre_parsed:
        user_states.pop(user_id, None)
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "❌ I couldn't understand that. Try something like:\n"
                "\"reschedule my July booking to June 8 after 13\"\n"
                "or \"show me my bookings\""
            )
        )
        return

    pre_action = pre_parsed.get("action")

    # Actions that don't need existing booking data — skip the browser fetch
    if pre_action in ("new_booking", "chat", "help"):
        parsed = pre_parsed
        bookings = []
    else:
        # reschedule / view_bookings — fetch bookings first
        fetch_task = asyncio.create_task(run_browser_task_async("fetch_bookings"))
        user_states[user_id]["current_task"] = fetch_task

        try:
            result = await fetch_task
        except asyncio.CancelledError:
            return

        if user_id in user_states:
            user_states[user_id].pop("current_task", None)

        if user_id not in user_states or user_states[user_id].get("cancelled"):
            return

        if "error" in result:
            user_states.pop(user_id, None)
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"❌ Could not fetch bookings: {result['error']}"
            )
            return

        bookings = result.get("bookings", [])

        # Re-parse with full bookings context
        if user_id not in user_states or user_states[user_id].get("cancelled"):
            return

        parsed = parse_command(text, bookings)

    if user_id not in user_states or user_states[user_id].get("cancelled"):
        return

    if not parsed:
        user_states.pop(user_id, None)
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "❌ I couldn't understand that. Try something like:\n"
                "\"reschedule my July booking to June 8 after 13\"\n"
                "or \"show me my bookings\""
            )
        )
        return

    action = parsed.get("action")

    # ── Handle: view_bookings ───────────────────────────────────────────────
    if action == "view_bookings":
        user_states.pop(user_id, None)
        if not bookings:
            await context.bot.send_message(chat_id=chat_id, text="📋 You have no current bookings.")
            return
        await context.bot.send_message(chat_id=chat_id, text=format_bookings_list(bookings))
        return

    # ── Handle: help ────────────────────────────────────────────────────────
    if action == "help":
        user_states.pop(user_id, None)
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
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
        )
        return

    # ── Handle: chat (casual conversation) ──────────────────────────────────
    if action == "chat":
        user_states.pop(user_id, None)
        reply = parsed.get("reply", "👍")
        await context.bot.send_message(chat_id=chat_id, text=reply)
        return

    # ── Handle: new_booking ─────────────────────────────────────────────────
    if action == "new_booking":
        new_date = parsed.get("date")
        new_time = parsed.get("time")
        new_time_end = parsed.get("time_end")
        time_pref = parsed.get("time_preference", "after")
        num_people = parsed.get("num_people", 1)
        reasoning = parsed.get("reasoning", "")

        if not new_date:
            user_states.pop(user_id, None)
            await context.bot.send_message(
                chat_id=chat_id,
                text="❌ Could not determine the date. Try again with a specific date."
            )
            return

        # ── No time given — fetch slots and ask user to choose ───────────────
        if not new_time:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"🔍 Checking available slots for {new_date}... (~30 sec)"
            )
            slot_task = asyncio.create_task(
                run_browser_task_async(
                    "fetch_slots_for_new_booking",
                    json.dumps({"new_date": new_date, "num_people": num_people})
                )
            )
            user_states[user_id]["current_task"] = slot_task
            try:
                slot_result = await slot_task
            except asyncio.CancelledError:
                return
            if user_id in user_states:
                user_states[user_id].pop("current_task", None)
            if user_id not in user_states or user_states[user_id].get("cancelled"):
                return
            if "error" in slot_result:
                user_states.pop(user_id, None)
                await context.bot.send_message(chat_id=chat_id, text=f"❌ {slot_result['error']}")
                return
            available_slots = slot_result["slots"]
            slots_display = "\n".join(f"  {i+1}. {s} Uhr" for i, s in enumerate(available_slots))
            user_states[user_id] = {
                "waiting_time_choice": True,
                "action": "new_booking",
                "available_slots": available_slots,
                "params": {
                    "new_date": new_date,
                    "new_time": None,
                    "new_time_end": None,
                    "time_preference": "exact",
                    "num_people": num_people,
                },
                "bookings": bookings,
                "parsed": parsed,
            }
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"📅 Available slots for {new_date}:\n{slots_display}\n\nWhich time works for you?"
            )
            return

        # ── Time is known — go ahead ─────────────────────────────────────────
        time_desc = f"{new_time} Uhr"
        if time_pref == "after":
            time_desc = f"first available after {new_time}"
        elif time_pref == "before":
            time_desc = f"latest before {new_time}"
        elif time_pref == "between":
            time_desc = f"between {new_time} and {new_time_end}"

        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"🆕 Preparing your reservation...\n\n"
                f"📅 Date: {new_date}\n"
                f"🕐 Time: {time_desc}\n"
                f"👥 People: {num_people}\n"
                f"💡 {reasoning}\n\n"
                f"This takes about 60 seconds. Just message me anytime to cancel."
            )
        )

        params = {
            "new_date": new_date,
            "new_time": new_time,
            "new_time_end": new_time_end,
            "time_preference": time_pref,
            "num_people": num_people,
        }

        user_states[user_id] = {
            "executing": True,
            "action": "new booking",
            "parsed": parsed,
            "bookings": bookings,
            "params": params,
        }

        await execute_booking_action(update, context, user_id, "new_booking", params, bookings, parsed)
        return

    # ── Handle: unknown action ──────────────────────────────────────────────
    if action != "reschedule":
        user_states.pop(user_id, None)
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"I understood you want to '{action}', but I don't support that yet."
        )
        return

    # ── Handle: reschedule ──────────────────────────────────────────────────
    if not bookings:
        user_states.pop(user_id, None)
        await context.bot.send_message(chat_id=chat_id, text="❌ No bookings found to reschedule.")
        return

    booking_index = parsed.get("booking_index")
    new_date = parsed.get("new_date")
    new_time = parsed.get("new_time")
    new_time_end = parsed.get("new_time_end")
    time_pref = parsed.get("time_preference", "exact")
    reasoning = parsed.get("reasoning", "")

    if not booking_index or booking_index < 1 or booking_index > len(bookings):
        user_states.pop(user_id, None)
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"❌ Could not match your request to a booking.\nReasoning: {reasoning}"
        )
        return

    selected = bookings[booking_index - 1]

    # ── No time given — fetch slots and ask user to choose ──────────────────
    if not new_time:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"🔍 Checking available slots for {new_date}... (~30 sec)"
        )
        slot_task = asyncio.create_task(
            run_browser_task_async(
                "fetch_slots_for_reschedule",
                json.dumps({"booking_index": booking_index, "new_date": new_date})
            )
        )
        user_states[user_id]["current_task"] = slot_task
        try:
            slot_result = await slot_task
        except asyncio.CancelledError:
            return
        if user_id in user_states:
            user_states[user_id].pop("current_task", None)
        if user_id not in user_states or user_states[user_id].get("cancelled"):
            return
        if "error" in slot_result:
            user_states.pop(user_id, None)
            await context.bot.send_message(chat_id=chat_id, text=f"❌ {slot_result['error']}")
            return
        available_slots = slot_result["slots"]
        slots_display = "\n".join(f"  {i+1}. {s} Uhr" for i, s in enumerate(available_slots))
        user_states[user_id] = {
            "waiting_time_choice": True,
            "action": "reschedule",
            "available_slots": available_slots,
            "params": {
                "booking_index": booking_index,
                "new_date": new_date,
                "new_time": None,
                "new_time_end": None,
                "time_preference": "exact",
                "selected_date": selected["date_str"],
                "selected_time": selected["time_str"],
            },
            "bookings": bookings,
            "parsed": parsed,
        }
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"📅 Available slots for {new_date}:\n{slots_display}\n\nWhich time works for you?"
        )
        return

    # ── Time is known — go ahead ─────────────────────────────────────────────
    time_desc = f"{new_time} Uhr"
    if time_pref == "after":
        time_desc = f"first available after {new_time}"
    elif time_pref == "before":
        time_desc = f"latest before {new_time}"
    elif time_pref == "between":
        time_desc = f"between {new_time} and {new_time_end}"

    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            f"🔄 Rescheduling...\n\n"
            f"📌 Moving booking #{booking_index}:\n"
            f"   FROM: {selected['date_str']} at {selected['time_str']} Uhr\n"
            f"   TO: {new_date}, {time_desc}\n"
            f"💡 {reasoning}\n\n"
            f"This takes about 30-60 seconds.\n"
            f"Just message me anytime to cancel."
        )
    )

    params = {
        "booking_index": booking_index,
        "new_date": new_date,
        "new_time": new_time,
        "new_time_end": new_time_end,
        "time_preference": time_pref,
        "selected_date": selected["date_str"],
        "selected_time": selected["time_str"],
    }

    user_states[user_id] = {
        "executing": True,
        "action": "reschedule",
        "parsed": parsed,
        "bookings": bookings,
        "params": params,
    }

    await execute_booking_action(update, context, user_id, "reschedule", params, bookings, parsed)


async def handle_message(update: Update, context, text_override=None):
    """
    Handle any text message — the main intelligence.
    text_override is used by the voice handler to pass transcribed text.
    """
    user_id = update.message.from_user.id
    text = text_override or (update.message.text or "").strip()

    if not text:
        return

    # ── Check if a task is running and user wants to cancel ─────────────────
    if user_id in user_states and user_states[user_id].get("executing"):
        # interpret_interrupt is generous: "wait", "sotp", "hold on", voice saying
        # anything that sounds like stopping — all treated as a cancel.
        answer = interpret_interrupt(text)
        if answer == "stop":
            # Cancel the running asyncio task — this kills the subprocess immediately
            current_task = user_states[user_id].get("current_task")
            if current_task and not current_task.done():
                current_task.cancel()
            user_states.pop(user_id, None)
            await update.message.reply_text("🛑 Stopped.")
            return
        else:
            state = user_states[user_id]
            await update.message.reply_text(
                f"⏳ Still working on your {state.get('action', 'task')}...\n"
                f"Just message me anytime to cancel."
            )
            return

    # ── Check if waiting for monitor choice ─────────────────────────────────
    if user_id in user_states and user_states[user_id].get("waiting_monitor_choice"):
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
                f"Message me anything to stop."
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
            state = user_states[user_id]
            existing_date = state["params"].get("new_date", "that day")
            existing_time = state["params"].get("new_time", "?")
            existing_pref = state["params"].get("time_preference", "")
            await update.message.reply_text(
                f"Still on {existing_date}, looking for {existing_pref} {existing_time} Uhr.\n\n"
                "What would you like to do?\n"
                "🔍 Monitor — I'll keep checking until a slot opens\n"
                "📅 Try a different time — just tell me (e.g. \"after 20:00\")\n"
                "❌ Or say \"forget it\" to cancel"
            )
            return
        else:
            # choice == "different" — user wants a different date/time
            # Keep context (date, people, booking_index) and re-parse with it
            state = user_states.pop(user_id)
            existing_params = state["params"]
            action = state.get("action", "new_booking")
            bookings = state.get("bookings", [])
            existing_date = existing_params.get("new_date", "")
            existing_people = existing_params.get("num_people", 1)

            # Build a context hint so Claude knows what was already decided
            if action == "reschedule":
                ctx = (f"The user was rescheduling booking #{existing_params.get('booking_index')} "
                       f"to {existing_date}. The slot wasn't available. "
                       f"They are now specifying a different time or date for the same reschedule. "
                       f"If they only mention a time (no date), assume the date is still {existing_date}.")
            else:
                ctx = (f"The user was booking a new slot on {existing_date} for {existing_people} "
                       f"person(s). The slot wasn't available. "
                       f"They are now specifying a different time or date. "
                       f"If they only mention a time (no date), assume the date is still {existing_date}.")

            await update.message.reply_text("🤖 On it...")

            user_states[user_id] = {"executing": True, "action": "processing"}

            async def reparse_and_execute():
                new_parsed = parse_command(text, bookings, context_hint=ctx)
                if not new_parsed or new_parsed.get("action") not in ("new_booking", "reschedule"):
                    user_states.pop(user_id, None)
                    await context.bot.send_message(
                        chat_id=update.effective_chat.id,
                        text="❌ Couldn't understand that. Try again with a specific date/time."
                    )
                    return

                # Build params — inject existing date/people if not returned
                if new_parsed.get("action") == "new_booking":
                    if not new_parsed.get("date"):
                        new_parsed["date"] = existing_date
                    if not new_parsed.get("num_people"):
                        new_parsed["num_people"] = existing_people
                    new_date = new_parsed["date"]
                    new_time = new_parsed.get("time")
                    time_pref = new_parsed.get("time_preference", "after")
                    num_people_parsed = new_parsed.get("num_people", 1)
                    params = {
                        "new_date": new_date, "new_time": new_time,
                        "time_preference": time_pref, "num_people": num_people_parsed,
                        "new_time_end": new_parsed.get("time_end"),
                    }
                else:  # reschedule
                    if not new_parsed.get("new_date"):
                        new_parsed["new_date"] = existing_date
                    params = existing_params.copy()
                    params["new_date"] = new_parsed["new_date"]
                    params["new_time"] = new_parsed.get("new_time", existing_params.get("new_time"))
                    params["time_preference"] = new_parsed.get("time_preference", "after")
                    params["new_time_end"] = new_parsed.get("new_time_end")
                    new_date = params["new_date"]
                    new_time = params.get("new_time")

                # If no time was specified, show the slot picker instead of guessing
                if not new_time:
                    await context.bot.send_message(
                        chat_id=update.effective_chat.id,
                        text=f"🔍 Checking available slots for {new_date}... (~30 sec)"
                    )
                    if action == "reschedule":
                        slot_result = await run_browser_task_async(
                            "fetch_slots_for_reschedule",
                            json.dumps({"booking_index": existing_params.get("booking_index"), "new_date": new_date})
                        )
                    else:
                        slot_result = await run_browser_task_async(
                            "fetch_slots_for_new_booking",
                            json.dumps({"new_date": new_date, "num_people": params.get("num_people", 1)})
                        )
                    if "error" in slot_result:
                        user_states.pop(user_id, None)
                        await context.bot.send_message(
                            chat_id=update.effective_chat.id,
                            text=f"❌ {slot_result['error']}"
                        )
                        return
                    available_slots = slot_result["slots"]
                    slots_display = "\n".join(f"  {i+1}. {s} Uhr" for i, s in enumerate(available_slots))
                    user_states[user_id] = {
                        "waiting_time_choice": True,
                        "action": action,
                        "available_slots": available_slots,
                        "params": params,
                        "bookings": bookings,
                        "parsed": new_parsed,
                    }
                    await context.bot.send_message(
                        chat_id=update.effective_chat.id,
                        text=f"📅 Available slots for {new_date}:\n{slots_display}\n\nWhich time works for you?"
                    )
                    return

                time_desc = new_time
                if params.get("time_preference") == "after":
                    time_desc = f"first available after {new_time}"
                elif params.get("time_preference") == "before":
                    time_desc = f"latest before {new_time}"

                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=f"🔄 Trying {new_date} — {time_desc} Uhr...\nJust message me anytime to cancel."
                )
                await execute_booking_action(update, context, user_id, action, params, bookings, new_parsed)

            task = asyncio.create_task(reparse_and_execute())
            if user_id in user_states:
                user_states[user_id]["current_task"] = task
            return

    # ── Check if waiting for user to pick a time slot ───────────────────────
    if user_id in user_states and user_states[user_id].get("waiting_time_choice"):
        state = user_states[user_id]
        available_slots = state["available_slots"]
        existing_date = state["params"].get("new_date", "")
        action_type = state["action"]
        num_people = state["params"].get("num_people", 1)
        booking_index = state["params"].get("booking_index")

        # ── Step 1: Try to match a time slot directly ────────────────────────
        chosen_time = interpret_time_choice(text, available_slots)

        if not chosen_time:
            # ── Step 2: Check if user is switching to a different DATE ───────
            ctx = (f"User was shown available time slots for {existing_date} "
                   f"and responded with something that isn't a time selection from the list. "
                   f"They may be requesting a completely different date or changing num_people. "
                   f"Parse their message as a {action_type} request. "
                   f"num_people stays {num_people} unless they explicitly change it. "
                   f"If they mention a date, return it. "
                   f"If their message is ONLY about cancelling (stop/wait/nevermind), return action='chat'.")
            new_parsed = parse_command(text, state.get("bookings", []), context_hint=ctx)
            new_date = None
            if new_parsed and new_parsed.get("action") in ("new_booking", "reschedule"):
                new_date = new_parsed.get("date") or new_parsed.get("new_date")
                # Also pick up num_people changes from this parse
                if isinstance(new_parsed.get("num_people"), int):
                    num_people = new_parsed["num_people"]

            if new_date and new_date != existing_date:
                # User wants a different date — re-fetch slots for it
                await update.message.reply_text(
                    f"🔍 Checking available slots for {new_date}... (~30 sec)"
                )
                new_params = state["params"].copy()
                new_params["new_date"] = new_date
                new_params["num_people"] = num_people
                saved_state = state  # capture for closure

                user_states[user_id] = {"executing": True, "action": "processing"}

                async def fetch_new_date_slots(nd=new_date, np=new_params, ss=saved_state,
                                               at=action_type, bi=booking_index, npp=num_people):
                    if at == "reschedule":
                        slot_result = await run_browser_task_async(
                            "fetch_slots_for_reschedule",
                            json.dumps({"booking_index": bi, "new_date": nd})
                        )
                    else:
                        slot_result = await run_browser_task_async(
                            "fetch_slots_for_new_booking",
                            json.dumps({"new_date": nd, "num_people": npp})
                        )
                    if "error" in slot_result:
                        user_states.pop(user_id, None)
                        await context.bot.send_message(
                            chat_id=update.effective_chat.id,
                            text=f"❌ {slot_result['error']}"
                        )
                        return
                    new_slots = slot_result["slots"]
                    slots_display = "\n".join(f"  {i+1}. {s} Uhr" for i, s in enumerate(new_slots))
                    user_states[user_id] = {
                        "waiting_time_choice": True,
                        "action": at,
                        "available_slots": new_slots,
                        "params": np,
                        "bookings": ss.get("bookings", []),
                        "parsed": ss.get("parsed", {}),
                    }
                    await context.bot.send_message(
                        chat_id=update.effective_chat.id,
                        text=f"📅 Available slots for {nd}:\n{slots_display}\n\nWhich time works for you?"
                    )

                task = asyncio.create_task(fetch_new_date_slots())
                if user_id in user_states:
                    user_states[user_id]["current_task"] = task
                return

            # ── Step 3: Check if user wants monitoring ───────────────────────
            if interpret_monitoring_intent(text):
                saved_constraint = state.get("saved_constraint")
                params = state["params"].copy()
                if saved_constraint:
                    params["new_time"] = saved_constraint["time"]
                    params["time_preference"] = saved_constraint["preference"]
                else:
                    params["new_time"] = "00:00"
                    params["time_preference"] = "after"

                action = state["action"]
                bookings = state.get("bookings", [])
                check_interval = 120

                user_states[user_id] = {
                    "monitoring": True,
                    "action": action,
                    "params": params,
                    "bookings": bookings,
                    "check_count": 0,
                }

                constraint_desc = (
                    f"for a slot {saved_constraint['preference']} {saved_constraint['time']} Uhr"
                    if saved_constraint else "for any available slot"
                )
                await update.message.reply_text(
                    f"🔍 Got it — I'll monitor {constraint_desc} on {params['new_date']} "
                    f"and notify you the moment one opens. Checking every 2 min.\n\n"
                    f"Just message me anytime to stop."
                )
                asyncio.create_task(
                    monitor_loop(update, context, user_id, params, check_interval, action)
                )
                return

            # ── Step 4: Check cancel intent — only AFTER understanding fails ─
            if interpret_interrupt(text, context_hint="User was choosing a time slot from a list. "
                                   "Only mark as STOP if they clearly want to cancel — "
                                   "not if they're changing dates or parameters.") == "stop":
                user_states.pop(user_id, None)
                await update.message.reply_text("🛑 Cancelled. Nothing was booked.")
                return

            # ── Step 5: Time constraint (e.g. "before 19:00") ───────────────
            constraint = extract_time_constraint(text)
            slots_display = "\n".join(f"  {i+1}. {s} Uhr" for i, s in enumerate(available_slots))

            if constraint:
                pref = constraint["preference"]
                t = constraint["time"]
                pref_word = {"before": "before", "after": "from", "around": "around", "exact": "at"}.get(pref, pref)
                no_match_line = f"No slots {pref_word} {t} Uhr available."
                user_states[user_id]["saved_constraint"] = constraint
            else:
                no_match_line = "I didn't catch that — please pick a time from the list."

            await update.message.reply_text(
                f"{no_match_line}\n\n"
                f"Available on {existing_date}:\n"
                f"{slots_display}\n\n"
                f"Pick one, or ask me to monitor and I'll check every 2 min."
            )
            return

        # Got a time — build full params and execute
        params = state["params"].copy()
        params["new_time"] = chosen_time
        params["time_preference"] = "exact"
        action = state["action"]
        bookings = state.get("bookings", [])
        parsed = state.get("parsed", {})

        # Check if user also changed num_people in the same message (e.g. "15:00 for 3 people")
        try:
            ctx = (f"User was viewing available time slots for {existing_date} "
                   f"(currently set for {num_people} person(s)) and just picked a time. "
                   f"Check if they ALSO changed num_people. "
                   f"If num_people changed, return it. If only a time was mentioned, that's fine too.")
            extra = parse_command(text, bookings, context_hint=ctx)
            if extra and isinstance(extra.get("num_people"), int) and extra["num_people"] != num_people:
                params["num_people"] = extra["num_people"]
        except Exception:
            pass

        if action == "reschedule":
            await update.message.reply_text(
                f"🔄 Rescheduling to {params['new_date']} at {chosen_time} Uhr...\n"
                f"Just message me anytime to cancel."
            )
        else:
            n = params.get("num_people", 1)
            people_str = f"{n} {'person' if n == 1 else 'people'}"
            await update.message.reply_text(
                f"🆕 Booking {params['new_date']} at {chosen_time} Uhr for {people_str}...\n"
                f"Just message me anytime to cancel."
            )

        user_states[user_id] = {
            "executing": True,
            "action": action,
            "params": params,
            "bookings": bookings,
            "parsed": parsed,
        }

        asyncio.create_task(
            execute_booking_action(update, context, user_id, action, params, bookings, parsed)
        )
        return

    # ── Check if user wants to stop monitoring ───────────────────────────────
    if user_id in user_states and user_states[user_id].get("monitoring"):
        answer = interpret_confirmation(text)

        if answer == "no":
            user_states.pop(user_id, None)
            await update.message.reply_text("🛑 Monitoring stopped. No changes made.")
            return
        else:
            state = user_states[user_id]
            await update.message.reply_text(
                f"🔍 Still monitoring... (checked {state.get('check_count', 0)} times)\n"
                f"Looking for: {state['params']['new_date']}, {state['params']['new_time']}\n\n"
                f"Just message me anytime to stop monitoring."
            )
            return

    # ── New request ──────────────────────────────────────────────────────────
    # Set executing=True IMMEDIATELY — cancel kills the subprocess from second one
    user_states[user_id] = {
        "executing": True,
        "action": "processing",
    }

    await update.message.reply_text("🤖 On it...")

    # Kick off the entire flow as a background task
    asyncio.create_task(process_new_request(update, context, user_id, text))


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
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))

    app.run_polling()


if __name__ == "__main__":
    main()
