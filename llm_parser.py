"""
LLM PARSER — Converts natural language to structured commands
==============================================================
This module takes a human message like:
    "reschedule my July appointment to the first weekend of June, Sunday, after 13"

And returns a structured dictionary like:
    {
        "action": "reschedule",
        "which_booking": "July 2026",
        "new_date": "07.06.2026",
        "new_time": "13:00",
        "time_preference": "after"
    }

It uses the Claude API (Anthropic) to do the "understanding" part.

HOW IT WORKS:
    1. We send your message + your list of current bookings to Claude
    2. Claude understands what you mean (e.g., "first Sunday of June" = 07.06.2026)
    3. Claude returns a JSON object with the exact parameters
    4. Our script uses those parameters to drive the browser

WHAT YOU'LL LEARN:
    - How to call an API (Application Programming Interface)
    - What JSON is and how to parse it
    - How to write a "system prompt" to instruct an LLM
    - How to handle API errors gracefully
"""

import os
import json
    # "json" is Python's built-in module for working with JSON.
    # JSON (JavaScript Object Notation) is a text format for structured data:
    #   {"name": "Maria", "age": 30}
    # It's how computers exchange data — APIs speak JSON.

from datetime import datetime, timedelta

# We use the Anthropic Python SDK to talk to Claude's API
try:
    import anthropic
        # "anthropic" is Anthropic's official Python library.
        # It handles authentication, request formatting, and error handling.
except ImportError:
    print("❌ The 'anthropic' package is not installed.")
    print("   Run: pip install anthropic")
    anthropic = None


def get_client():
    """
    Create an Anthropic API client.
    
    The client is the object we use to send messages to Claude.
    It needs an API key to authenticate (prove who we are).
    
    Returns:
        An anthropic.Anthropic client object, or None if not configured.
    """
    if anthropic is None:
        return None

    api_key = os.environ.get("ANTHROPIC_API_KEY")
        # The API key comes from your .env file, just like the vabali password.
        # You get this key from: https://console.anthropic.com/settings/keys
    
    if not api_key:
        print("❌ ANTHROPIC_API_KEY not found in .env file!")
        print("   1. Go to https://console.anthropic.com/settings/keys")
        print("   2. Create a new API key")
        print("   3. Add to your .env file: ANTHROPIC_API_KEY=sk-ant-...")
        return None

    return anthropic.Anthropic(api_key=api_key)
        # This creates a client object that's ready to send requests.
        # All future API calls will use this client.


