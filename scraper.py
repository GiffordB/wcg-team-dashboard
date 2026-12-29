"""
Fetches the World Class Gymnastics optional team's scores from
mymeetscores.com and saves them into team.db, so the coach's dashboard
always has fresh data without anyone typing scores in by hand.

Run it by hand any time:
    ./venv/bin/python scraper.py --force

Two things happen on every run:
  1. Roster bootstrap - fetch the team's roster page (one request) and
     auto-add any gymnast mymeetscores currently has flagged "active" for
     this team at an optional level (see gymdata.OPTIONAL_LEVELS), if she
     isn't already in the `gymnasts` table. This only ever ADDS - it never
     removes or reactivates anyone, so a gymnast the coach has taken off
     the roster (see app.py's Manage Roster page) stays off even though
     she still shows up there. A gymnast who's joined but hasn't competed
     yet won't appear on the team page at all (mymeetscores only lists
     gymnasts with at least one recorded score), so she has to be added by
     hand on that same page.
  2. Per-gymnast scrape - for every currently active gymnast, fetch her own
     results page and upsert her full meet history.

In production this runs on a schedule via the app's own `/internal/scrape`
route (see README.md), hit by a free external scheduler at both 12:00 and
13:00 UTC and both 21:00 and 22:00 UTC, Friday/Saturday/Sunday, October-June
- those four UTC times cover 8:00am and 5:00pm America/New_York across both
sides of the March daylight-saving switch, and every run checks the
*current* Eastern clock so only two of the four firings ever actually
scrape (the DST-safe window check below), no mid-season schedule edit
needed. The month/weekday/hour check happens here in code, not just in
however the external scheduler is configured, so a broader schedule just
costs a few no-op HTTP hits instead of scraping outside the real season.

Politeness: with ~40+ athletes this now adds up to more requests per run
than the original single-gymnast version, so each gymnast fetch is spaced
out by a short delay (see REQUEST_DELAY_SECONDS) rather than firing them
all at once. It identifies itself with a real contact address in the
User-Agent rather than pretending to be a browser or a search engine.
"""

import argparse
import json
import re
import sys
import time
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

from gymdata import OPTIONAL_LEVELS, TEAM_URL, get_db, gymnast_url, init_db

USER_AGENT = (
    "TeamGymnasticsDashboard/1.0 "
    "(coach roster tracker for one gym; non-commercial; contact: giffordb@mac.com)"
)

LOCAL_TZ = ZoneInfo("America/New_York")
SCRAPE_TIMES = [(8, 0), (17, 0)]  # 8:00am and 5:00pm local
SCRAPE_WINDOW_MINUTES = 20
SCRAPE_MONTHS = {10, 11, 12, 1, 2, 3, 4, 5, 6}  # October - June
SCRAPE_WEEKDAYS = {4, 5, 6}  # Mon=0 ... Fri=4, Sat=5, Sun=6

REQUEST_DELAY_SECONDS = 1.0


def in_scrape_window(now=None):
    """True if it's currently a legitimate scrape time: October-June,
    Friday/Saturday/Sunday, and within 20 minutes of 8am or 5pm
    America/New_York (see module docstring)."""
    now = now or datetime.now(LOCAL_TZ)
    if now.month not in SCRAPE_MONTHS or now.weekday() not in SCRAPE_WEEKDAYS:
        return False
    for hour, minute in SCRAPE_TIMES:
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if abs((now - target).total_seconds()) <= SCRAPE_WINDOW_MINUTES * 60:
            return True
    return False


