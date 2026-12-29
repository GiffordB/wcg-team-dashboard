"""
World Class Gymnastics - Optional Team Dashboard
--------------------------------------------------
A coach-facing view of every gymnast on the optional team (USAG JO Levels
6-10, plus the Xcel Gold/Platinum/Diamond tiers this gym runs alongside
them): who's at what level, how they did at their last meet, and how this
season is trending for each of them. All the meet data comes from
scraper.py, which pulls it from each gymnast's public mymeetscores.com
results page - this app just reads what's already in team.db and renders it.

The roster itself (who counts as "current") is a mix of automatic and
manual: scraper.py auto-adds anyone competing at an optional level who's
had a recent meet, but a gymnast who's joined without competing yet, or
who's left despite old meets still showing up in mymeetscores' history,
has to be added or removed by hand on the Manage Roster page.

Shape of this file:
  1. Setup & constants
  2. Small data-shaping helpers (turning rows of meet results into the
     numbers/series each page needs)
  3. Routes - one per page
"""

import os
from datetime import date, datetime

from flask import Flask, abort, jsonify, redirect, render_template, request, url_for

import charts
import scraper
from gymdata import (
    EVENT_LABELS,
    EVENTS,
    get_db,
    init_db,
    level_sort_key,
)

app = Flask(__name__)

GYM_NAME = "World Class Gymnastics"
BRAND_INITIALS = "WCG"
SCRAPE_SECRET = os.environ.get("SCRAPE_SECRET")
ADMIN_SECRET = os.environ.get("ADMIN_SECRET")

EVENT_COLORS = {
    "vault": "#3f8fce",
    "bars": "#d9498f",
    "beam": "#b8790f",
    "floor": "#159873",
}
AA_COLOR = "#f5f5f7"

app.jinja_env.globals.update(
    gym_name=GYM_NAME,
    brand_initials=BRAND_INITIALS,
    event_labels=EVENT_LABELS,
    event_colors=EVENT_COLORS,
    events=EVENTS,
)


@app.template_filter("place_class")
def place_class(place):
    """'1T' -> 'gold', '2' -> 'silver', '3T' -> 'bronze', else ''."""
    if not place:
        return ""
    digits = "".join(ch for ch in place if ch.isdigit())
    if digits == "1":
        return "gold"
    if digits == "2":
        return "silver"
    if digits == "3":
        return "bronze"
    return ""


@app.template_filter("season_label")
def season_label(meet_date):
    """'2023-10-27' -> '2023-24' - which September-August season a meet
    date falls in. Used on meet tables so a level that spans two seasons
    (not unusual - a gymnast can compete a level into the fall of the next
    one) still reads clearly on the full-history-by-level view."""
    d = date.fromisoformat(meet_date)
    start_year = d.year if d.month >= 9 else d.year - 1
    return f"{start_year}-{str(start_year + 1)[2:]}"


# ---------------------------------------------------------------------
# Data-shaping helpers
# ---------------------------------------------------------------------
def active_gymnasts(db):
    return db.execute(
        "SELECT * FROM gymnasts WHERE active = 1 ORDER BY name"
    ).fetchall()


def effective_level(gymnast):
    """The level to actually show/group by. `level` is whatever her most
    recently scraped meet says; `level_override` is the coach's manual
    correction for when that's stale or unknowable - most commonly right
    after a level-up, when she's training the new level but the site has
    no meet at it yet to detect it from. The override always wins."""
    return gymnast["level_override"] or gymnast["level"]


app.jinja_env.globals["effective_level"] = effective_level


def meets_for(db, gymnast_id):
    return db.execute(
        "SELECT * FROM meets WHERE gymnast_id = ? ORDER BY meet_date ASC, id ASC",
        (gymnast_id,),
    ).fetchall()


def season_bounds(today=None):
    """The gym season runs September 1 - August 31, not the calendar year."""
    today = today or date.today()
    if today.month >= 9:
        return date(today.year, 9, 1), date(today.year + 1, 8, 31)
    return date(today.year - 1, 9, 1), date(today.year, 8, 31)


def last_season_bounds(today=None):
    """The season right before whatever season_bounds currently returns -
    always a full year back, regardless of whether today falls in one."""
    start, end = season_bounds(today)
    return date(start.year - 1, start.month, start.day), date(end.year - 1, end.month, end.day)


def current_season_meets(meets):
    start, end = season_bounds()
    return [m for m in meets if start <= date.fromisoformat(m["meet_date"]) <= end]


def last_season_meets(meets):
    start, end = last_season_bounds()
    return [m for m in meets if start <= date.fromisoformat(m["meet_date"]) <= end]