def parse_command(user_message, current_bookings=None):
    """
    Send a natural language message to Claude and get back a structured command.
    
    Parameters:
        user_message     — what the user said, e.g., "move my May booking to June 1st"
        current_bookings — list of booking dicts [{"date_str": "03.05.2026", "time_str": "13:40"}, ...]
                          This helps Claude match "my May booking" to the right one.
    
    Returns:
        A dictionary with the parsed command, e.g.:
        {
            "action": "reschedule",
            "booking_index": 5,
            "new_date": "01.06.2026",
            "new_time": "14:00",
            "time_preference": "exact"  # or "after" or "before"
        }
        
        Or None if parsing failed.
    
    NEW PYTHON CONCEPTS:
        - API call: sending a request to a server and getting a response
        - System prompt: instructions that tell the LLM how to behave
        - JSON parsing: converting a text string into a Python dictionary
    """
    client = get_client()
    if not client:
        return None

    # Build the context about current bookings
    # This helps Claude match vague references like "my July appointment"
    today = datetime.now()
    bookings_text = "No bookings available."
    if current_bookings:
        lines = []
        for i, b in enumerate(current_bookings):
            lines.append(f"  [{i + 1}] {b['date_str']} at {b['time_str']} Uhr")
        bookings_text = "\n".join(lines)
            # "\n".join() combines a list of strings with newlines between them.

    # The SYSTEM PROMPT tells Claude what role to play and how to respond.
    # This is the most important part — it determines the quality of the output.
    system_prompt = f"""You are a booking assistant that converts natural language requests 
into structured JSON commands for a vabali spa booking agent.

Today's date is: {today.strftime('%d.%m.%Y')} ({today.strftime('%A')})
Current year: {today.year}

The user's current bookings are:
{bookings_text}

RULES:
1. Always respond with ONLY a valid JSON object — no text before or after it.
2. Dates must be in DD.MM.YYYY format.
3. Times must be in HH:MM format (24-hour, vabali uses 20-min intervals: :00, :20, :40).
4. When the user says "after 13" or "around 14", set time_preference to "after" and new_time to the start.
5. When the user gives an exact time like "14:00", set time_preference to "exact".
6. When the user says "between 15:30 and 16:30", set time_preference to "between", new_time to "15:30", and new_time_end to "16:30". This means ONLY slots within this range are acceptable.
7. Match vague booking references ("my July appointment", "the one on Sunday") to the booking list above.
8. If you can't determine something, set it to null.
9. For "first weekend of June", calculate the actual dates (Saturday/Sunday).
10. Always include the year. Default to {today.year} if not specified.
11. IMPORTANT: Not every message is a booking command! Messages like "thanks", "cool", "super", "ok great", "nice", emoji, or casual chat are just conversation — use the "chat" action. Only use reschedule/new_booking when the user EXPLICITLY asks to book or move something.

SUPPORTED ACTIONS:
- "reschedule" — move an existing booking to a new date/time
- "new_booking" — book a new reservation (user specifies date, time, number of people)
- "view_bookings" — user wants to see their current bookings
- "help" — user is asking what the bot can do, or saying hello
- "chat" — casual conversation, thank you, acknowledgment, or anything that is NOT a booking request

RESPONSE FORMAT — pick the matching action:

For reschedule:
{{
    "action": "reschedule",
    "booking_index": <number 1-N matching the booking list>,
    "booking_date_original": "<DD.MM.YYYY of the booking to move>",
    "new_date": "<DD.MM.YYYY>",
    "new_time": "<HH:MM>",
    "new_time_end": "<HH:MM or null — only used when time_preference is 'between'>",
    "time_preference": "exact" | "after" | "before" | "between",
    "confidence": "high" | "medium" | "low",
    "reasoning": "<brief explanation of how you interpreted the request>"
}}

For new_booking:
{{
    "action": "new_booking",
    "date": "<DD.MM.YYYY>",
    "time": "<HH:MM>",
    "time_end": "<HH:MM or null — only used when time_preference is 'between'>",
    "time_preference": "exact" | "after" | "before" | "between",
    "num_people": <number, default 1>,
    "confidence": "high" | "medium" | "low",
    "reasoning": "<brief explanation of how you interpreted the request>"
}}

For view_bookings:
{{
    "action": "view_bookings",
    "reasoning": "User wants to see their bookings"
}}

For help:
{{
    "action": "help",
    "reasoning": "User is greeting or asking what I can do"
}}

For chat:
{{
    "action": "chat",
    "reply": "<a short friendly response in the same language the user wrote>",
    "reasoning": "User is just chatting, not requesting an action"
}}"""

    # Send the message to Claude
    try:
        print("   🤖 Asking Claude to interpret your message...")
        
        response = client.messages.create(
            model="claude-sonnet-4-20250514",
                # The model to use. claude-sonnet-4-20250514 is fast and smart — perfect
                # for parsing tasks. Cheaper than Opus, still very capable.
            max_tokens=500,
                # Maximum length of Claude's response (in tokens ≈ words).
                # 500 is plenty for a JSON response.
            system=system_prompt,
                # The system prompt — our instructions to Claude.
            messages=[
                {"role": "user", "content": user_message}
                    # The user's message. The API uses a list of messages
                    # (for multi-turn conversations), but we only need one.
            ]
        )
            # client.messages.create() sends the request to Claude's API.
            # It returns a response object containing Claude's reply.

        # Extract the text from Claude's response
        response_text = response.content[0].text
            # response.content is a list of content blocks.
            # [0] gets the first block.
            # .text gets the actual text string.
        
        print(f"   🤖 Claude's interpretation:")
        print(f"      {response_text[:200]}")
            # Show the first 200 characters of the response for debugging.

        # Parse the JSON response
        # Claude might include markdown code fences, so we strip them
        cleaned = response_text.strip()
        if cleaned.startswith("```"):
            # Remove ```json and ``` wrappers
            cleaned = cleaned.split("\n", 1)[1]  # Remove first line (```json)
            cleaned = cleaned.rsplit("```", 1)[0]  # Remove last ``` 
        
        result = json.loads(cleaned)
            # json.loads() converts a JSON string into a Python dictionary.
            # '{"action": "reschedule"}' → {"action": "reschedule"}
            # If the string isn't valid JSON, it throws a ValueError.

        return result

    except json.JSONDecodeError as e:
        print(f"   ❌ Claude's response was not valid JSON: {e}")
        print(f"   Raw response: {response_text[:300]}")
        return None
    except anthropic.APIError as e:
        print(f"   ❌ API error: {e}")
        return None
    except Exception as e:
        print(f"   ❌ Unexpected error calling Claude API: {e}")
        return None


