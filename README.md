# 🧖 Vabali Spa Booking Agent

An automation tool that helps you manage your vabali spa reservations.

## What this does (current version)

- Opens a real browser you can watch
- Logs into your vabali account
- Finds your existing bookings
- (Coming soon) Reschedules bookings automatically
- (Coming soon) Monitors for available slots and books them
- (Coming soon) Telegram bot interface

## Setup Guide (Step by Step)

### 1. Install Python

Check if you already have Python:
```
python3 --version
```
You need Python 3.9 or higher. If not installed:
- **Mac**: `brew install python` (if you have Homebrew) or download from python.org
- **Windows**: Download from https://www.python.org/downloads/ — check "Add to PATH" during install
- **Linux**: `sudo apt install python3 python3-pip`

### 2. Create a project folder and copy the files

Put all the project files in a folder, e.g., `~/vabali-agent/`

### 3. Install the required packages

Open your terminal, navigate to the project folder, and run:

```
# Navigate to the project folder
cd ~/vabali-agent

# Install Python packages
pip install -r requirements.txt

# Install browser binaries (Playwright needs to download Chromium)
playwright install chromium
```

**What just happened?**
- `pip install` downloaded two Python libraries from the internet
- `playwright install chromium` downloaded a Chromium browser that Playwright will control

### 4. Set up your credentials

```
# Copy the example file
cp .env.example .env

# Edit it with your real credentials
# On Mac/Linux:
nano .env
# On Windows:
notepad .env
```

Fill in your vabali email and password, then save.

### 5. Run it!

**First time — Discover mode** (explore the page):
```
python3 vabali_agent.py discover
```
This opens the browser so you can see what the booking page looks like.
Take note of button labels, form fields, etc.

**Reschedule mode**:
```
python3 vabali_agent.py reschedule
```

## How it works (for learning)

```
You type a command in terminal
        ↓
Python script starts
        ↓
Playwright opens a real browser (you can see it!)
        ↓
Script navigates to vabali.de
        ↓
Script fills in your login credentials
        ↓
Script reads your bookings from the page
        ↓
Script performs the reschedule actions
```

## Key Python concepts used in this project

| Concept | What it means | Example in our code |
| --- | --- | --- |
| `import` | Load a library | `import time` |
| `def` | Define a function | `def login(page):` |
| `f-string` | Insert variables in text | `f"Hello {name}"` |
| `try/except` | Handle errors gracefully | `try: ... except: ...` |
| `with` | Auto-cleanup pattern | `with sync_playwright() as pw:` |
| `.env` file | Store secrets safely | `VABALI_EMAIL=...` |

## Troubleshooting

**"playwright: command not found"**
→ Run: `python3 -m playwright install chromium`

**"No module named playwright"**
→ Run: `pip install playwright`

**"Missing credentials" error**
→ Make sure you created `.env` (not just `.env.example`) and filled it in

**Browser opens but login fails**
→ Run `discover` mode first, take screenshots, and share them so we can adjust the selectors

## Project structure

```
vabali-agent/
├── .env.example      ← Template for your secrets
├── .env              ← Your actual secrets (YOU create this, never commit it)
├── .gitignore        ← Tells git to ignore .env and screenshots
├── requirements.txt  ← Python packages to install
├── vabali_agent.py   ← The main script (start reading here!)
├── screenshots/      ← Auto-created, debug screenshots go here
└── README.md         ← This file
```

## Next steps (our roadmap)

1. ✅ Project setup + discover mode
2. 🔲 Adjust selectors after seeing the real page
3. 🔲 Complete reschedule flow
4. 🔲 Add "book a new slot" feature
5. 🔲 Add periodic slot monitoring (check every X minutes)
6. 🔲 Add Telegram bot interface
