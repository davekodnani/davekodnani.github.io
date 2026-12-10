"""Release-day runner for the inflation-breadth page: CPI and PCE.

Run by the Claude scheduled task (see AUTOMATION.md); also works locally.

  python3 release.py run [--until 11:00] [--max-minutes N]
  python3 release.py sent --measure cpi|pce     # record that a release email went out
  python3 release.py status
  python3 release.py email --measure cpi|pce    # rebuild one email from current data (testing)

run
  1. Decides which measures are due today: config/release_calendar.csv (BLS and BEA schedules),
     plus any measure whose scheduled release has passed without new data (e.g. a shutdown).
     Past the calendar's last date it falls back to the usual timing (CPI from the 9th of the
     following month, PCE from the 20th) and prints a NOTICE asking for next year's dates.
  2. Checks BLS and BEA for a month newer than the one last published. On a due day it keeps
     checking every --interval seconds until --until (ET); on other days it checks once, which
     still catches a release that moves.
  3. If either source has new data: fetches it, rebuilds, publishes the page (encrypted) and
     commits the data to the site repo.
  4. For each measure whose newest month hasn't been emailed (data/raw/emailed.json), renders
     its three spending-weighted charts (12-month, 6- and 3-month annualized) and writes
     data/output/email/<measure>.json, then prints "EMAIL_READY <path>".
  Exit codes: 0 = emails ready; 3 = nothing to send; 4 = still waiting (only with --max-minutes,
  when that limit is hit before --until); 1 = error.

Settings come from the environment (or .env when run locally): PAGE_PASSWORD, BLS_CONTACT_EMAIL,
optional BEA_API_KEY. Recipients are not stored here: the repo is public.
"""
import argparse
import hashlib
import json
import os
import sys
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

import cpi
import pce_breadth as pb

ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parent
CALENDAR = ROOT / "config" / "release_calendar.csv"
EMAILED = pb.RAW / "emailed.json"
EMAIL_DIR = pb.OUT / "email"
PAGE_URL = "https://deveshkodnani.com/inflationbreadth/"
THRESHOLD = 3
HORIZONS = [(12, "12-month"), (6, "6-month annualized"), (3, "3-month annualized")]

MEASURES = {
    "cpi": {
        "label": "CPI", "meta": pb.RAW / "cpi_meta.json", "csv": pb.OUT / "cpi_breadth_3pct.csv",
        "noun": "CPI components", "first_day": 9,
        "note": "Note: Measures price increases, not spending growth; each of the 45 CPI components is weighted "
                "by its share of consumer spending (BLS relative importance). 12-month changes are not seasonally "
                "adjusted; 3- and 6-month changes are seasonally adjusted. October 2025 is interpolated (no data "
                "were collected during the 2025 government shutdown).",
        "source": "Source: U.S. Bureau of Labor Statistics, CPI-U price indexes and relative importance weights; "
                  "calculations over the 45 components used in the Cleveland Fed median CPI.",
    },
    "pce": {
        "label": "PCE", "meta": pb.RAW / "meta.json", "csv": pb.OUT / "pce_breadth_3pct.csv",
        "noun": "PCE categories", "first_day": 20,
        "note": "Note: Measures price increases, not spending growth; each of the 177 detailed PCE categories is "
                "weighted by its share of consumer spending.",
        "source": "Source: U.S. Bureau of Economic Analysis, PCE price indexes and spending by type of product "
                  "(Tables 2.4.4U and 2.4.5U); calculations over the 177 detailed PCE categories used in the "
                  "Dallas Fed trimmed mean.",
    },
}


def log(msg):
    pb.log(msg)


def notice(msg):
    print(f"NOTICE: {msg}", flush=True)


def month_add(m, k):
    return (pd.Timestamp(m + "-01") + pd.DateOffset(months=k)).strftime("%Y-%m")


def published(m):
    f = MEASURES[m]["meta"]
    return json.loads(f.read_text())["latest_month"] if f.exists() else "0000-00"


def emailed():
    return json.loads(EMAILED.read_text()) if EMAILED.exists() else {}


# ---------------------------------------------------------------- when is a release due?

def due(m, today):
    """True if new data for measure m is expected today (or overdue)."""
    have = published(m)
    cal = pd.read_csv(CALENDAR, dtype=str)
    cal = cal[cal.measure == m]
    if len(cal) and today.isoformat() <= cal.date.max():
        past = cal[cal.date <= today.isoformat()]
        return bool(len(past)) and have < past.data_month.max()
    # Past the calendar: usual timing. Data for month M come out in M+1.
    notice(f"{m.upper()} release calendar has no dates after {cal.date.max() if len(cal) else 'none'}; "
           f"add next year's dates to config/release_calendar.csv (using usual timing until then)")
    this = today.strftime("%Y-%m")
    return have < month_add(this, -2) or (have < month_add(this, -1) and today.day >= MEASURES[m]["first_day"])


