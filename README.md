# Ujire Rubber Price WhatsApp Notification System

Automated, zero-server monitoring system that checks daily rubber prices at the Rubber Society, Ujire (`https://thecanarapost.com/todays-rubber-price-ujire/`) and sends formatted WhatsApp alerts via [PingWA](https://pingwa.dev) whenever a new publication date appears.

Runs entirely on **GitHub Actions** with JSON persistence in Git (`data/state.json` and `data/history.json`)—no local machine, dedicated server, paid database, or paid subscription required.

---

## Features

- **Resilient HTML Scraping (`scraper.py`)**: Extracts the latest and previous publication dates and all six rubber grades (`1X`, `4`, `5`, `Lot`, `S-I`, `S-II`) from both multi-paragraph and `<br/>`-separated layouts, tolerating inconsistent whitespace and multiple date formats.
- **Strict Validation**: Validates all six positive prices before sending; never invents fake or hardcoded fallback prices.
- **PingWA Integration (`notifier.py`)**: Sends alerts via `POST https://pingwa.dev/v1/notify` with `Authorization: Bearer <PINGWA_API_KEY>`, deterministic `Idempotency-Key` per publication date, and strict adherence to PingWA's 1,024-character message limit.
- **Duplicate Prevention & State (`monitor.py`, `data/state.json`, `data/history.json`)**:
  - Sends at most **one** WhatsApp notification per publication date (even if prices are unchanged from the previous day).
  - Updates `data/state.json` and `data/history.json` **only after** PingWA accepts the request (`200`/`201`/`202`).
  - Commits and pushes state/history in GitHub Actions **only when contents change**.
- **Quota Protection**: Enforces a configurable monthly notification limit capped at `<= 30` (including manual test notifications) and respects any lower account/daily quota reported by PingWA (`GET /v1/me`, `402`, `429`).
- **Safe CLI Modes**:
  - `python monitor.py` — Check, compare, notify once for a new date, and persist state.
  - `python monitor.py --dry-run` — Scrape, compare, and preview the WhatsApp message without calling PingWA or modifying state.
  - `python monitor.py --test-notify` — Send a single test WhatsApp message and count it toward the monthly quota.

---

## Project Structure

```text
.
├── .github/
│   └── workflows/
│       └── monitor.yml        # Scheduled (*/5 * * * *) + manual GitHub Actions workflow
├── data/
│   ├── history.json           # Historical daily rubber prices
│   └── state.json             # Last notified date and UTC monthly quota counters
├── tests/
│   ├── test_monitor.py        # Orchestration, duplicate prevention, quota, CLI mode tests
│   ├── test_notifier.py       # Formatting, headers, idempotency, PingWA error handling
│   └── test_scraper.py        # Date parsing, 6-grade extraction, invalid HTML & network errors
├── .env.example               # Example environment variables for local usage
├── .gitignore
├── config.py                  # Configuration constants and env var loader
├── monitor.py                 # CLI entry point and state/quota orchestration
├── notifier.py                # PingWA client and WhatsApp message formatter
├── requirements.txt           # Python dependencies (requests, beautifulsoup4, pytest)
├── scraper.py                 # Webpage fetcher, parser, validator, and comparator
└── README.md
```

---

## 1. Obtain a PingWA API Key

1. On your phone, send `join agent` via WhatsApp to `+48797882513` (or open `https://wa.me/48797882513?text=join%20agent`).
2. PingWA replies immediately with your API key (`pw_...`).
3. Keep this key secret—never commit it to Git or print it in logs.

---

## 2. Local Setup & Running Tests

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

Run the automated test suite (external HTTP calls are mocked):

```bash
pytest -v
```

Preview the live scraped prices and formatted WhatsApp message without sending anything:

```bash
python monitor.py --dry-run
```

Optional local test notification (requires `PINGWA_API_KEY` in your shell environment and consumes 1 message from your monthly quota):

```bash
# Linux/macOS
export PINGWA_API_KEY="pw_your_key"
python monitor.py --test-notify

# Windows PowerShell
$env:PINGWA_API_KEY="pw_your_key"
python monitor.py --test-notify
```

---

## 3. GitHub Deployment Guide

### Step 1: Create a GitHub Repository and Push Code

1. Create a new **Public** repository on GitHub (recommended so you do not exhaust the private-repo free runner minute limit—see [Operational Limits](#4-operational-limits--important-notes)).
2. Push this project to your GitHub repository:

```bash
git init
git add .
git commit -m "feat: initial Ujire rubber price WhatsApp monitor"
git branch -M main
git remote add origin https://github.com/<your-username>/<your-repo>.git
git push -u origin main
```

### Step 2: Add GitHub Secrets (and Optional Variables)

1. Open your GitHub repository → **Settings** → **Secrets and variables** → **Actions**.
2. Under **Secrets** → **Repository secrets**, click **New repository secret**:
   - **Name**: `PINGWA_API_KEY`
   - **Secret**: your `pw_...` API key from PingWA
3. *(Optional)* Under **Variables** → **Repository variables**, you can add:
   - **Name**: `MONTHLY_NOTIFICATION_LIMIT`
   - **Value**: any integer from `1` to `30` (defaults to `30`; values above `30` are automatically clamped to `30`).

### Step 3: Enable GitHub Actions & Permissions

1. Go to your repository's **Actions** tab and enable workflows if prompted.
2. Verify write permissions under **Settings** → **Actions** → **General** → **Workflow permissions** (the workflow also declares `permissions: contents: write` explicitly, which allows the workflow to commit updates to `data/state.json` and `data/history.json`).

### Step 4: Verify & Trigger Your First Notification

1. Open **Actions** → **Ujire Rubber Price Monitor**.
2. Click **Run workflow** → choose `mode`:
   - Select **`dry-run`** first to verify scraping and message formatting in the workflow logs without sending a WhatsApp message.
   - Select **`test-notify`** (optional) to send one manual test WhatsApp message and verify delivery on your phone.
   - Select **`monitor`** to trigger your first live price check and send today's rubber price notification (and persist `data/state.json` and `data/history.json`).
3. After the `monitor` run completes, verify that:
   - You received the WhatsApp message on your phone.
   - A commit from `github-actions[bot]` updated `data/state.json` and `data/history.json`.
   - Running `monitor` again skips sending with `Already notified for <date>`.

---

## 4. Operational Limits & Important Notes

- **GitHub Actions Scheduling Delays**:
  GitHub Actions `cron: '*/5 * * * *'` is best-effort, not a real-time timer. Scheduled runs are queued on shared runners and commonly experience delays of several minutes (and occasionally 15+ minutes during high load, or dropped runs during outages).
- **Free Runner Usage Limits**:
  - **Public repositories**: Standard GitHub-hosted runners (`ubuntu-latest`) are **free with unlimited minutes**.
  - **Private repositories**: GitHub Free includes **2,000 minutes/month**. A workflow running every 5 minutes executes ~8,640 times/month (~20–30s per run = ~2,880–4,320 minutes/month), which **will exceed** the 2,000-minute free quota. Use a **public** repository (your API key remains safely hidden in GitHub Secrets) or increase the cron interval if the repository must be private.
- **Public Repository 60-Day Inactivity Restriction**:
  GitHub automatically disables scheduled (`cron`) workflows in public repositories if there are **no commits or activity for 60 consecutive days**. Normal daily price commits to `data/state.json` keep the repo active, but if rubber trading pauses for >60 days, re-enable the workflow manually from the **Actions** tab.
- **PingWA Message Quotas**:
  - PingWA's Free tier includes **30 messages/month** (resetting on the 1st of each month in **UTC**) and a default **20 messages/day** UTC cap.
  - Because `monitor.py` sends at most 1 alert per publication date and `monthly_limit` is capped at `<= 30` (including `--test-notify` calls), a normal month of daily updates fits within the free tier. Avoid excessive `--test-notify` runs so daily price alerts are not blocked.
  - Ordinary workflow or scraping failures never trigger WhatsApp notifications and never overwrite `data/state.json`.