def clean_event_score(value):
    """A 0.000 on an individual event means she scratched it - not a real
    score - so treat it as missing everywhere event scores get aggregated
    or charted. The raw meet tables still show the real 0.000 on record."""
    if value is None or value == 0:
        return None
    return value


def summary_stats(meets_list):
    aa_scores = [m["aa"] for m in meets_list if m["aa"] is not None]
    stats = {
        "meet_count": len(meets_list),
        "best_aa": max(aa_scores) if aa_scores else None,
        "avg_aa": round(sum(aa_scores) / len(aa_scores), 3) if aa_scores else None,
        "latest": meets_list[-1] if meets_list else None,
    }
    for event in EVENTS:
        vals = [clean_event_score(m[event]) for m in meets_list]
        vals = [v for v in vals if v is not None]
        stats[f"best_{event}"] = max(vals) if vals else None
    return stats


def chart_date_labels(meets_list):
    return [m["meet_date"][5:] for m in meets_list]


def aa_trend_chart(meets_list):
    categories = chart_date_labels(meets_list)
    series = [{"name": "All-Around", "color": AA_COLOR, "values": [m["aa"] for m in meets_list]}]
    return charts.line_chart(categories, series)


def event_trend_chart(meets_list):
    categories = chart_date_labels(meets_list)
    series = [
        {
            "name": EVENT_LABELS[event],
            "color": EVENT_COLORS[event],
            "values": [clean_event_score(m[event]) for m in meets_list],
            "slug": event,
        }
        for event in EVENTS
    ]
    return charts.line_chart(categories, series, y_min=0)


def team_roster_rows(db):
    """One row per active gymnast: her current level, latest meet, and her
    current-season stats, grouped by level in coaching order."""
    rows = []
    for gymnast in active_gymnasts(db):
        meets = meets_for(db, gymnast["id"])
        stats = summary_stats(current_season_meets(meets))
        level = effective_level(gymnast) or "?"
        # Level Best pools every meet ever recorded at this level (any
        # season) - her career-best at this level vs. how she's doing this
        # season. Last Season Best is the same idea but scoped to last
        # season (any level) instead of to her current level.
        level_stats = summary_stats([m for m in meets if m["level"] == level])
        last_season_stats = summary_stats(last_season_meets(meets))
        rows.append(
            {
                "id": gymnast["id"],
                "name": gymnast["name"],
                "level": level,
                "sidelined": bool(gymnast["sidelined"]),
                "latest": meets[-1] if meets else None,
                "season_meet_count": stats["meet_count"],
                "season_best_aa": stats["best_aa"],
                "level_best": {
                    **{event: level_stats[f"best_{event}"] for event in EVENTS},
                    "aa": level_stats["best_aa"],
                },
                "last_season_best": {
                    **{event: last_season_stats[f"best_{event}"] for event in EVENTS},
                    "aa": last_season_stats["best_aa"],
                },
            }
        )

    grouped = {}
    for row in rows:
        grouped.setdefault(row["level"], []).append(row)
    for level_rows in grouped.values():
        # Sidelined gymnasts sort to the bottom of their level, not mixed
        # in with who's actually competing right now.
        level_rows.sort(key=lambda r: (r["sidelined"], r["name"]))

    return sorted(grouped.items(), key=lambda kv: level_sort_key(kv[0]))


def manage_roster_rows(db):
    """Active gymnasts grouped by level, in the same most-advanced-first
    order as the Team Roster page, plus a separate flat list of removed
    gymnasts - kept out of the level groups so each one only shows the
    current active roster, not who used to be there. Sidelined gymnasts
    stay in their level group but sort to the bottom of it."""
    all_gymnasts = db.execute("SELECT * FROM gymnasts ORDER BY name").fetchall()
    grouped = {}
    removed = []
    for g in all_gymnasts:
        if not g["active"]:
            removed.append(g)
            continue
        level = effective_level(g) or "?"
        grouped.setdefault(level, []).append(g)
    for rows in grouped.values():
        rows.sort(key=lambda r: (r["sidelined"], r["name"]))
    levels = sorted(grouped.items(), key=lambda kv: level_sort_key(kv[0]))
    return levels, removed


def last_scrape_status(db):
    return db.execute("SELECT * FROM scrape_log ORDER BY id DESC LIMIT 1").fetchone()


# ---------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------
@app.route("/")
def team_roster():
    db = get_db()
    levels = team_roster_rows(db)
    total_active = sum(len(rows) for _, rows in levels)
    all_levels = [lvl for lvl, _ in levels]

    level_filter = request.args.get("level")
    if level_filter:
        levels = [(lvl, rows) for lvl, rows in levels if lvl == level_filter]

    db.close()
    return render_template(
        "roster.html",
        levels=levels,
        total_active=total_active,
        all_levels=all_levels,
        level_filter=level_filter,
    )