def interpret_confirmation(user_message):
    """
    Use Claude to determine if a message means "yes" or "no".
    
    This handles any natural language confirmation:
        "sounds good" → yes
        "nah forget it" → no
        "lass mal machen" → yes
        "hmm actually no" → no
        "👍" → yes
        "da, davai" → yes
    
    Returns:
        "yes", "no", or "unclear"
    """
    client = get_client()
    if not client:
        return "unclear"

    try:
        response = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=10,
                # Very short — we only need one word back.
            system=(
                "The user was asked to confirm or cancel an action. "
                "Interpret their response. Reply with ONLY one word: "
                "yes, no, or unclear. Nothing else."
            ),
            messages=[
                {"role": "user", "content": user_message}
            ]
        )

        answer = response.content[0].text.strip().lower()
        
        if "yes" in answer:
            return "yes"
        elif "no" in answer:
            return "no"
        else:
            return "unclear"

    except Exception:
        return "unclear"


def interpret_monitor_choice(user_message):
    """
    Use Claude to determine if the user wants to:
    - "monitor": keep checking until a slot opens
    - "different": try a different date/time instead
    - "done": neither — user is satisfied or wants to stop
    - "unclear": can't tell
    """
    client = get_client()
    if not client:
        return "unclear"

    try:
        response = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=10,
            system=(
                "The user was told a time slot is not available. "
                "They were offered two options: "
                "1) keep monitoring/checking until the slot opens up, "
                "2) try a different date or time. "
                "But they might also want NEITHER — they're done, satisfied, "
                "or just want to stop (e.g. 'thanks', 'all good', 'neither', 'never mind', 'forget it'). "
                "Interpret their response. Reply with ONLY one word: "
                "monitor, different, done, or unclear. Nothing else."
            ),
            messages=[
                {"role": "user", "content": user_message}
            ]
        )

        answer = response.content[0].text.strip().lower()

        if "monitor" in answer:
            return "monitor"
        elif "different" in answer:
            return "different"
        elif "done" in answer:
            return "done"
        else:
            return "unclear"

    except Exception:
        return "unclear"


def find_best_time_slot(available_slots, preferred_time, preference="after", time_end=None):
    """
    Given a list of available time slots and a preference, find the best match.
    
    Parameters:
        available_slots  — list of time strings: ["09:00", "09:20", "13:40", "14:00", ...]
        preferred_time   — the user's preferred time: "13:00"
        preference       — "exact", "after", "before", or "between"
        time_end         — upper bound for "between" preference: "16:30"
    
    Returns:
        The best matching time slot string, or None if no match.
    """
    if not available_slots:
        return None

    if preference == "exact":
        if preferred_time in available_slots:
            return preferred_time
        return None
    
    elif preference == "between":
        # User wants a slot between preferred_time and time_end (inclusive)
        end = time_end or preferred_time  # fallback if no end specified
        candidates = [s for s in available_slots if preferred_time <= s <= end]
        if candidates:
            return min(candidates)  # earliest within the range
        return None
    
    elif preference == "after":
        candidates = [s for s in available_slots if s >= preferred_time]
        if candidates:
            return min(candidates)
        return None
    
    elif preference == "before":
        candidates = [s for s in available_slots if s <= preferred_time]
        if candidates:
            return max(candidates)
        return None

    return None


# ============================================================
# DEMO / TEST MODE
# ============================================================
# You can run this file directly to test the parsing:
#   python llm_parser.py "reschedule my May booking to June 1st around 14"

if __name__ == "__main__":
    import sys
    from dotenv import load_dotenv
    load_dotenv()

    if len(sys.argv) < 2:
        print("Usage: python llm_parser.py \"your natural language command\"")
        print("Example: python llm_parser.py \"move my July booking to Sunday June 8th after 13\"")
        sys.exit(0)

    # Fake bookings for testing
    test_bookings = [
        {"date_str": "22.03.2026", "time_str": "13:40"},
        {"date_str": "29.03.2026", "time_str": "13:40"},
        {"date_str": "05.04.2026", "time_str": "13:40"},
        {"date_str": "12.04.2026", "time_str": "13:40"},
        {"date_str": "03.05.2026", "time_str": "13:40"},
    ]

    message = " ".join(sys.argv[1:])
    print(f"\n📝 Your message: \"{message}\"")
    print(f"📋 Current bookings:")
    for b in test_bookings:
        print(f"   {b['date_str']} at {b['time_str']}")

    result = parse_command(message, test_bookings)

    if result:
        print(f"\n✅ Parsed command:")
        print(json.dumps(result, indent=2))
            # json.dumps() converts a dictionary back to a pretty-printed JSON string.
            # indent=2 adds nice formatting with 2-space indentation.
    else:
        print("\n❌ Failed to parse command")
