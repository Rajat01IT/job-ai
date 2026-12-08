# auto-job-applier

A local Python 3.11+ job discovery dashboard. It reads a resume, checks configured public feeds and public Greenhouse/Lever board endpoints for postings from the last 24 hours, scores fit with an OpenAI-compatible LLM, and keeps a deduplicated manual-review queue in SQLite.

> **Safe by design:** `dry_run` is enabled by default. This project does not submit applications, sign in to ATS accounts, bypass CAPTCHA/login walls, or claim that a queued job was applied. Review each listing and submit it yourself on the employer's website. The dashboard's **Mark as Applied** button only records your own confirmation.

## Setup on Windows

Open PowerShell in this project folder:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit `.env` and set `LLM_API_KEY`, `LLM_BASE_URL`, and `LLM_MODEL`. Keep `.env` private; it is not intended for source control.

Put a selectable-text resume PDF at `data\resume.pdf`, then create the structured profile:

```powershell
python main.py --parse-resume
```

Set target roles, locations, and public feed/board identifiers in `config.yaml`. For example, `greenhouse_boards` accepts Greenhouse board slugs and `lever_boards` accepts Lever site names. `feeds` accepts public RSS/Atom URLs. Empty lists mean no sources are configured, so add sources before expecting listings.

## Launch the dashboard

```powershell
python main.py --serve-app
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The dashboard is bound to localhost only. Choose a report date or All time, review each queued job, and use the provided link to open the employer's listing. The buttons copy your editable cover note or record that you manually applied. The resume panel can re-parse the PDF, and the settings panel updates the configured score threshold and daily review cap.

To run a first check from the command line:

```powershell
python main.py --run-daily --dry-run
```

or use **Run Daily Job Check Now** in the dashboard. The run fetches only jobs with a parseable posting date within the previous 24 hours, filters by configured titles/locations/remote preference, checks each source's `robots.txt`, applies request delays and retries, and excludes normalized URLs and company/title/location duplicates already present in `data\seen_jobs.sqlite`.

The project does not submit automatically regardless of `dry_run`. The setting is retained in run reporting as an explicit safety indicator; queueing and manual confirmation are the only application-related operations.

## Windows Task Scheduler (daily run)

1. Complete setup above and verify `python main.py --run-daily --dry-run` succeeds interactively.
2. Open **Task Scheduler** → **Create Basic Task**. Name it `Auto Job Applier Daily Check` and choose **Daily**.
3. Set **Action** to **Start a program**. Use the full path to `python.exe`, for example `C:\Users\you\auto-job-applier\.venv\Scripts\python.exe`.
4. Set **Add arguments** to `main.py --run-daily --dry-run` and **Start in** to the project folder (the directory containing `main.py`).
5. In task properties, enable **Run whether user is logged on or not** only if the machine can access the internet and the local `.env` remains protected. Review task history and `data\seen_jobs.sqlite` regularly.

Task Scheduler executes a check; it does not keep the dashboard open. Start the dashboard separately when you want to view reports.

## Data and configuration

- `data/profile.json`: structured resume-derived profile. Inspect and correct it before use; matching does not guarantee fit.
- `data/seen_jobs.sqlite`: all discovered job records, scores, statuses, notes, run dates and daily run summaries.
- `config.yaml`: source configuration, matching threshold, queue cap, rate delay, and default-safe `dry_run`.
- `.env`: local LLM credentials and endpoint configuration.

A missing resume is not replaced with a fake PDF; the project includes instructions in `data/README.txt`. Resume text and the structured profile are sent to the LLM endpoint configured in `.env` for parsing and job matching. Review that provider's data handling terms before use. Local resume/profile files and the database are excluded by `.gitignore` to reduce accidental sharing. Use a text-based PDF because image-only resumes need OCR, which is not enabled. Logs report failed sources and scoring errors; a failed LLM score is retained with status `failed` and will not be automatically retried as a fresh listing.

## Production upgrade

The upgraded application also provides:

- PDF/DOCX resume upload and multiple locally stored resume versions.
- Editable structured profiles and deterministic resume parsing fallback.
- Weighted explainable matching with a deterministic fallback.
- Tailored PDF/DOCX resumes, cover letters, recruiter messages, introductions, and unknown-answer flags.
- Public RSS, Greenhouse, Lever, and Ashby connector support.
- SQLite persistence for preferences, source status, applications, status history, automation logs, notifications, and daily runs.
- FIND JOBS, ASSISTED APPLY, and AUTHORIZED AUTO APPLY modes.
- Authorization checks that require explicit mode selection and block excluded roles, locations, companies, and approval rules.
- A Playwright persistent-browser infrastructure. Browser automation only opens/fills according to future portal adapters; no portal adapter currently submits automatically.
- APScheduler in-app daily scheduling and a separate `--run-scheduler` process.
- A responsive local dashboard with Overview, Resume, Discovery, Matching, Applications, Automation, and Settings sections.

## Environment variables

- `LLM_API_KEY`: OpenAI-compatible provider secret.
- `LLM_BASE_URL`: Provider API base URL, for example `https://api.openai.com/v1`.
- `LLM_MODEL`: JSON-capable model identifier.
- `LLM_API_CONSENT=true`: Explicitly enables resume/job text transmission to the configured provider. Leave `false` to use deterministic fallback parsing/matching.

## Daily automation commands

```powershell
# One-shot discovery, matching, and safe queueing
python main.py --run-daily --dry-run

# Long-running scheduler using config.yaml daily_schedule_* values
python main.py --run-scheduler

# Dashboard and in-app APScheduler
python main.py --serve-app
```

Browser automation setup, when implementing a permitted portal adapter:

```powershell
python -m playwright install chromium
```

## Supported sources and limitations

Supported public sources: RSS/Atom feeds, Greenhouse board slugs or JSON URLs, Lever board names or JSON URLs, and Ashby board names or API URLs. LinkedIn, Indeed, Naukri, Wellfound, Internshala, and other login/paywall/CAPTCHA protected platforms are not automatically scraped. Official APIs or explicit permitted integrations must be used.

No real ATS submission adapter or submitted-confirmation verifier is claimed yet. The application deliberately defaults to FIND JOBS, does not submit in any other mode, and no browser flow bypasses CAPTCHA, OTP, MFA, login walls, or consent prompts. Portal-specific adapters require verified selectors, confirmation parsing, and tests with mocked application pages.