def calendar_check(today):
    cal = pd.read_csv(CALENDAR, dtype=str)
    for m in MEASURES:
        last = cal[cal.measure == m].date.max()
        if isinstance(last, str) and (pd.Timestamp(last) - pd.Timestamp(today)).days < 45:
            notice(f"{m.upper()} release calendar ends {last}; add next year's dates to config/release_calendar.csv")


# ---------------------------------------------------------------- is there new data?

def check_cpi(before):
    """Fetch CPI if the BLS file changed. True if it now holds a month newer than `before`."""
    meta = json.loads(MEASURES["cpi"]["meta"].read_text()) if MEASURES["cpi"]["meta"].exists() else {}
    lm = requests.head(cpi.BULK, headers={"User-Agent": cpi.contact()}, timeout=30).headers.get("Last-Modified")
    if meta and lm == meta.get("bls_last_modified"):
        return False
    log(f"BLS file changed ({lm}); fetching CPI")
    return cpi.fetch()["latest_month"] > before  # cpi.fetch raises if the newest month is incomplete


def check_pce(before):
    """('new' | 'revised' | None) for BEA relative to the published PCE data."""
    latest, rev = pb.bea_state()
    if latest > before:
        return "new"
    return "revised" if pb.is_new(latest, rev, pb.cached_meta()) else None


# ---------------------------------------------------------------- charts and email

def render_charts(m, month):
    import matplotlib
    matplotlib.use("Agg")
    import charts
    charts._font()
    spec = MEASURES[m]
    df = pd.read_csv(spec["csv"], index_col=0)
    through = pd.Timestamp(month).strftime("%B %Y")
    out = []
    for h, _ in HORIZONS:
        s = df[f"{h}m_weighted"].dropna()
        s.index = pd.to_datetime(s.index)
        avg = s[pb.AVG_WINDOW[0]:pb.AVG_WINDOW[1]].mean()
        title = (f"Share of {spec['noun']} with {charts.HORIZON_LABEL[f'{h}m']} price increases "
                 f"at or above {THRESHOLD} percent, weighted by spending")
        footer = [spec["note"], f"{spec['source']} Data through {through}.", "Chart: Devesh Kodnani"]
        f = EMAIL_DIR / f"{m}_breadth_{h}m_spending_{THRESHOLD}pct_{month}.png"
        charts._plot(s["2000":], avg, title, {"latest_month": month}, f, footer=footer, dpi=150)
        out.append(f)
    return out


def write_email(m):
    import gate
    EMAIL_DIR.mkdir(parents=True, exist_ok=True)
    spec = MEASURES[m]
    df = pd.read_csv(spec["csv"], index_col=0)
    month, prev = df.index[-1], df.index[-2]
    if month != published(m):
        raise RuntimeError(f"{m} breadth CSV ends {month} but data run through {published(m)}; rebuild first")
    files = render_charts(m, month)
    name = lambda mm, fmt="%B %Y": pd.Timestamp(mm).strftime(fmt)
    pct = lambda v: int(v + 0.5)
    rows = [(n, pct(df.loc[month, f"{h}m_weighted"]), pct(df.loc[prev, f"{h}m_weighted"])) for h, n in HORIZONS]
    pw = gate.password()
    intro = f"The inflation breadth dashboard has been updated with the {name(month)} {spec['label']}."
    lead = f"Share of {spec['noun']} with price increases at or above {THRESHOLD}%, weighted by spending shares:"
    html = (f"<p>{intro}</p><p><a href=\"{PAGE_URL}\">{PAGE_URL}</a><br>Password: <b>{pw}</b></p><p>{lead}</p><ul>"
            + "".join(f"<li>{n}: <b>{v}%</b> ({name(prev, '%B')}: {p}%)</li>" for n, v, p in rows) + "</ul>"
            + "".join(f'<p><img src="cid:att{i}" alt="{n} chart" width="640" style="max-width:100%;height:auto"></p>'
                      for i, (_, n) in enumerate(HORIZONS)))
    text = (f"{intro}\n\n{PAGE_URL}\nPassword: {pw}\n\n{lead}\n"
            + "\n".join(f"- {n}: {v}% ({name(prev, '%B')}: {p}%)" for n, v, p in rows) + "\n\nCharts are attached.")
    manifest = {
        "measure": m, "month": month,
        "subject": f"Inflation breadth dashboard updated: {name(month)} {spec['label']}",
        "html": html, "text": text,
        "attachments": [{"path": str(f), "filename": f.name, "mimeType": "image/png", "inline": True,
                         "sha256": hashlib.sha256(f.read_bytes()).hexdigest()} for f in files],
    }
    path = EMAIL_DIR / f"{m}.json"
    path.write_text(json.dumps(manifest, indent=2))
    return path


# ---------------------------------------------------------------- commands