def fetch_html(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as response:
        return response.read().decode("utf-8", errors="replace")


def extract_js_var(html, var_name):
    """mymeetscores (redesigned late 2026) is a client-rendered site - each
    page embeds its data as `var NAME = {...};` or `var NAME = [...];` in a
    <script> tag rather than server-rendering HTML tables, so parsing means
    pulling that one assignment out and feeding it to json.loads rather
    than walking a DOM. Matches across newlines; non-greedy up to the
    statement-ending `;` right before a newline, since the JSON blobs
    themselves never contain a bare `;\n`."""
    m = re.search(r"var\s+" + re.escape(var_name) + r"\s*=\s*(\{.*?\}|\[.*?\])\s*;\s*\n", html, re.S)
    if not m:
        return None
    return json.loads(m.group(1))


def parse_event_cell(meet, event):
    """Each event in a meetHistory entry is either absent/None (she didn't
    compete it) or {"score": float, "place": str}."""
    cell = meet.get(event)
    if not cell:
        return None, None
    return cell.get("score"), cell.get("place")


def parse_meet_date(raw):
    """'Mar 6, 2026' -> '2026-03-06'. The rest of the app stores and
    compares meet dates as ISO strings (see app.py's date.fromisoformat
    calls), unlike the old site which already rendered them that way."""
    return datetime.strptime(raw, "%b %d, %Y").date().isoformat()


def parse_meets(data, gymnast_id):
    """`data` is the parsed `GYMNAST` JS variable from a gymnast's profile
    page - meetHistory is her full history, newest and oldest mixed in no
    guaranteed order. Only "completed" entries have real scores; mymeetscores
    now also lists upcoming/scheduled meets here with nothing to show yet."""
    meets = []
    for meet in data.get("meetHistory") or []:
        if meet.get("status") != "completed":
            continue
        vault, vault_place = parse_event_cell(meet, "vault")
        bars, bars_place = parse_event_cell(meet, "bars")
        beam, beam_place = parse_event_cell(meet, "beam")
        floor, floor_place = parse_event_cell(meet, "floor")
        aa, aa_place = parse_event_cell(meet, "aa")

        meet_id = meet.get("meet_id")
        meet_id = str(meet_id) if meet_id is not None else f"{meet.get('date')}::{meet.get('meet')}::{meet.get('level')}"

        meets.append(
            {
                "gymnast_id": gymnast_id,
                "meet_id": meet_id,
                "meet_date": parse_meet_date(meet["date"]),
                "meet_name": meet.get("meet"),
                "meet_url": f"https://mymeetscores.com/meet-results.php?id={meet['meet_id']}" if meet.get("meet_id") is not None else None,
                "team": meet.get("team"),
                "session": meet.get("session"),
                "level": meet.get("level"),
                "division": meet.get("division"),
                "vault": vault, "vault_place": vault_place,
                "bars": bars, "bars_place": bars_place,
                "beam": beam, "beam_place": beam_place,
                "floor": floor, "floor_place": floor_place,
                "aa": aa, "aa_place": aa_place,
            }
        )
    return meets


def bootstrap_roster():
    """Auto-add newly-appearing optional-level gymnasts mymeetscores
    currently flags "active" on the team roster. Never removes or
    reactivates anyone - existing rows (active or not) are left exactly as
    they are."""
    html = fetch_html(TEAM_URL)
    team = extract_js_var(html, "TEAM")
    candidates = team["gymnasts"] if team else []

    now = datetime.utcnow().isoformat(timespec="seconds")

    db = get_db()
    added = 0
    for c in candidates:
        if c.get("status") != "active" or c.get("level") not in OPTIONAL_LEVELS:
            continue
        gymnast_id = str(c["gymnast_id"])
        exists = db.execute("SELECT 1 FROM gymnasts WHERE id = ?", (gymnast_id,)).fetchone()
        if exists:
            continue
        db.execute(
            """
            INSERT INTO gymnasts (id, name, level, source, active, added_at)
            VALUES (?, ?, ?, 'auto', 1, ?)
            """,
            (gymnast_id, c["name"], c["level"], now),
        )
        added += 1
    db.commit()
    db.close()
    return added


def scrape_gymnast(gymnast_id):
    """Fetch and save one gymnast's full meet history. Returns the number
    of meets found (not just newly-added - re-scraping the same meets is
    normal and expected)."""
    html = fetch_html(gymnast_url(gymnast_id))
    data = extract_js_var(html, "GYMNAST")
    name = data.get("name") if data else None
    team = data.get("team") if data else None
    meets = parse_meets(data, gymnast_id) if data else []

    now = datetime.utcnow().isoformat(timespec="seconds")
    db = get_db()

    if name:
        # `meets` is in whatever order the page displayed (newest-first, in
        # practice) - not guaranteed, so pick the level by max date rather
        # than assuming a position.
        current_level = max(meets, key=lambda m: m["meet_date"])["level"] if meets else None
        db.execute(
            """
            UPDATE gymnasts SET name = ?, team = ?,
                level = COALESCE(?, level)
            WHERE id = ?
            """,
            (name, team, current_level, gymnast_id),
        )

    for meet in meets:
        db.execute(
            """
            INSERT INTO meets (
                gymnast_id, meet_id, meet_date, meet_name, meet_url, team,
                session, level, division,
                vault, vault_place, bars, bars_place,
                beam, beam_place, floor, floor_place, aa, aa_place,
                scraped_at
            ) VALUES (
                :gymnast_id, :meet_id, :meet_date, :meet_name, :meet_url, :team,
                :session, :level, :division,
                :vault, :vault_place, :bars, :bars_place,
                :beam, :beam_place, :floor, :floor_place, :aa, :aa_place,
                :scraped_at
            )
            ON CONFLICT(gymnast_id, meet_id) DO UPDATE SET
                vault = excluded.vault, vault_place = excluded.vault_place,
                bars = excluded.bars, bars_place = excluded.bars_place,
                beam = excluded.beam, beam_place = excluded.beam_place,
                floor = excluded.floor, floor_place = excluded.floor_place,
                aa = excluded.aa, aa_place = excluded.aa_place,
                scraped_at = excluded.scraped_at
            """,
            {**meet, "scraped_at": now},
        )

    db.commit()
    db.close()
    return len(meets)


def log_run(status, gymnasts_scraped=None, meets_found=None, message=None):
    db = get_db()
    db.execute(
        """
        INSERT INTO scrape_log (ran_at, status, gymnasts_scraped, meets_found, message)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            datetime.utcnow().isoformat(timespec="seconds"),
            status,
            gymnasts_scraped,
            meets_found,
            message,
        ),
    )
    db.commit()
    db.close()


def run(force=False):
    init_db()

    if not force and not in_scrape_window():
        print("Outside the Fri/Sat/Sun 8am/5pm America/New_York, Oct-June scrape window - skipping (use --force to override).")
        return 0

    try:
        added = bootstrap_roster()
    except Exception as exc:  # noqa: BLE001 - a bootstrap failure shouldn't block scraping the existing roster
        added = 0
        print(f"Roster bootstrap failed (continuing with existing roster): {exc}", file=sys.stderr)

    db = get_db()
    active = db.execute("SELECT id, name FROM gymnasts WHERE active = 1 ORDER BY name").fetchall()
    db.close()

    total_meets = 0
    errors = []
    for i, gymnast in enumerate(active):
        try:
            total_meets += scrape_gymnast(gymnast["id"])
        except Exception as exc:  # noqa: BLE001 - one bad page shouldn't stop the rest of the roster
            errors.append(f"{gymnast['name']} ({gymnast['id']}): {exc}")
        if i < len(active) - 1:
            time.sleep(REQUEST_DELAY_SECONDS)

    status = "ok" if not errors else "partial"
    log_run(
        status,
        gymnasts_scraped=len(active),
        meets_found=total_meets,
        message="; ".join(errors) if errors else None,
    )
    print(
        f"Scraped {len(active)} active gymnasts ({added} newly added to roster), "
        f"{total_meets} meet-rows processed."
    )
    if errors:
        print(f"{len(errors)} gymnast(s) failed: {'; '.join(errors)}", file=sys.stderr)
    return 0 if not errors else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--force", action="store_true",
        help="Scrape now regardless of the 8am/5pm schedule window (for manual runs).",
    )
    args = parser.parse_args()
    sys.exit(run(force=args.force))
