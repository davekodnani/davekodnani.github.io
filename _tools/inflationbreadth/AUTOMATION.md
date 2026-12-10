# Release-day automation (Claude scheduled task)

A Claude Code cloud scheduled task updates the page and emails the charts after every CPI and
PCE release. All the logic is in `release.py`. The agent runs it and sends whatever emails it
prepares, so the steps below are the whole job.

## Schedule
`CRON_TZ=America/New_York 31 8 * * 1-5`, plus a backup run at 12:31 (`31 8,12 * * 1-5`).

- **Release days:** `release.py` reads `config/release_calendar.csv` (the BLS and BEA schedules)
  and keeps checking that morning until 11:00 ET.
- **Other weekdays:** it checks once and exits within a minute or two, so a release that moves
  is still picked up.
- **Overdue releases:** if a scheduled release passes without data (for example, a shutdown), it
  keeps checking every morning until the data arrives.

## What the task needs
- **Repository:** `https://github.com/davekodnani/davekodnani.github.io`, with push access to
  `main`. The code is in `_tools/inflationbreadth/`.
- **Connector:** Gmail, to send the emails.
- **Network access** to `download.bls.gov`, `www.bls.gov`, `apps.bea.gov`, `fred.stlouisfed.org`,
  `deveshkodnani.com` and PyPI.
- **Settings in the task prompt**, not in this repo, because the repo is public:
  - `PAGE_PASSWORD`
  - `BLS_CONTACT_EMAIL`: BLS requires a contact email for scripted downloads.
  - `BEA_API_KEY` (optional)
  - the recipients

## Task prompt (template)
Fill in the placeholders when creating the task.

```
You run the release-day update for the inflation breadth page. Work in _tools/inflationbreadth
of the davekodnani.github.io checkout. Do exactly these steps; don't change any code.

1. Setup:
   cd _tools/inflationbreadth
   pip install -q -r requirements.txt
   export PAGE_PASSWORD='<password>' BLS_CONTACT_EMAIL='<email>' BEA_API_KEY='<key>'
   (Keep these exports in every shell command you run below, since each command may start a new shell.)

2. Run:  python3 release.py run --max-minutes 9
   Exit codes: 0 = emails ready, 3 = nothing new (stop here, send nothing), 4 = a release is due
   but not out yet: run the same command again, repeating while it exits 4.
   Any other exit code is an error: go to step 4.

3. For each line "EMAIL_READY <path>" in the output, read that JSON file and send one email with
   the Gmail connector:
     to: <recipient 1>, <recipient 2>
     subject: the "subject" field; htmlBody: the "html" field; body: the "text" field
     attachments: each entry of "attachments" in order, inline, image/png, with its filename
     (the html refers to them as cid:att0, cid:att1, cid:att2).
   After each email is sent, run:  python3 release.py sent --measure <the "measure" field>
   If sending fails, do not run the "sent" command (the next run will retry), and go to step 4.

4. If anything failed, or the output contains lines starting with "NOTICE:", send one short
   plain-text email to <your address> only, with the subject "Inflation breadth automation: needs
   attention" and the relevant output lines (the last 40 lines on failure). Never include the
   password in that email.
```

## Running it locally
- **Everything at once:** `python3 release.py run --until 11:00` does the same steps from
  ~/inflation-tools, using `.env`.
- **One email for testing:** `python3 release.py email --measure cpi` rebuilds one email from the
  current data.
- **Current state:** `python3 release.py status` shows what's published, what's been emailed and
  what's due.
- **Avoid double emails:** local runs don't send email. The emailed record lives in the site repo,
  so if you send one by hand, run `release.py sent --measure ...` afterwards.

## Each year
In the fall, BLS and BEA post next year's schedules. Add those dates to
`config/release_calendar.csv`. If you forget, the task falls back to the usual timing (CPI from
the 9th of the following month, PCE from the 20th) and sends a notice email until the dates are
added.