def pull_state():
    """Local runs only: adopt newer published data and the email record from the site repo,
    so a laptop run after the cloud task neither republishes stale data nor re-sends email."""
    import shutil
    if pb.IN_SITE:
        return False
    pb.sync_site()
    adopted = False
    tools = pb.SITE / pb.TOOLS_DIR
    groups = {"cpi": ["data/raw/cpi_meta.json", "data/raw/cpi_bls.csv"],
              "pce": ["data/raw/meta.json", "data/raw/prices_U20404.csv", "data/raw/nominal_U20405.csv"]}
    for m, files in groups.items():
        remote = tools / files[0]
        if remote.exists() and json.loads(remote.read_text())["latest_month"] > published(m):
            for f in files:
                if (tools / f).exists():
                    shutil.copy2(tools / f, ROOT / f)
            adopted = True
            log(f"adopted {m.upper()} {published(m)} from the site repo")
    remote = tools / "data/raw/emailed.json"
    if remote.exists():
        theirs, mine = json.loads(remote.read_text()), emailed()
        merged = {m: max(theirs.get(m, ""), mine.get(m, "")) for m in MEASURES}
        EMAILED.write_text(json.dumps(merged, indent=2) + "\n")
    return adopted


def run(until, interval, max_minutes):
    adopted = pull_state()
    now = datetime.now(ET)
    today = now.date()
    calendar_check(today)
    before = {m: published(m) for m in MEASURES}
    waiting = {m for m in MEASURES if due(m, today)}
    log(f"published: CPI {before['cpi']}, PCE {before['pce']}; due today: {sorted(waiting) or 'none'}")
    deadline = datetime.combine(today, until, ET)
    stop = min(deadline, now + pd.Timedelta(minutes=max_minutes)) if max_minutes else deadline

    changed, pce_status = set(), None
    while True:
        for m in sorted(set(MEASURES) - changed):
            try:
                if m == "cpi" and check_cpi(before["cpi"]):
                    changed.add("cpi")
                elif m == "pce":
                    pce_status = check_pce(before["pce"])
                    if pce_status:
                        changed.add("pce")
            except Exception as e:
                log(f"  {m.upper()} check failed: {e!r}")
        if not (waiting - changed) or datetime.now(ET) >= stop:
            break
        time.sleep(interval)

    for m in changed:
        log(f"{m.upper()}: new data" + (" (revision only)" if m == "pce" and pce_status == "revised" else ""))
    if "pce" in changed:
        pb.fetch_all()
    if changed:
        pb.build()
        os.environ.setdefault("PUBLISH_WAIT_MIN", "6")
        pb.publish()
    elif adopted:
        pb.build()  # refresh local outputs to match the data adopted from the site repo

    sent = emailed()
    ready = []
    for m in MEASURES:
        if published(m) > sent.get(m, "0000-00"):
            path = write_email(m)
            print(f"EMAIL_READY {path}", flush=True)
            ready.append(path)
    if ready:
        return 0
    still = waiting - changed
    if still and datetime.now(ET) < deadline:
        log(f"still waiting for {sorted(still)}; run again")
        return 4
    if still:
        log(f"no new {', '.join(s.upper() for s in sorted(still))} data by {until:%H:%M} ET")
    return 3


def mark_sent(m):
    pull_state()
    sent = emailed()
    sent[m] = published(m)
    EMAILED.write_text(json.dumps(sent, indent=2) + "\n")
    pb.commit_files([EMAILED.relative_to(ROOT)], f"Inflation breadth: {m.upper()} {sent[m]} email sent")
    log(f"recorded {m.upper()} {sent[m]} as emailed")


def status():
    today = datetime.now(ET).date()
    sent = emailed()
    for m in MEASURES:
        print(f"{m.upper()}: published {published(m)}, emailed {sent.get(m)}, due today: {due(m, today)}")
    calendar_check(today)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--until", default="11:00", help="stop waiting at this time ET (HH:MM)")
    r.add_argument("--interval", type=float, default=20, help="seconds between checks")
    r.add_argument("--max-minutes", type=float, default=0, help="return (exit 4) after this long if still waiting")
    for name in ("sent", "email"):
        sub.add_parser(name).add_argument("--measure", choices=list(MEASURES), required=True)
    sub.add_parser("status")
    a = ap.parse_args()
    for d in (pb.RAW, pb.OUT, pb.CHARTS):
        d.mkdir(parents=True, exist_ok=True)
    if a.cmd == "run":
        sys.exit(run(datetime.strptime(a.until, "%H:%M").time(), a.interval, a.max_minutes))
    if a.cmd == "sent":
        mark_sent(a.measure)
    elif a.cmd == "email":
        print(f"EMAIL_READY {write_email(a.measure)}")
    elif a.cmd == "status":
        status()


if __name__ == "__main__":
    main()