@app.route("/athlete/<gymnast_id>")
def athlete(gymnast_id):
    db = get_db()
    gymnast = db.execute("SELECT * FROM gymnasts WHERE id = ?", (gymnast_id,)).fetchone()
    if not gymnast:
        db.close()
        abort(404)

    meets = meets_for(db, gymnast_id)
    season_meets = current_season_meets(meets)
    stats = summary_stats(season_meets)
    # Her actual most recent meet, period - not season-scoped like `stats`,
    # since a new season can (and right now, for the whole team, does)
    # start with nothing logged yet, and the "Latest Meet" card should
    # still show her real latest result rather than going empty.
    latest = meets[-1] if meets else None
    db.close()

    # Full history, filterable by level (cumulative across every season at
    # that level, not just the current one) - defaults to whatever level
    # her most recent meet was at, since that's guaranteed to have data
    # (her current level_override might not, if she hasn't competed at it
    # yet - the badge up top still shows that, this tab just can't).
    levels = sorted({m["level"] for m in meets}, key=level_sort_key)
    default_level = meets[-1]["level"] if meets else None
    selected_level = request.args.get("level") or default_level
    level_meets = [m for m in meets if m["level"] == selected_level] if selected_level else []
    level_stats = summary_stats(level_meets)

    # The top trend charts' "All Time" view - unlike the Full History by
    # Level section below, this always tracks her current effective level
    # (not whatever level that section's own filter buttons happen to be
    # on), for a gymnast repeating a level across seasons who wants one
    # continuous trend line instead of just this season's in-progress one.
    current_level = effective_level(gymnast) or default_level
    current_level_meets = [m for m in meets if m["level"] == current_level] if current_level else []

    return render_template(
        "athlete.html",
        gymnast=gymnast,
        stats=stats,
        latest=latest,
        recent_meets=list(reversed(season_meets[-8:])),
        aa_chart=aa_trend_chart(season_meets) if season_meets else None,
        event_chart=event_trend_chart(season_meets) if season_meets else None,
        has_any_meets=bool(meets),
        current_level=current_level,
        alltime_aa_chart=aa_trend_chart(current_level_meets) if current_level_meets else None,
        alltime_event_chart=event_trend_chart(current_level_meets) if current_level_meets else None,
        levels=levels,
        selected_level=selected_level,
        level_stats=level_stats,
        level_meets=list(reversed(level_meets)),
        level_aa_chart=aa_trend_chart(level_meets) if level_meets else None,
        level_event_chart=event_trend_chart(level_meets) if level_meets else None,
    )


@app.route("/roster")
def manage_roster():
    db = get_db()
    levels, removed = manage_roster_rows(db)
    db.close()
    return render_template(
        "manage_roster.html",
        levels=levels,
        removed=removed,
        error=request.args.get("error"),
        message=request.args.get("message"),
    )


def _check_admin_secret(form):
    if not ADMIN_SECRET:
        return "Roster changes are disabled until ADMIN_SECRET is configured on the server."
    if form.get("passcode") != ADMIN_SECRET:
        return "Wrong coach passcode."
    return None


@app.route("/roster/add", methods=["POST"])
def add_gymnast():
    error = _check_admin_secret(request.form)
    if error:
        return redirect(url_for("manage_roster", error=error))

    gymnast_id = request.form.get("gymnast_id", "").strip()
    name = request.form.get("name", "").strip()
    if not gymnast_id or not gymnast_id.isdigit():
        return redirect(url_for("manage_roster", error="Enter a numeric mymeetscores gymnast ID."))
    if not name:
        return redirect(url_for("manage_roster", error="Enter a name."))

    db = get_db()
    existing = db.execute("SELECT active FROM gymnasts WHERE id = ?", (gymnast_id,)).fetchone()
    if existing:
        db.execute("UPDATE gymnasts SET active = 1, name = ? WHERE id = ?", (name, gymnast_id))
        db.commit()
        db.close()
        return redirect(url_for("manage_roster", message=f"{name} is back on the roster."))

    db.execute(
        "INSERT INTO gymnasts (id, name, source, active, added_at) VALUES (?, ?, 'manual', 1, ?)",
        (gymnast_id, name, datetime.utcnow().isoformat(timespec="seconds")),
    )
    db.commit()
    db.close()

    try:
        scraper.scrape_gymnast(gymnast_id)
    except Exception:  # noqa: BLE001 - she's still added even if the first scrape fails
        pass

    return redirect(url_for("manage_roster", message=f"Added {name}."))


