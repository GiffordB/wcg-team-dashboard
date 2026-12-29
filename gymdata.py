"""
Shared constants, database schema, and helper functions used by both
app.py (the dashboard website) and scraper.py (the score fetcher).
"""

import os
import sqlite3
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
# On Render, DB_PATH points at the mounted persistent disk (see render.yaml)
# so the roster and meet history survive deploys and spin-down/wake cycles.
# Local dev has no such disk, so it falls back to a file next to the code.
DB_PATH = Path(os.environ.get("DB_PATH", BASE_DIR / "team.db"))

# World Class Gymnastics and Cheerleading (Florida) on mymeetscores.com.
# mymeetscores redesigned the site in late 2026 - the old `.pl` pages
# (team.pl?teamid=, gymnast.pl?gymnastid=) now 302 to these `.php` ones with
# a differently-shaped page (see scraper.py for the parsing rewrite that
# followed).
TEAM_ID = "164893"
TEAM_URL = f"https://mymeetscores.com/team.php?id={TEAM_ID}"


def gymnast_url(gymnast_id):
    return f"https://mymeetscores.com/gymnast.php?id={gymnast_id}"


# "Optional" here means USAG JO Levels 6-10, plus the Xcel divisions this
# gym treats as part of its optional team (Gold, Platinum, Diamond) - not
# the lower Xcel tiers (Bronze/Silver) or compulsory JO levels 1-5.
OPTIONAL_LEVELS = {"6", "7", "8", "9", "10", "XG", "XP", "XD"}

# Coaching-hierarchy order for sorting/grouping - most advanced first: JO
# levels descending (10 down to 6), then the Xcel tiers this gym runs
# alongside them, also most-advanced-first (Diamond, Platinum, Gold,
# Silver, Bronze). Silver/Bronze aren't part of the current optional
# roster (see OPTIONAL_LEVELS) but can still show up in a gymnast's older
# meet history (see athlete.html's Full History by Level), so they're
# listed here too rather than falling into level_sort_key's alphabetical
# fallback for anything outside this list.
LEVEL_ORDER = ["10", "9", "8", "7", "6", "XD", "XP", "XG", "XS", "XB"]

EVENTS = ["vault", "bars", "beam", "floor"]
EVENT_LABELS = {"vault": "Vault", "bars": "Bars", "beam": "Beam", "floor": "Floor"}


def level_sort_key(level):
    try:
        return (0, LEVEL_ORDER.index(level))
    except ValueError:
        return (1, level or "")


def get_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    # WAL mode lets page views keep reading while the scraper is mid-write -
    # without it, the gunicorn worker running a many-gymnast scrape (now a
    # real HTTP round-trip per gymnast, taking well over a minute) would
    # make every other request wait on SQLite's rollback-journal write lock,
    # on top of them already waiting for a free worker (see render.yaml's
    # --workers).
    db.execute("PRAGMA journal_mode = WAL")
    return db


def init_db():
    """Create tables if they don't already exist. Safe to run every startup."""
    db = get_db()
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS gymnasts (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            level TEXT,
            level_override TEXT,
            team TEXT,
            source TEXT NOT NULL DEFAULT 'manual',
            active INTEGER NOT NULL DEFAULT 1,
            sidelined INTEGER NOT NULL DEFAULT 0,
            added_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS meets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            gymnast_id TEXT NOT NULL REFERENCES gymnasts(id),
            meet_id TEXT,
            meet_date TEXT NOT NULL,
            meet_name TEXT NOT NULL,
            meet_url TEXT,
            team TEXT,
            session TEXT,
            level TEXT NOT NULL,
            division TEXT,
            vault REAL, vault_place TEXT,
            bars REAL, bars_place TEXT,
            beam REAL, beam_place TEXT,
            floor REAL, floor_place TEXT,
            aa REAL, aa_place TEXT,
            scraped_at TEXT NOT NULL,
            UNIQUE(gymnast_id, meet_id)
        );

        CREATE TABLE IF NOT EXISTS scrape_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ran_at TEXT NOT NULL,
            status TEXT NOT NULL,
            gymnasts_scraped INTEGER,
            meets_found INTEGER,
            message TEXT
        );
        """
    )

    # Migration: level_override and sidelined were added after the table
    # already existed in production - CREATE TABLE IF NOT EXISTS above is a
    # no-op there, so add any missing columns by hand.
    existing_columns = {row["name"] for row in db.execute("PRAGMA table_info(gymnasts)")}
    if "level_override" not in existing_columns:
        db.execute("ALTER TABLE gymnasts ADD COLUMN level_override TEXT")
    if "sidelined" not in existing_columns:
        db.execute("ALTER TABLE gymnasts ADD COLUMN sidelined INTEGER NOT NULL DEFAULT 0")

    db.commit()
    db.close()


if __name__ == "__main__":
    init_db()
    print(f"Initialized {DB_PATH}")