@app.route("/roster/<gymnast_id>/deactivate", methods=["POST"])
def deactivate_gymnast(gymnast_id):
    error = _check_admin_secret(request.form)
    if error:
        return redirect(url_for("manage_roster", error=error))

    db = get_db()
    db.execute("UPDATE gymnasts SET active = 0 WHERE id = ?", (gymnast_id,))
    db.commit()
    db.close()
    return redirect(url_for("manage_roster", message="Removed from the active roster."))


@app.route("/roster/<gymnast_id>/sideline", methods=["POST"])
def set_sidelined(gymnast_id):
    """Sidelined is for someone still on the team but not currently
    competing (sitting out a meet, between levels, etc.) - unlike
    deactivate/remove, she stays in her level group on both roster pages,
    just sorted to the bottom and shown dimmed."""
    error = _check_admin_secret(request.form)
    if error:
        return redirect(url_for("manage_roster", error=error))

    sidelined = request.form.get("sidelined") == "1"
    db = get_db()
    gymnast = db.execute("SELECT name FROM gymnasts WHERE id = ?", (gymnast_id,)).fetchone()
    if not gymnast:
        db.close()
        return redirect(url_for("manage_roster", error="No such gymnast."))
    db.execute("UPDATE gymnasts SET sidelined = ? WHERE id = ?", (1 if sidelined else 0, gymnast_id))
    db.commit()
    db.close()

    if sidelined:
        return redirect(url_for("manage_roster", message=f"Sidelined {gymnast['name']}."))
    return redirect(url_for("manage_roster", message=f"{gymnast['name']} is back in the active group."))


@app.route("/roster/<gymnast_id>/set-level", methods=["POST"])
def set_level_override(gymnast_id):
    """Manually correct a gymnast's displayed level - most commonly right
    after a level-up, when the scraper has no meet at the new level yet to
    detect it from. Leave the field blank to clear the override and go
    back to whatever the scraper detects."""
    error = _check_admin_secret(request.form)
    if error:
        return redirect(url_for("manage_roster", error=error))

    level = request.form.get("level_override", "").strip() or None
    db = get_db()
    gymnast = db.execute("SELECT name FROM gymnasts WHERE id = ?", (gymnast_id,)).fetchone()
    if not gymnast:
        db.close()
        return redirect(url_for("manage_roster", error="No such gymnast."))
    db.execute("UPDATE gymnasts SET level_override = ? WHERE id = ?", (level, gymnast_id))
    db.commit()
    db.close()

    if level:
        return redirect(url_for("manage_roster", message=f"Set {gymnast['name']} to Level {level}."))
    return redirect(url_for("manage_roster", message=f"Cleared the level override for {gymnast['name']}."))



@app.route("/internal/diagnostics")
def diagnostics():
    """Read-only check of whether team.db is actually landing on the
    mounted persistent disk, for debugging why manual roster edits keep
    getting wiped - see gymdata.DB_PATH."""
    if not SCRAPE_SECRET or request.args.get("key") != SCRAPE_SECRET:
        abort(403)
    from gymdata import DB_PATH
    return jsonify({
        "db_path": str(DB_PATH),
        "db_path_env_var_set": "DB_PATH" in os.environ,
        "db_exists": DB_PATH.exists(),
        "parent_dir_exists": DB_PATH.parent.exists(),
        "parent_dir_is_mount": os.path.ismount(DB_PATH.parent) if DB_PATH.parent.exists() else None,
    })


@app.route("/internal/scrape", methods=["POST"])
def trigger_scrape():
    """HTTP fallback for running the scraper, for hosts (like Render's free
    tier) where a real Cron Job service isn't available - see README.md."""
    if not SCRAPE_SECRET or request.args.get("key") != SCRAPE_SECRET:
        abort(403)
    force = request.args.get("force") == "1"
    ok = scraper.run(force=force) == 0
    return jsonify({"ok": ok})


@app.context_processor
def inject_sync_status():
    db = get_db()
    status = last_scrape_status(db)
    db.close()
    return {"sync_status": status}


def seed_if_empty():
    """team.db lives on Render's persistent disk, so this only matters for
    the very first deploy (before the disk has ever been written to) - it
    runs the full bootstrap + roster scrape immediately instead of waiting
    for the next scheduled sync or a manual /internal/scrape?force=1.
    Cheap and idempotent - a non-empty roster just skips this."""
    db = get_db()
    count = db.execute("SELECT COUNT(*) AS c FROM gymnasts").fetchone()["c"]
    db.close()
    if count == 0:
        scraper.run(force=True)


init_db()  # runs both for local `python app.py` and for gunicorn in production
seed_if_empty()

if __name__ == "__main__":
    app.run(debug=True, port=8000)
