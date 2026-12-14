import argparse
import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from xml.sax.saxutils import escape
from typing import Dict, List, Optional

from championship_config import CHAMPIONSHIP_POINTS_BY_POSITION
from finale import is_finale, split_finale_team_name
from round_config import CATEGORY_NAMES, CATEGORY_ORDER, PUZZLE_NAME, ROUND_NAMES
from team_aliases import TEAM_NAME_ALIASES

DB_PATH_DEFAULT = os.path.join("data", "quiz_results.db")

class TeamNotInEventError(ValueError):
    """Raised when the selected team did not take part in the selected event."""

    def __init__(self, team_name: str, event_id: int, event_date: str, location: str):
        super().__init__(
            f"Team '{team_name}' has no result in event #{event_id} ({event_date} @ {location})."
        )
        self.team_name = team_name
        self.event_id = event_id
        self.event_date = event_date
        self.location = location


TEAM_REPORT_ROUND_MAX_POINTS = {
    "Allgemeinwissen": 5,
    "Geographie": 5,
    "Entertainment": 5,
    "Sport": 5,
    "Linz/OÖ": 5,
    "Geschichte": 5,
    "Bilderrunde": 10,
    "Interessantes": 6,
    "Überraschung": 5,
    "Musik": 5,
}
TEAM_REPORT_PUZZLE_MAX_POINTS = 10
BONUS_DETAILS_EXCLUDED_ROUNDS = {"Puzzle", "Bilderrunde"}

BONUS_DETAILS_INTERESSANTES_POINTS = {
    0: 0.0,
    1: 2.0,
    2: 3.857,
    3: 5.5,
    4: 7.143,
    5: 9.0,
    6: 11.0,
}


def _bonus_points_from_normal_points(round_name: str, normal_points: float) -> float:
    """Return potential bonus points for one round from its normal points."""
    points = max(0.0, float(normal_points))
    if round_name in {"Bilderrunde", "Puzzle"}:
        return 0.0

    if round_name == "Interessantes":
        # Rule requested by user:
        # 6->5, 5->4, 4->3, 3->2, 2->1, 1->1, 0->0
        rounded = int(points)
        if rounded <= 0:
            return 0.0
        if rounded <= 2:
            return 1.0
        return float(min(5, rounded - 1))

    return points


def _bonus_details_points_from_normal_points(round_name: str, normal_points: float) -> float:
    """Return hypothetical bonus points for the new bonus-details report."""
    if round_name in BONUS_DETAILS_EXCLUDED_ROUNDS:
        return 0.0

    rounded = int(max(0.0, float(normal_points)))
    if round_name == "Interessantes":
        capped = min(6, rounded)
        return BONUS_DETAILS_INTERESSANTES_POINTS.get(capped, 0.0)

    capped = min(5, rounded)
    return float(capped * 2)


def _connect(db_path: str):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS event_themes (
            event_id INTEGER PRIMARY KEY REFERENCES quiz_events(id) ON DELETE CASCADE,
            puzzle_category TEXT,
            puzzle_solution TEXT,
            image_round_topic TEXT,
            surprise_round_topic TEXT,
            updated_at TEXT NOT NULL
        )
        """
    )
    return conn


def _canonical_team_name(team_name: str) -> str:
    """Map team aliases to a canonical championship team name."""
    normalized = team_name.strip()
    alias_lookup = {alias.casefold(): canonical for alias, canonical in TEAM_NAME_ALIASES.items()}
    return alias_lookup.get(normalized.casefold(), normalized)


def get_event_list(db_path: str = DB_PATH_DEFAULT) -> List[Dict]:
    """Return a list of imported events with winner and team count."""
    with _connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                e.id,
                e.event_date,
                e.location,
                e.source_file,
                COUNT(t.id) AS team_count,
                (
                    SELECT team_name
                    FROM quiz_teams
                    WHERE event_id = e.id
                    ORDER BY COALESCE(team_rank, 9999), total DESC, puzzle_points DESC, team_name ASC
                    LIMIT 1
                ) AS winner,
                (
                    SELECT bonus_round
                    FROM quiz_teams
                    WHERE event_id = e.id
                    ORDER BY COALESCE(team_rank, 9999), total DESC, puzzle_points DESC, team_name ASC
                    LIMIT 1
                ) AS winner_bonus
            FROM quiz_events e
            LEFT JOIN quiz_teams t ON t.event_id = e.id
            GROUP BY e.id
            ORDER BY e.event_date, e.location
            """
        )
        return [{**dict(row), "is_finale": is_finale(row["source_file"])} for row in cursor.fetchall()]


def _resolve_event_id(
    db_path: str,
    event_id: Optional[int] = None,
    source_file: Optional[str] = None,
    event_date: Optional[str] = None,
    location: Optional[str] = None,
) -> int:
    if event_id is not None:
        return event_id

    if source_file is not None:
        with _connect(db_path) as conn:
            row = conn.execute(
                "SELECT id FROM quiz_events WHERE source_file = ?",
                (source_file,),
            ).fetchone()
            if row is None:
                raise ValueError(f"No event found for source_file='{source_file}'")
            return row["id"]

    if event_date is not None and location is not None:
        with _connect(db_path) as conn:
            row = conn.execute(
                "SELECT id FROM quiz_events WHERE event_date = ? AND location = ?",
                (event_date, location),
            ).fetchone()
            if row is None:
                raise ValueError(
                    f"No event found for date='{event_date}' and location='{location}'"
                )
            return row["id"]

    raise ValueError(
        "A single event must be identified by event_id, source_file, or event_date and location."
    )


def get_event_result(
    db_path: str = DB_PATH_DEFAULT,
    event_id: Optional[int] = None,
    source_file: Optional[str] = None,
    event_date: Optional[str] = None,
    location: Optional[str] = None,
) -> Dict:
    """Return the event summary and team results for a single event."""
    resolved_event_id = _resolve_event_id(
        db_path, event_id=event_id, source_file=source_file, event_date=event_date, location=location
    )
    with _connect(db_path) as conn:
        event = conn.execute(
            """
            SELECT
                e.id,
                e.event_date,
                e.location,
                e.source_file,
                e.imported_at,
                et.puzzle_category,
                et.puzzle_solution,
                et.image_round_topic,
                et.surprise_round_topic
            FROM quiz_events e
            LEFT JOIN event_themes et ON et.event_id = e.id
            WHERE e.id = ?
            """,
            (resolved_event_id,),
        ).fetchone()
        if event is None:
            raise ValueError(f"No event found with id={resolved_event_id}")

        columns = {row["name"] for row in conn.execute("PRAGMA table_info(quiz_teams)")}
        bonus_column = "finale_bonus" if "finale_bonus" in columns else "0 AS finale_bonus"
        teams = conn.execute(
            f"""
            SELECT id, team_rank, team_name, total, puzzle_points, bonus_round, {bonus_column}
            FROM quiz_teams
            WHERE event_id = ?
            ORDER BY COALESCE(team_rank, 9999), total DESC, puzzle_points DESC, team_name ASC
            """,
            (resolved_event_id,),
        ).fetchall()

        event_data = dict(event)
        event_data["is_finale"] = is_finale(event["source_file"])
        team_data = []
        for row in teams:
            team = dict(row)
            team_id = team.pop("id")
            if event_data["is_finale"]:
                team["team_id"] = team_id
                team["team_name"], legacy_bonus = split_finale_team_name(team["team_name"])
                team["finale_bonus"] = team["finale_bonus"] or legacy_bonus
                team["game_points"] = (
                    team["total"] - team["finale_bonus"] if team["total"] is not None else None
                )
            else:
                team.pop("finale_bonus")
            team_data.append(team)
        return {
            "event": event_data,
            "teams": team_data,
        }


def get_finale_results(year: int, db_path: str = DB_PATH_DEFAULT) -> Dict:
    events = [
        get_event_result(db_path=db_path, event_id=event["id"])
        for event in get_event_list(db_path)
        if event["is_finale"] and event["event_date"].startswith(f"{year:04d}-")
    ]
    with closing(_connect(db_path)) as conn:
        for result in events:
            scores = {team["team_id"]: {} for team in result["teams"]}
            for row in conn.execute(
                """SELECT ts.team_id, ts.round_name, ts.points
                   FROM team_scores ts JOIN quiz_teams t ON t.id = ts.team_id
                   WHERE t.event_id = ?""",
                (result["event"]["id"],),
            ):
                scores[row["team_id"]][row["round_name"]] = row["points"]
            extra_rounds = {
                name for team_scores in scores.values()
                for name in team_scores if name not in CATEGORY_ORDER
            }
            result["categories"] = list(CATEGORY_NAMES) + sorted(extra_rounds)
            for team in result["teams"]:
                team["category_points"] = {
                    PUZZLE_NAME: team["puzzle_points"],
                    **scores[team["team_id"]],
                }
    return {"year": year, "events": events}


def _best_placement(placements: List[tuple[int, int]]) -> Optional[Dict]:
    if not placements:
        return None
    best_rank = min(rank for rank, _ in placements)
    return {
        "rank": best_rank,
        "years": sorted({year for rank, year in placements if rank == best_rank}),
    }


def get_team_finale_stats(team_name: str, db_path: str = DB_PATH_DEFAULT) -> Dict:
    canonical_team = _canonical_team_name(team_name).casefold()
    counts = {"first": 0, "second": 0, "third": 0}
    rank_keys = {1: "first", 2: "second", 3: "third"}
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            """SELECT e.id AS event_id, e.event_date, e.source_file, t.team_name, t.team_rank
               FROM quiz_events e JOIN quiz_teams t ON t.event_id = e.id
               ORDER BY e.id, COALESCE(t.team_rank, 9999), t.total DESC,
                        t.puzzle_points DESC, t.team_name ASC"""
        )
        current_event = None
        position = 0
        best_positions = {}
        for row in rows:
            if not is_finale(row["source_file"]):
                continue
            if row["event_id"] != current_event:
                current_event, position = row["event_id"], 0
            position += 1
            name, _ = split_finale_team_name(row["team_name"])
            if _canonical_team_name(name).casefold() != canonical_team:
                continue
            rank = row["team_rank"] if row["team_rank"] is not None else position
            previous = best_positions.get(current_event)
            if previous is None or rank < previous[0]:
                best_positions[current_event] = (rank, int(row["event_date"][:4]))
        for rank, _ in best_positions.values():
            if rank in rank_keys:
                counts[rank_keys[rank]] += 1
    return {
        "participations": len(best_positions),
        "podium": counts,
        "best": _best_placement(list(best_positions.values())),
    }


def get_finale_podium(team_name: str, db_path: str = DB_PATH_DEFAULT) -> Dict:
    return get_team_finale_stats(team_name, db_path)["podium"]


def get_best_championship_placement(team_name: str, db_path: str = DB_PATH_DEFAULT) -> Optional[Dict]:
    canonical_team = _canonical_team_name(team_name).casefold()
    with closing(_connect(db_path)) as conn:
        years = [
            int(row["year"])
            for row in conn.execute(
                "SELECT DISTINCT substr(event_date, 1, 4) AS year FROM quiz_events ORDER BY year"
            )
        ]
    placements = []
    for year in years:
        standings = get_championship_standings(year, db_path)["standings"]
        for rank, team in enumerate(standings, start=1):
            if _canonical_team_name(team["team_name"]).casefold() == canonical_team:
                placements.append((rank, year))
                break
    return _best_placement(placements)


def get_year_team_names(year: int, db_path: str = DB_PATH_DEFAULT) -> List[str]:
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            """SELECT DISTINCT t.team_name, e.source_file
               FROM quiz_teams t JOIN quiz_events e ON e.id = t.event_id
               WHERE e.event_date LIKE ?""",
            (f"{year:04d}-%",),
        ).fetchall()
    names = {
        _canonical_team_name(
            split_finale_team_name(row["team_name"])[0]
            if is_finale(row["source_file"]) else row["team_name"]
        )
        for row in rows
    }
    return sorted(names, key=str.casefold)


IMAGE_ROUND_NAME = ROUND_NAMES[7]
IMAGE_ROUND_EARLY_LOCATIONS = {"Sandburg", "Josef Gastgarten"}


def _event_round_order(location: str) -> List[str]:
    order = [PUZZLE_NAME] + [name for num, name in ROUND_NAMES.items() if name != IMAGE_ROUND_NAME]
    image_at = order.index(ROUND_NAMES[2]) + 1 if location in IMAGE_ROUND_EARLY_LOCATIONS else order.index(ROUND_NAMES[6]) + 1
    order.insert(image_at, IMAGE_ROUND_NAME)
    return order


def get_event_progress_report(
    db_path: str = DB_PATH_DEFAULT,
    event_id: Optional[int] = None,
    source_file: Optional[str] = None,
    event_date: Optional[str] = None,
    location: Optional[str] = None,
) -> Dict:
    """Cumulative points of every team after each round of one event."""
    resolved_event_id = _resolve_event_id(
        db_path, event_id=event_id, source_file=source_file, event_date=event_date, location=location
    )
    with _connect(db_path) as conn:
        event = conn.execute(
            "SELECT id, event_date, location, source_file FROM quiz_events WHERE id = ?", (resolved_event_id,)
        ).fetchone()
        if event is None:
            raise ValueError(f"No event found with id={resolved_event_id}")
        rounds = _event_round_order(event["location"])
        finale_event = is_finale(event["source_file"])
        if finale_event:
            rounds.insert(0, "Finale-Bonus")
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(quiz_teams)")}
        bonus_column = "finale_bonus" if "finale_bonus" in columns else "0 AS finale_bonus"
        teams = conn.execute(
            f"""
            SELECT id, team_name, team_rank, total, puzzle_points, {bonus_column}
            FROM quiz_teams
            WHERE event_id = ?
            ORDER BY COALESCE(team_rank, 9999), total DESC, puzzle_points DESC, team_name ASC
            """,
            (resolved_event_id,),
        ).fetchall()
        result = []
        for team in teams:
            points = {PUZZLE_NAME: team["puzzle_points"] or 0}
            team_name = team["team_name"]
            if finale_event:
                team_name, legacy_bonus = split_finale_team_name(team_name)
                points["Finale-Bonus"] = team["finale_bonus"] or legacy_bonus
            for row in conn.execute(
                "SELECT round_name, points FROM team_scores WHERE team_id = ?", (team["id"],)
            ):
                points[row["round_name"]] = row["points"] or 0
            round_points = [points.get(name, 0) for name in rounds]
            cumulative, running = [], 0
            for value in round_points:
                running += value
                cumulative.append(running)
            result.append(
                {
                    "team_name": team_name,
                    "team_rank": team["team_rank"],
                    "total": team["total"],
                    "round_points": round_points,
                    "cumulative": cumulative,
                }
            )
    return {"event": dict(event), "rounds": rounds, "teams": result}


def get_championship_standings(year: int, db_path: str = DB_PATH_DEFAULT) -> Dict:
    """Return championship standings for the given year."""
    year_prefix = f"{year:04d}-%"
    with _connect(db_path) as conn:
        events = conn.execute(
            """
            SELECT id, event_date, location, source_file
            FROM quiz_events
            WHERE event_date LIKE ?
            ORDER BY event_date ASC, location ASC
            """,
            (year_prefix,),
        ).fetchall()

        events = [event for event in events if not is_finale(event["source_file"])]
        standings: Dict[str, Dict] = {}
        for event in events:
            rows = conn.execute(
                """
                SELECT team_name, team_rank, total
                FROM quiz_teams
                WHERE event_id = ?
                ORDER BY COALESCE(team_rank, 9999), total DESC, puzzle_points DESC, team_name ASC
                """,
                (event["id"],),
            ).fetchall()

            for fallback_pos, row in enumerate(rows, start=1):
                rank = row["team_rank"] if row["team_rank"] is not None else fallback_pos
                points = CHAMPIONSHIP_POINTS_BY_POSITION.get(rank, 0)
                team_name = _canonical_team_name(row["team_name"])
                if team_name not in standings:
                    standings[team_name] = {
                        "team_name": team_name,
                        "points": 0,
                        "events_count": 0,
                        "wins": 0,
                        "total_points_sum": 0,
                        "total_points_events": 0,
                    }
                standings[team_name]["points"] += points
                standings[team_name]["events_count"] += 1
                if row["total"] is not None:
                    standings[team_name]["total_points_sum"] += row["total"]
                    standings[team_name]["total_points_events"] += 1
                if rank == 1:
                    standings[team_name]["wins"] += 1

        for entry in standings.values():
            counted = entry.pop("total_points_events")
            total_sum = entry.pop("total_points_sum")
            entry["avg_total_points"] = total_sum / counted if counted else None

        sorted_standings = sorted(
            standings.values(),
            key=lambda s: (-s["points"], -s["events_count"], s["team_name"].lower()),
        )

        return {
            "year": year,
            "events_count": len(events),
            "teams_count": len(sorted_standings),
            "standings": sorted_standings,
        }


def print_championship_standings(year: int, db_path: str = DB_PATH_DEFAULT) -> None:
    result = get_championship_standings(year, db_path)
    standings = result["standings"]

    print(f"Championship standings {result['year']}")
    print(f"Events: {result['events_count']}")
    print(f"Teams: {result['teams_count']}")
    print()

    if not standings:
        print("No events found for this year.")
        return

    print(f"{'Pos':>4}  {'Team':30}  {'Points':>6}  {'Events':>6}  {'Wins':>5}")
    print("""----  ------------------------------  ------  ------  -----""")
    
    pos = 1
    for idx, team in enumerate(standings):
        # Check if this team is tied with the previous one
        if idx > 0:
            prev_team = standings[idx - 1]
            if team['points'] == prev_team['points']:
                # Same points: use same position
                display_pos = pos
            else:
                # Different points: advance position to next available
                pos = idx + 1
                display_pos = pos
        else:
            display_pos = pos
        
        print(
            f"{display_pos:>4}  {team['team_name'][:30]:30}  {team['points']:>6}  {team['events_count']:>6}  {team['wins']:>5}"
        )


def print_event_list(db_path: str = DB_PATH_DEFAULT) -> None:
    events = get_event_list(db_path)
    if not events:
        print("No imported quiz events found.")
        return

    print(f"{'ID':>4}  {'Date':10}  {'Location':20}  {'Teams':>5}  {'Winner':25}  {'Bonus'}")
    print("""----  ----------  --------------------  -----  -------------------------  -----""")
    for event in events:
        bonus = event.get('winner_bonus')
        print(
            f"{event['id']:>4}  {event['event_date']:10}  {event['location'][:20]:20}  {event['team_count']:>5}  {event['winner'][:25] if event['winner'] else 'N/A':25}  {str(bonus) if bonus is not None else '':>5}"
        )


def print_event_results(
    db_path: str = DB_PATH_DEFAULT,
    event_id: Optional[int] = None,
    source_file: Optional[str] = None,
    event_date: Optional[str] = None,
    location: Optional[str] = None,
) -> None:
    result = get_event_result(
        db_path=db_path,
        event_id=event_id,
        source_file=source_file,
        event_date=event_date,
        location=location,
    )
    event = result["event"]
    teams = result["teams"]

    print(f"Event: {event['event_date']} @ {event['location']} ({event['source_file']})")
    print(f"Imported at: {event['imported_at']}")
    print(f"Puzzle Kategorie: {event.get('puzzle_category') or '-'}")
    print(f"Puzzle Lösung: {event.get('puzzle_solution') or '-'}")
    print(f"Bilderrunde Thema: {event.get('image_round_topic') or '-'}")
    print(f"Überraschungsrunde Thema: {event.get('surprise_round_topic') or '-'}")
    print(f"Teams: {len(teams)}")
    print()

    if not teams:
        print("No teams recorded for this event.")
        return

    print(f"{'Pos':>4}  {'Team':30}  {'Total':>5}  {'PP':>4}  {'Bonus'}")
    print("""----  ------------------------------  -----  ----  -----""")
    for position, team in enumerate(teams, start=1):
        bonus_round = team.get('bonus_round')
        bonus_text = str(bonus_round) if bonus_round is not None else ''
        print(
            f"{position:>4}  {team['team_name'][:30]:30}  {team['total'] or 0:>5}  {team['puzzle_points'] if team['puzzle_points'] is not None else '':>4}  {bonus_text:>5}"
        )


def get_event_team_result(
    team_name: str,
    db_path: str = DB_PATH_DEFAULT,
    event_id: Optional[int] = None,
    source_file: Optional[str] = None,
    event_date: Optional[str] = None,
    location: Optional[str] = None,
) -> Dict:
    """Return a detailed result report for one team in one selected event."""
    if not team_name or not team_name.strip():
        raise ValueError("Team name is required.")

    canonical_team = _canonical_team_name(team_name)
    resolved_event_id = _resolve_event_id(
        db_path, event_id=event_id, source_file=source_file, event_date=event_date, location=location
    )

    with _connect(db_path) as conn:
        event_row = conn.execute(
            """
            SELECT
                e.id,
                e.event_date,
                e.location,
                e.source_file,
                e.imported_at,
                et.puzzle_category,
                et.puzzle_solution,
                et.image_round_topic,
                et.surprise_round_topic
            FROM quiz_events e
            LEFT JOIN event_themes et ON et.event_id = e.id
            WHERE e.id = ?
            """,
            (resolved_event_id,),
        ).fetchone()
        if event_row is None:
            raise ValueError(f"No event found with id={resolved_event_id}")

        teams = conn.execute(
            """
            SELECT id, team_name, team_rank, total, puzzle_points, bonus_round
            FROM quiz_teams
            WHERE event_id = ?
            ORDER BY COALESCE(team_rank, 9999), total DESC, puzzle_points DESC, team_name ASC
            """,
            (resolved_event_id,),
        ).fetchall()

        selected_team_row = None
        selected_position = None
        for fallback_pos, row in enumerate(teams, start=1):
            row_team_name = (
                split_finale_team_name(row["team_name"])[0]
                if is_finale(event_row["source_file"]) else row["team_name"]
            )
            if _canonical_team_name(row_team_name) != canonical_team:
                continue

            rank = row["team_rank"] if row["team_rank"] is not None else fallback_pos
            candidate = {
                "id": row["id"],
                "team_name": row_team_name,
                "canonical_team_name": canonical_team,
                "rank": rank,
                "total": row["total"] if row["total"] is not None else 0,
                "puzzle_points": row["puzzle_points"],
                "bonus_round": row["bonus_round"],
            }

            if selected_team_row is None:
                selected_team_row = candidate
                selected_position = rank
                continue

            # If aliases appear twice in one event, keep the better rank/score row.
            prev_rank = selected_team_row["rank"]
            prev_total = selected_team_row["total"] if selected_team_row["total"] is not None else 0
            if rank < prev_rank or (rank == prev_rank and candidate["total"] > prev_total):
                selected_team_row = candidate
                selected_position = rank

        if selected_team_row is None:
            raise TeamNotInEventError(
                canonical_team, resolved_event_id, event_row["event_date"], event_row["location"]
            )

        round_rows = conn.execute(
            """
            SELECT round_name, points
            FROM team_scores
            WHERE team_id = ?
            """,
            (selected_team_row["id"],),
        ).fetchall()

        event_round_rows = conn.execute(
            """
            SELECT
                ts.team_id,
                ts.round_name,
                ts.points,
                qt.bonus_round
            FROM team_scores ts
            JOIN quiz_teams qt ON qt.id = ts.team_id
            WHERE qt.event_id = ?
            """,
            (resolved_event_id,),
        ).fetchall()

    round_order = CATEGORY_ORDER
    selected_bonus_round = (selected_team_row.get("bonus_round") or "").strip()

    rounds = []
    possible_candidates = []
    achieved_bonus_points = 0.0
    adjusted_round_points_sum = 0.0

    for row in sorted(round_rows, key=lambda r: (round_order.get(r["round_name"], 999), r["round_name"])):
        round_name = str(row["round_name"])
        raw_points = row["points"]
        if raw_points is None:
            continue

        observed_points = max(0.0, float(raw_points))
        adjusted_points = observed_points
        is_bonus_round = (
            bool(selected_bonus_round)
            and round_name.casefold() == selected_bonus_round.casefold()
        )

        if is_bonus_round:
            adjusted_points = float(math.floor(observed_points / 2.0))
            achieved_bonus_points = adjusted_points

        possible_candidates.append(_bonus_points_from_normal_points(round_name, adjusted_points))
        adjusted_round_points_sum += adjusted_points

        rounds.append(
            {
                "round_name": round_name,
                "raw_points": observed_points,
                "points": adjusted_points,
                "is_bonus_round": is_bonus_round,
            }
        )

    possible_bonus_points = max(possible_candidates) if possible_candidates else 0.0
    bonus_efficiency = None
    if possible_bonus_points > 0.0:
        bonus_efficiency = achieved_bonus_points / possible_bonus_points

    total_teams = len(teams)

    # Build event-wide adjusted category stats for ranking/averages.
    event_round_scores: Dict[str, Dict[int, float]] = {}
    for row in event_round_rows:
        round_name = str(row["round_name"])
        raw_points = 0.0 if row["points"] is None else max(0.0, float(row["points"]))
        bonus_round_name = (row["bonus_round"] or "").strip()
        is_bonus_round = bool(bonus_round_name) and round_name.casefold() == bonus_round_name.casefold()
        adjusted_points = float(math.floor(raw_points / 2.0)) if is_bonus_round else raw_points

        if round_name not in event_round_scores:
            event_round_scores[round_name] = {}
        event_round_scores[round_name][int(row["team_id"])] = adjusted_points

    def _category_position(scores: List[float], target_score: float) -> int:
        # Competition ranking: 1,2,2,4
        return 1 + sum(1 for score in scores if score > target_score)

    for row in rounds:
        category_scores_by_team = event_round_scores.get(row["round_name"], {})
        category_scores = [category_scores_by_team.get(int(team["id"]), 0.0) for team in teams]
        average_points = (sum(category_scores) / total_teams) if total_teams else 0.0
        row["category_position"] = _category_position(category_scores, float(row["points"]))
        row["category_total_teams"] = total_teams
        row["category_average_points"] = average_points

    puzzle_scores = [
        float(team["puzzle_points"])
        for team in teams
        if team["puzzle_points"] is not None
    ]
    selected_puzzle_points = selected_team_row["puzzle_points"]
    puzzle_position = None
    puzzle_total_teams = len(puzzle_scores)
    puzzle_average = None
    if puzzle_scores:
        puzzle_average = sum(puzzle_scores) / puzzle_total_teams
    if selected_puzzle_points is not None and puzzle_scores:
        puzzle_position = _category_position(puzzle_scores, float(selected_puzzle_points))
    rounds.insert(
        0,
        {
            "round_name": PUZZLE_NAME,
            "raw_points": None if selected_puzzle_points is None else float(selected_puzzle_points),
            "points": None if selected_puzzle_points is None else float(selected_puzzle_points),
            "is_bonus_round": False,
            "category_position": puzzle_position,
            "category_total_teams": puzzle_total_teams,
            "category_average_points": puzzle_average,
        },
    )

    championship_points = (
        0 if is_finale(event_row["source_file"])
        else CHAMPIONSHIP_POINTS_BY_POSITION.get(selected_position or 0, 0)
    )

    return {
        "event": dict(event_row),
        "team": {
            **selected_team_row,
            "position": selected_position,
            "total_teams": total_teams,
            "championship_points": championship_points,
            "round_points_sum": adjusted_round_points_sum,
            "bonus_efficiency": bonus_efficiency,
            "achieved_bonus_points": achieved_bonus_points,
            "possible_bonus_points": possible_bonus_points,
            "puzzle_position": puzzle_position,
            "puzzle_total_teams": puzzle_total_teams,
            "puzzle_average": puzzle_average,
        },
        "rounds": rounds,
    }


def print_event_team_result(
    team_name: str,
    db_path: str = DB_PATH_DEFAULT,
    event_id: Optional[int] = None,
    source_file: Optional[str] = None,
    event_date: Optional[str] = None,
    location: Optional[str] = None,
) -> None:
    """Print a detailed one-event result report for one team."""
    result = get_event_team_result(
        team_name=team_name,
        db_path=db_path,
        event_id=event_id,
        source_file=source_file,
        event_date=event_date,
        location=location,
    )

    event = result["event"]
    team = result["team"]
    rounds = result["rounds"]

    print(f"Event result team: {team['canonical_team_name']}")
    print(f"Event: {event['event_date']} @ {event['location']} ({event['source_file']})")
    print(f"Imported at: {event['imported_at']}")
    print()

    print(f"Team in event: {team['team_name']}")
    print(f"Position: {team['position']} / {team['total_teams']}")
    print(f"Total points: {team['total']}")
    puzzle_text = "-" if team["puzzle_points"] is None else f"{team['puzzle_points']}"
    print(f"Puzzle points: {puzzle_text}")
    if team["puzzle_points"] is None or team.get("puzzle_position") is None:
        print("Puzzle category: -")
    else:
        print(
            "Puzzle category: "
            f"{team['puzzle_position']} / {team['puzzle_total_teams']}"
            f" (event avg: {team['puzzle_average']:.1f})"
        )
    print(f"Championship points (event): {team['championship_points']}")
    print(f"Selected bonus round: {team.get('bonus_round') or '-'}")

    if team["bonus_efficiency"] is None:
        print("Bonus efficiency: -")
    else:
        print(
            "Bonus efficiency: "
            f"{team['bonus_efficiency'] * 100:.1f}% "
            f"({team['achieved_bonus_points']:.1f}/{team['possible_bonus_points']:.1f})"
        )

    print()
    if not rounds:
        print("No round scores found for this team/event.")
        return

    print(f"{'Round':20}  {'Points':>7}  {'Raw':>7}  {'Pos':>9}  {'Avg':>7}  {'Bonus'}")
    print("""--------------------  -------  -------  ---------  -------  -----""")
    for row in rounds:
        bonus_tag = "yes" if row["is_bonus_round"] else ""
        pos_text = (
            f"{row['category_position']}/{row['category_total_teams']}"
            if row["category_position"] is not None
            else "-"
        )
        points_text = "-" if row["points"] is None else f"{row['points']:.1f}"
        raw_points_text = "-" if row["raw_points"] is None else f"{row['raw_points']:.1f}"
        average_text = (
            "-" if row["category_average_points"] is None else f"{row['category_average_points']:.1f}"
        )
        print(
            f"{row['round_name'][:20]:20}  {points_text:>7}  {raw_points_text:>7}  "
            f"{pos_text:>9}  {average_text:>7}  {bonus_tag:>5}"
        )

    print("""--------------------  -------  -------  ---------  -------  -----""")
    print(f"{'Round points sum':20}  {team['round_points_sum']:>7.1f}")


def get_team_season_results(team_name: str, year: int, db_path: str = DB_PATH_DEFAULT) -> Dict:
    """Return all events and results for a team in a given year."""
    canonical_team = _canonical_team_name(team_name)
    year_prefix = f"{year:04d}-%"
    
    with _connect(db_path) as conn:
        all_rows = conn.execute(
            """
            SELECT
                e.id AS event_id,
                e.event_date,
                e.location,
                e.source_file,
                t.id AS team_id,
                t.team_name,
                t.team_rank,
                t.total,
                t.bonus_round
            FROM quiz_events e
            JOIN quiz_teams t ON e.id = t.event_id
            WHERE e.event_date LIKE ?
            ORDER BY e.event_date ASC, e.location ASC
            """,
            (year_prefix,),
        ).fetchall()
        # Collect all rows that canonicalize to the requested team.
        # If aliases appear twice in one event, keep the better rank/score row.
        results_by_event: Dict[int, Dict] = {}
        for row in all_rows:
            row_team_name = (
                split_finale_team_name(row["team_name"])[0]
                if is_finale(row["source_file"]) else row["team_name"]
            )
            if _canonical_team_name(row_team_name) != canonical_team:
                continue

            event_id = row["event_id"]
            candidate = dict(row)
            existing = results_by_event.get(event_id)
            if existing is None:
                results_by_event[event_id] = candidate
                continue

            candidate_rank = candidate["team_rank"] if candidate["team_rank"] is not None else 9999
            existing_rank = existing["team_rank"] if existing["team_rank"] is not None else 9999
            candidate_total = candidate["total"] if candidate["total"] is not None else 0
            existing_total = existing["total"] if existing["total"] is not None else 0

            if candidate_rank < existing_rank or (candidate_rank == existing_rank and candidate_total > existing_total):
                results_by_event[event_id] = candidate

        results = sorted(results_by_event.values(), key=lambda row: (row["event_date"], row["location"]))
        
        events_data = []
        for row in results:
            rank = row["team_rank"] if row["team_rank"] is not None else None
            # Get the winning team's total for this event
            winner_total = conn.execute(
                """
                SELECT MAX(total) as max_total
                FROM quiz_teams
                WHERE event_id = ?
                """,
                (row["event_id"],),
            ).fetchone()["max_total"]
            
            percentage = (row["total"] / winner_total * 100) if winner_total else 0
            
            events_data.append({
                "event_id": row["event_id"],
                "team_id": row["team_id"],
                "event_date": row["event_date"],
                "location": row["location"],
                "position": rank,
                "total_points": row["total"],
                "percentage": percentage,
                "bonus_round": row["bonus_round"],
            })
        
        return {
            "team_name": canonical_team,
            "year": year,
            "events": events_data,
            "finale_podium": get_finale_podium(canonical_team, db_path),
        }


def print_team_season_results(team_name: str, year: int, db_path: str = DB_PATH_DEFAULT) -> None:
    """Print season results for a team in a given year."""
    result = get_team_season_results(team_name, year, db_path)
    
    print(f"Season results for {result['team_name']} ({result['year']})")
    print()
    
    if not result["events"]:
        print("No events found for this team in this year.")
        return
    
    print(f"{'Date':10}  {'Location':20}  {'Pos':>3}  {'Points':>6}  {'%':>5}  {'Bonus'}")
    print("""----------  --------------------  ---  ------  -----  -----""")
    
    total_points = 0
    for event in result["events"]:
        bonus_text = str(event['bonus_round']) if event['bonus_round'] is not None else ''
        pos_text = str(event['position']) if event['position'] is not None else '-'
        print(
            f"{event['event_date']:10}  {event['location'][:20]:20}  {pos_text:>3}  {event['total_points']:>6}  {event['percentage']:>5.1f}  {bonus_text:>5}"
        )
        total_points += event['total_points']
    
    print("""----------  --------------------  ---  ------  -----  -----""")
    print(f"{'Total':>34}  {total_points:>6}")


def _normalized_round_points(round_name: str, raw_points: Optional[float], bonus_round_name: Optional[str]) -> Optional[float]:
    """Normalize points to non-bonus scale when this round was selected as bonus."""
    if raw_points is None:
        return None

    points = max(0.0, float(raw_points))
    selected_bonus = (bonus_round_name or "").strip()
    if selected_bonus and round_name.casefold() == selected_bonus.casefold():
        return float(math.floor(points / 2.0))
    return points


def get_team_event_theme_report(
    team_name: str,
    db_path: str = DB_PATH_DEFAULT,
    year: Optional[int] = None,
) -> Dict:
    """Return event-wise puzzle/image/surprise details for one team.

    Surprise-round points are normalized to non-bonus scale.
    """
    if not team_name or not team_name.strip():
        raise ValueError("Team name is required.")

    canonical_team = _canonical_team_name(team_name)

    with _connect(db_path) as conn:
        base_query = """
            SELECT
                e.id AS event_id,
                e.event_date,
                e.location,
                qt.id AS team_id,
                qt.team_name,
                qt.puzzle_points,
                qt.bonus_round,
                et.puzzle_category,
                et.puzzle_solution,
                et.image_round_topic,
                et.surprise_round_topic
            FROM quiz_events e
            JOIN quiz_teams qt ON qt.event_id = e.id
            LEFT JOIN event_themes et ON et.event_id = e.id
        """

        params: List = []
        if year is not None:
            base_query += " WHERE e.event_date LIKE ?"
            params.append(f"{year:04d}-%")

        base_query += " ORDER BY e.event_date ASC, e.location ASC"

        candidate_rows = conn.execute(base_query, params).fetchall()

        selected_by_event: Dict[int, Dict] = {}
        for row in candidate_rows:
            if _canonical_team_name(row["team_name"]) != canonical_team:
                continue

            event_id = int(row["event_id"])
            candidate = dict(row)
            existing = selected_by_event.get(event_id)
            if existing is None:
                selected_by_event[event_id] = candidate
                continue

            # If aliases appear more than once in the same event, keep higher puzzle score.
            existing_puzzle = -1 if existing["puzzle_points"] is None else int(existing["puzzle_points"])
            candidate_puzzle = -1 if candidate["puzzle_points"] is None else int(candidate["puzzle_points"])
            if candidate_puzzle > existing_puzzle:
                selected_by_event[event_id] = candidate

        if not selected_by_event:
            scope = f" in {year}" if year is not None else ""
            raise ValueError(f"No events found for team '{canonical_team}'{scope}.")

        team_ids = [int(row["team_id"]) for row in selected_by_event.values()]
        placeholders = ",".join("?" * len(team_ids))
        score_rows = conn.execute(
            f"""
            SELECT team_id, round_name, points
            FROM team_scores
            WHERE team_id IN ({placeholders})
            """,
            team_ids,
        ).fetchall()

    scores_by_team: Dict[int, Dict[str, Optional[float]]] = {}
    for row in score_rows:
        team_id = int(row["team_id"])
        round_name = str(row["round_name"])
        scores_by_team.setdefault(team_id, {})[round_name] = row["points"]

    events = []
    for row in sorted(selected_by_event.values(), key=lambda r: (r["event_date"], r["location"])):
        team_id = int(row["team_id"])
        bonus_round = row["bonus_round"]
        team_round_scores = scores_by_team.get(team_id, {})

        image_points_raw = team_round_scores.get("Bilderrunde")
        surprise_points_raw = team_round_scores.get("Überraschung")
        image_points = _normalized_round_points("Bilderrunde", image_points_raw, bonus_round)
        surprise_points = _normalized_round_points("Überraschung", surprise_points_raw, bonus_round)

        events.append(
            {
                "event_id": int(row["event_id"]),
                "event_date": row["event_date"],
                "location": row["location"],
                "team_name": row["team_name"],
                "puzzle_category": row["puzzle_category"],
                "puzzle_solution": row["puzzle_solution"],
                "puzzle_points": row["puzzle_points"],
                "image_round_category": row["image_round_topic"],
                "image_round_points": image_points,
                "surprise_round_category": row["surprise_round_topic"],
                "surprise_round_points_no_bonus": surprise_points,
            }
        )

    return {
        "team_name": canonical_team,
        "year": year,
        "events": events,
    }


def print_team_event_theme_report(
    team_name: str,
    db_path: str = DB_PATH_DEFAULT,
    year: Optional[int] = None,
) -> None:
    """Print event-wise puzzle/image/surprise details for one team."""
    result = get_team_event_theme_report(team_name=team_name, db_path=db_path, year=year)

    year_text = f" ({year})" if year is not None else ""
    print(f"Team category detail report for {result['team_name']}{year_text}")
    print()

    rows = result["events"]
    if not rows:
        print("No events found.")
        return

    print(
        f"{'Date':10}  {'Puzzle Cat.':16}  {'Puzzle Solution':20}  {'Puzzle':>6}  "
        f"{'Image Cat.':16}  {'Image':>5}  {'Surprise Cat.':16}  {'Surprise':>8}"
    )
    print(
        """----------  ----------------  --------------------  ------  ----------------  -----  ----------------  --------"""
    )
    for row in rows:
        puzzle_points = "-" if row["puzzle_points"] is None else str(row["puzzle_points"])
        image_points = "-" if row["image_round_points"] is None else f"{row['image_round_points']:.0f}"
        surprise_points = "-" if row["surprise_round_points_no_bonus"] is None else f"{row['surprise_round_points_no_bonus']:.0f}"
        print(
            f"{row['event_date']:10}  "
            f"{(row['puzzle_category'] or '-')[:16]:16}  "
            f"{(row['puzzle_solution'] or '-')[:20]:20}  "
            f"{puzzle_points:>6}  "
            f"{(row['image_round_category'] or '-')[:16]:16}  "
            f"{image_points:>5}  "
            f"{(row['surprise_round_category'] or '-')[:16]:16}  "
            f"{surprise_points:>8}"
        )


def get_team_round_averages(team_name: str, year: int, db_path: str = DB_PATH_DEFAULT) -> Dict:
    """Return average points per round/question for a team in a given year."""
    canonical_team = _canonical_team_name(team_name)
    year_prefix = f"{year:04d}-%"
    
    with _connect(db_path) as conn:
        # Resolve all team IDs in the year that canonicalize to the requested team.
        all_team_ids = conn.execute(
            """
            SELECT DISTINCT t.id, t.team_name
            FROM quiz_teams t
            JOIN quiz_events e ON t.event_id = e.id
            WHERE e.event_date LIKE ?
            """,
            (year_prefix,),
        ).fetchall()

        team_id_list = [row["id"] for row in all_team_ids if _canonical_team_name(row["team_name"]) == canonical_team]
        if not team_id_list:
            return {
                "team_name": canonical_team,
                "year": year,
                "round_averages": [],
                "puzzle_average": None,
            }
        
        # Get average points per question, adjusting for bonus rounds
        placeholders = ",".join("?" * len(team_id_list))
        round_data = conn.execute(
            f"""
            SELECT
                ts.round_name,
                AVG(
                    CASE 
                        WHEN ts.round_name = qt.bonus_round THEN
                            CASE 
                                WHEN ts.points % 2 = 0 THEN ts.points / 2
                                ELSE (ts.points - 1) / 2
                            END
                        ELSE ts.points
                    END
                ) as avg_points,
                COUNT(*) as appearances
            FROM team_scores ts
            JOIN quiz_teams qt ON ts.team_id = qt.id
            WHERE ts.team_id IN ({placeholders})
            GROUP BY ts.round_name
            ORDER BY 
                CASE ts.round_name
                    WHEN 'Allgemeinwissen' THEN 1
                    WHEN 'Geographie' THEN 2
                    WHEN 'Entertainment' THEN 3
                    WHEN 'Sport' THEN 4
                    WHEN 'Linz/OÖ' THEN 5
                    WHEN 'Geschichte' THEN 6
                    WHEN 'Bilderrunde' THEN 7
                    WHEN 'Interessantes' THEN 8
                    WHEN 'Überraschung' THEN 9
                    WHEN 'Musik' THEN 10
                    ELSE 999
                END
            """,
            team_id_list,
        ).fetchall()
        
        # Get puzzle points average
        puzzle_avg = conn.execute(
            f"""
            SELECT AVG(puzzle_points) as avg_puzzle
            FROM quiz_teams
            WHERE id IN ({placeholders})
            """,
            team_id_list,
        ).fetchone()
        
        round_averages = [
            {
                "round_name": row["round_name"],
                "avg_points": row["avg_points"],
                "appearances": row["appearances"],
            }
            for row in round_data
        ]
        round_averages.insert(
            0,
            {
                "round_name": PUZZLE_NAME,
                "avg_points": puzzle_avg["avg_puzzle"],
                "appearances": sum(
                    1
                    for row in all_team_ids
                    if _canonical_team_name(row["team_name"]) == canonical_team
                ),
            },
        )
        
        return {
            "team_name": canonical_team,
            "year": year,
            "round_averages": round_averages,
            "puzzle_average": puzzle_avg["avg_puzzle"],
        }


def get_team_puzzle_category_report(team_name: str, year: int, db_path: str = DB_PATH_DEFAULT) -> Dict:
    """Return team and field average puzzle points for each puzzle category."""
    if not team_name or not team_name.strip():
        raise ValueError("Team name is required.")

    canonical_team = _canonical_team_name(team_name)
    year_prefix = f"{year:04d}-%"
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT et.puzzle_category, qt.event_id, qt.team_name, qt.puzzle_points
            FROM quiz_teams qt
            JOIN quiz_events e ON e.id = qt.event_id
            JOIN event_themes et ON et.event_id = e.id
            WHERE e.event_date LIKE ?
              AND et.puzzle_category IS NOT NULL
              AND TRIM(et.puzzle_category) != ''
              AND qt.puzzle_points IS NOT NULL
            """,
            (year_prefix,),
        ).fetchall()

    scores_by_category: Dict[str, Dict] = {}
    for row in rows:
        category = str(row["puzzle_category"]).strip()
        category_key = category.casefold()
        entry = scores_by_category.setdefault(
            category_key,
            {"category": category, "scores_by_team_event": {}},
        )
        team_event = (_canonical_team_name(row["team_name"]), int(row["event_id"]))
        score = float(row["puzzle_points"])
        previous = entry["scores_by_team_event"].get(team_event)
        if previous is None or score > previous:
            entry["scores_by_team_event"][team_event] = score

    categories = []
    for entry in scores_by_category.values():
        scores_by_team_event = entry["scores_by_team_event"]
        team_scores = [
            score
            for (candidate_team, _), score in scores_by_team_event.items()
            if candidate_team == canonical_team
        ]
        if not team_scores:
            continue
        field_scores = list(scores_by_team_event.values())
        team_avg_points = sum(team_scores) / len(team_scores)
        field_avg_points = sum(field_scores) / len(field_scores)
        categories.append(
            {
                "category": entry["category"],
                "team_avg_points": team_avg_points,
                "field_avg_points": field_avg_points,
                "difference": team_avg_points - field_avg_points,
                "team_events": len(team_scores),
                "field_samples": len(field_scores),
            }
        )

    categories.sort(key=lambda row: row["category"].casefold())
    return {
        "team_name": canonical_team,
        "year": year,
        "categories": categories,
    }


def print_team_puzzle_category_report(team_name: str, year: int, db_path: str = DB_PATH_DEFAULT) -> None:
    """Print team and field average puzzle points for each puzzle category."""
    result = get_team_puzzle_category_report(team_name, year, db_path)
    print(f"Puzzle category details for {result['team_name']} ({year})")
    print()
    if not result["categories"]:
        print("No puzzle category data found for this team and year.")
        return
    print(f"{'Category':24}  {'Team Avg':>8}  {'Field Avg':>9}  {'Diff':>7}  {'Events':>6}")
    print("------------------------  --------  ---------  -------  ------")
    for category in result["categories"]:
        print(
            f"{category['category'][:24]:24}  "
            f"{category['team_avg_points']:>8.2f}  "
            f"{category['field_avg_points']:>9.2f}  "
            f"{category['difference']:>+7.2f}  "
            f"{category['team_events']:>6}"
        )


def get_overall_round_averages(year: int, db_path: str = DB_PATH_DEFAULT) -> Dict:
    """Return average round points across all teams in the given year."""
    year_prefix = f"{year:04d}-%"

    with _connect(db_path) as conn:
        round_rows = conn.execute(
            """
            SELECT
                ts.round_name,
                AVG(
                    CASE
                        WHEN ts.round_name = qt.bonus_round THEN
                            CASE
                                WHEN ts.points % 2 = 0 THEN ts.points / 2
                                ELSE (ts.points - 1) / 2
                            END
                        ELSE ts.points
                    END
                ) AS avg_points
            FROM team_scores ts
            JOIN quiz_teams qt ON ts.team_id = qt.id
            JOIN quiz_events e ON qt.event_id = e.id
            WHERE e.event_date LIKE ?
            GROUP BY ts.round_name
            """,
            (year_prefix,),
        ).fetchall()

        puzzle_row = conn.execute(
            """
            SELECT AVG(qt.puzzle_points) AS avg_puzzle
            FROM quiz_teams qt
            JOIN quiz_events e ON qt.event_id = e.id
            WHERE e.event_date LIKE ?
              AND qt.puzzle_points IS NOT NULL
            """,
            (year_prefix,),
        ).fetchone()

    return {
        "year": year,
        "round_averages": {
            row["round_name"]: float(row["avg_points"])
            for row in round_rows
            if row["avg_points"] is not None
        },
        "puzzle_average": None if puzzle_row is None else puzzle_row["avg_puzzle"],
    }


def get_team_radar_report(
    team_name: str,
    year: int,
    min_events: int = 2,
    db_path: str = DB_PATH_DEFAULT,
) -> Dict:
    """Return radar-chart data for a team in a given year."""
    canonical_team = _canonical_team_name(team_name)
    ranking_report = get_round_strength_ranking(year=year, min_events=min_events, db_path=db_path)
    ranking_map = {block["round_name"]: block["teams"] for block in ranking_report["rankings"]}
    ranking_map[PUZZLE_NAME] = _get_puzzle_leaderboard(
        year=year,
        min_events=min_events,
        db_path=db_path,
    )

    rounds = []
    for round_name in CATEGORY_NAMES:
        teams = ranking_map.get(round_name, [])
        selected_position = None
        selected_team = None
        for position, team in enumerate(teams, start=1):
            if team["team_name"].casefold() == canonical_team.casefold():
                selected_position = position
                selected_team = team
                break

        field_avg_points = None
        field_avg_score = 0.0
        field_avg_position = None
        field_placement_score = 0.0
        if teams:
            field_avg_points = sum(float(t["avg_points"]) for t in teams) / len(teams)
            best_avg = float(teams[0]["avg_points"])
            field_avg_score = (field_avg_points / best_avg) if best_avg else 0.0
            field_avg_position = (len(teams) + 1) / 2
            field_placement_score = 1.0 if len(teams) == 1 else 0.5
        field_values = {
            "field_avg_points": field_avg_points,
            "field_avg_score": field_avg_score,
            "field_avg_position": field_avg_position,
            "field_placement_score": field_placement_score,
        }

        if selected_team is not None:
            total_teams = len(teams)
            max_avg_points = teams[0]["avg_points"] if teams else 0
            avg_points = float(selected_team["avg_points"])
            avg_score = (avg_points / max_avg_points) if max_avg_points else 0.0
            placement_score = 1.0 if total_teams == 1 else (total_teams - selected_position) / (total_teams - 1)
            rounds.append(
                {
                    "round_name": round_name,
                    "avg_points": avg_points,
                    "position": selected_position,
                    "total_teams": total_teams,
                    "avg_score": avg_score,
                    "placement_score": placement_score,
                    "events": selected_team["events"],
                    **field_values,
                }
            )
            continue

        rounds.append(
            {
                "round_name": round_name,
                "avg_points": None,
                "position": None,
                "total_teams": len(teams),
                "avg_score": 0.0,
                "placement_score": 0.0,
                "events": 0,
                **field_values,
            }
        )

    return {
        "team_name": canonical_team,
        "year": year,
        "min_events": min_events,
        "rounds": rounds,
    }


def get_team_puzzle_ranking(
    team_name: str,
    year: int,
    min_events: int = 2,
    db_path: str = DB_PATH_DEFAULT,
) -> Dict:
    """Return puzzle ranking info for one team in a given year."""
    canonical_team = _canonical_team_name(team_name)
    year_prefix = f"{year:04d}-%"

    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                qt.team_name,
                qt.event_id,
                qt.puzzle_points
            FROM quiz_teams qt
            JOIN quiz_events e ON e.id = qt.event_id
            WHERE e.event_date LIKE ?
              AND qt.puzzle_points IS NOT NULL
            """,
            (year_prefix,),
        ).fetchall()

    by_team: Dict[str, Dict[int, float]] = {}
    for row in rows:
        normalized_team = _canonical_team_name(row["team_name"])
        event_id = row["event_id"]
        puzzle_points = float(row["puzzle_points"])
        by_team.setdefault(normalized_team, {})

        # If aliases appear twice in one event, keep the higher puzzle score.
        previous = by_team[normalized_team].get(event_id)
        if previous is None or puzzle_points > previous:
            by_team[normalized_team][event_id] = puzzle_points

    rankings = []
    for normalized_team, per_event in by_team.items():
        values = list(per_event.values())
        events_count = len(values)
        if events_count < min_events:
            continue
        avg_points = sum(values) / events_count
        rankings.append(
            {
                "team_name": normalized_team,
                "avg_points": avg_points,
                "events": events_count,
            }
        )

    rankings.sort(key=lambda row: (-row["avg_points"], -row["events"], row["team_name"].lower()))

    selected = None
    for idx, row in enumerate(rankings, start=1):
        if row["team_name"].casefold() == canonical_team.casefold():
            selected = {
                "team_name": canonical_team,
                "position": idx,
                "total_teams": len(rankings),
                "avg_points": row["avg_points"],
                "events": row["events"],
            }
            break

    if selected is not None:
        return selected

    return {
        "team_name": canonical_team,
        "position": None,
        "total_teams": len(rankings),
        "avg_points": None,
        "events": 0,
    }


def _radar_output_path(team_name: str, year: int, output_path: Optional[str] = None) -> Path:
    if output_path is not None and output_path.strip():
        return Path(output_path.strip())

    safe_team = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in team_name.strip()).strip("_")
    if not safe_team:
        safe_team = "team"
    return Path("data") / "tmp" / f"team_radar_{safe_team}_{year}.svg"


def render_team_radar_svg(result: Dict, output_path: Optional[str] = None) -> str:
    """Render a team radar report to SVG and return the written file path."""
    rounds = result["rounds"]
    if not rounds:
        raise ValueError("No round data available for radar rendering.")

    target_path = _radar_output_path(result["team_name"], result["year"], output_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)

    width = 1100
    height = 940
    center_x = width / 2
    center_y = 470
    radius = 300
    ring_count = 5

    def polar_point(value: float, angle: float):
        distance = radius * max(0.0, min(1.0, value))
        return center_x + math.cos(angle) * distance, center_y + math.sin(angle) * distance

    def format_point(x: float, y: float) -> str:
        return f"{x:.1f},{y:.1f}"

    def series_points(key: str):
        points = []
        count = len(rounds)
        for index, row in enumerate(rounds):
            angle = -math.pi / 2 + (2 * math.pi * index / count)
            points.append(polar_point(float(row[key]), angle))
        return points

    avg_points = series_points("avg_score")
    placement_points = series_points("placement_score")

    labels = []
    count = len(rounds)
    for index, row in enumerate(rounds):
        angle = -math.pi / 2 + (2 * math.pi * index / count)
        label_x, label_y = polar_point(1.18, angle)
        position = row["position"]
        total_teams = row["total_teams"]
        if row["avg_points"] is None:
            subtitle = "keine Daten"
        else:
            subtitle = f"Ø {row['avg_points']:.2f} | Platz {position}/{total_teams}"
        labels.append(
            f'<text x="{label_x:.1f}" y="{label_y:.1f}" text-anchor="middle" font-size="18" font-weight="600" fill="#1f2937">{escape(row["round_name"])}</text>'
            f'<text x="{label_x:.1f}" y="{label_y + 22:.1f}" text-anchor="middle" font-size="13" fill="#4b5563">{escape(subtitle)}</text>'
        )

    grid_rings = []
    for step in range(1, ring_count + 1):
        ring_radius = radius * step / ring_count
        grid_rings.append(
            f'<circle cx="{center_x:.1f}" cy="{center_y:.1f}" r="{ring_radius:.1f}" fill="none" stroke="#d6dbe6" stroke-width="1" />'
        )

    spokes = []
    for index, _row in enumerate(rounds):
        angle = -math.pi / 2 + (2 * math.pi * index / count)
        end_x, end_y = polar_point(1.0, angle)
        spokes.append(
            f'<line x1="{center_x:.1f}" y1="{center_y:.1f}" x2="{end_x:.1f}" y2="{end_y:.1f}" stroke="#d6dbe6" stroke-width="1" />'
        )

    def polygon_points(points):
        return " ".join(format_point(x, y) for x, y in points)

    avg_polygon = polygon_points(avg_points)
    placement_polygon = polygon_points(placement_points)

    avg_markers = "\n".join(
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="#2563eb" stroke="#ffffff" stroke-width="2" />'
        for x, y in avg_points
    )
    placement_markers = "\n".join(
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="#f97316" stroke="#ffffff" stroke-width="2" />'
        for x, y in placement_points
    )

    svg = f'''<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">
  <rect width="100%" height="100%" fill="#f8fafc" />
  <rect x="26" y="26" width="{width - 52}" height="{height - 52}" rx="28" fill="#ffffff" stroke="#e5e7eb" />
  <text x="{center_x:.1f}" y="78" text-anchor="middle" font-size="30" font-weight="700" fill="#111827">Radar-Report für {escape(result["team_name"])} ({result["year"]})</text>
  <text x="{center_x:.1f}" y="112" text-anchor="middle" font-size="15" fill="#4b5563">Durchschnittspunkte und Platzierung pro Runde sind auf 0..1 normalisiert.</text>

  <g opacity="0.95">
    {''.join(grid_rings)}
    {''.join(spokes)}
  </g>

  <polygon points="{avg_polygon}" fill="#2563eb" fill-opacity="0.16" stroke="#2563eb" stroke-width="3" />
  <polygon points="{placement_polygon}" fill="#f97316" fill-opacity="0.14" stroke="#f97316" stroke-width="3" />
  {avg_markers}
  {placement_markers}

  <g>
    {''.join(labels)}
  </g>

  <g transform="translate(72, 834)">
    <rect x="0" y="0" width="228" height="58" rx="16" fill="#eff6ff" stroke="#bfdbfe" />
    <circle cx="24" cy="20" r="7" fill="#2563eb" />
    <text x="42" y="25" font-size="15" fill="#1f2937">Ø Punkte</text>
    <circle cx="24" cy="42" r="7" fill="#f97316" />
    <text x="42" y="47" font-size="15" fill="#1f2937">Platzierung</text>
  </g>
</svg>
'''

    target_path.write_text(svg, encoding="utf-8")
    return str(target_path)


def render_team_report_radar_svg(result: Dict, output_path: Optional[str] = None) -> str:
    """Render a minimalist radar plot for team reports (avg points only)."""
    rounds = result["rounds"]
    if not rounds:
        raise ValueError("No round data available for radar rendering.")

    axes = []
    for row in rounds:
        axis_max = TEAM_REPORT_ROUND_MAX_POINTS.get(row["round_name"], 5)
        axes.append(
            {
                "name": row["round_name"],
                "avg_points": row["avg_points"],
                "axis_max": axis_max,
            }
        )

    axes.append(
        {
            "name": "Puzzle",
            "avg_points": result.get("puzzle_average"),
            "axis_max": result.get("puzzle_max_points", TEAM_REPORT_PUZZLE_MAX_POINTS),
        }
    )

    overall_round_averages = result.get("overall_round_averages", {}) or {}
    overall_puzzle_average = result.get("overall_puzzle_average")

    avg_values = [float(axis["avg_points"]) for axis in axes if axis["avg_points"] is not None]
    if not avg_values:
        raise ValueError("No average round points available for radar rendering.")

    target_path = _radar_output_path(result["team_name"], result["year"], output_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)

    width = 980
    height = 980
    center_x = width / 2
    center_y = height / 2
    radius = 360
    ring_count = 5

    def polar_point(normalized_value: float, angle: float):
        normalized = max(0.0, min(1.0, normalized_value))
        distance = radius * normalized
        return center_x + math.cos(angle) * distance, center_y + math.sin(angle) * distance

    def full_radius_point(angle: float):
        return center_x + math.cos(angle) * radius, center_y + math.sin(angle) * radius

    count = len(axes)
    polygon_points = []
    overall_polygon_points = []
    labels = []
    spokes = []

    for index, axis in enumerate(axes):
        angle = -math.pi / 2 + (2 * math.pi * index / count)
        avg_points = float(axis["avg_points"] or 0.0)
        axis_max = float(axis["axis_max"]) if axis["axis_max"] else 1.0
        normalized_points = avg_points / axis_max if axis_max else 0.0
        px, py = polar_point(normalized_points, angle)
        polygon_points.append((px, py))

        if axis["name"] == "Puzzle":
            overall_value = overall_puzzle_average
        else:
            overall_value = overall_round_averages.get(axis["name"])
        overall_normalized = (float(overall_value) / axis_max) if (overall_value is not None and axis_max) else 0.0
        ox, oy = polar_point(overall_normalized, angle)
        overall_polygon_points.append((ox, oy))

        sx, sy = full_radius_point(angle)
        spokes.append(
            f'<line x1="{center_x:.1f}" y1="{center_y:.1f}" x2="{sx:.1f}" y2="{sy:.1f}" stroke="#d6dbe6" stroke-width="1" />'
        )

        lx, ly = center_x + math.cos(angle) * (radius + 38), center_y + math.sin(angle) * (radius + 38)
        value_text = "-" if axis["avg_points"] is None else f"{avg_points:.2f} Pts"
        labels.append(
            f'<text x="{lx:.1f}" y="{ly - 8:.1f}" text-anchor="middle" font-size="21" font-weight="600" fill="#1f2937">{escape(axis["name"])}</text>'
            f'<text x="{lx:.1f}" y="{ly + 13:.1f}" text-anchor="middle" font-size="17" fill="#4b5563">{escape(value_text)}</text>'
        )

    rings = []
    for step in range(1, ring_count + 1):
        ring_radius = radius * step / ring_count
        rings.append(
            f'<circle cx="{center_x:.1f}" cy="{center_y:.1f}" r="{ring_radius:.1f}" fill="none" stroke="#d6dbe6" stroke-width="1" />'
        )

    points_text = " ".join(f"{x:.1f},{y:.1f}" for x, y in polygon_points)
    overall_points_text = " ".join(f"{x:.1f},{y:.1f}" for x, y in overall_polygon_points)
    markers = "\n".join(
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4.5" fill="#2563eb" stroke="#ffffff" stroke-width="2" />'
        for x, y in polygon_points
    )

    svg = f'''<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">
  <rect width="100%" height="100%" fill="#ffffff" />
  <g opacity="0.95">
    {''.join(rings)}
    {''.join(spokes)}
  </g>
    <polygon points="{overall_points_text}" fill="none" stroke="#7dd3fc" stroke-width="2.5" stroke-dasharray="10 8" />
  <polygon points="{points_text}" fill="#2563eb" fill-opacity="0.18" stroke="#2563eb" stroke-width="3" />
  {markers}
  <g>
    {''.join(labels)}
  </g>
</svg>
'''

    target_path.write_text(svg, encoding="utf-8")
    return str(target_path)


def render_team_report_position_radar_svg(result: Dict, output_path: Optional[str] = None) -> str:
    """Render a minimalist radar plot for team reports (placement only)."""
    rounds = result["rounds"]
    if not rounds:
        raise ValueError("No round data available for placement radar rendering.")

    axes = list(rounds)
    axes.append(
        {
            "round_name": "Puzzle",
            "position": result.get("puzzle_position"),
            "total_teams": result.get("puzzle_total_teams", 0),
        }
    )

    if output_path is not None and output_path.strip():
        target_path = Path(output_path.strip())
    else:
        safe_team = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in result["team_name"].strip()).strip("_")
        if not safe_team:
            safe_team = "team"
        target_path = Path("data") / "tmp" / f"team_radar_pos_{safe_team}_{result['year']}.svg"
    target_path.parent.mkdir(parents=True, exist_ok=True)

    width = 980
    height = 980
    center_x = width / 2
    center_y = height / 2
    radius = 360
    ring_count = 5

    def polar_point(normalized_value: float, angle: float):
        normalized = max(0.0, min(1.0, normalized_value))
        distance = radius * normalized
        return center_x + math.cos(angle) * distance, center_y + math.sin(angle) * distance

    def full_radius_point(angle: float):
        return center_x + math.cos(angle) * radius, center_y + math.sin(angle) * radius

    count = len(axes)
    polygon_points = []
    labels = []
    spokes = []

    for index, row in enumerate(axes):
        angle = -math.pi / 2 + (2 * math.pi * index / count)
        position = row.get("position")
        total_teams = row.get("total_teams") or 0

        if position is None or total_teams <= 0:
            normalized_pos = 0.0
            pos_text = "Pos. -"
        elif total_teams == 1:
            normalized_pos = 1.0
            pos_text = "Pos. 1"
        else:
            normalized_pos = max(0.0, min(1.0, (total_teams - float(position)) / (total_teams - 1)))
            pos_text = f"Pos. {int(position)}"

        px, py = polar_point(normalized_pos, angle)
        polygon_points.append((px, py))

        sx, sy = full_radius_point(angle)
        spokes.append(
            f'<line x1="{center_x:.1f}" y1="{center_y:.1f}" x2="{sx:.1f}" y2="{sy:.1f}" stroke="#d6dbe6" stroke-width="1" />'
        )

        lx, ly = center_x + math.cos(angle) * (radius + 38), center_y + math.sin(angle) * (radius + 38)
        labels.append(
            f'<text x="{lx:.1f}" y="{ly - 8:.1f}" text-anchor="middle" font-size="21" font-weight="600" fill="#1f2937">{escape(row["round_name"])}</text>'
            f'<text x="{lx:.1f}" y="{ly + 13:.1f}" text-anchor="middle" font-size="17" fill="#4b5563">{escape(pos_text)}</text>'
        )

    rings = []
    for step in range(1, ring_count + 1):
        ring_radius = radius * step / ring_count
        rings.append(
            f'<circle cx="{center_x:.1f}" cy="{center_y:.1f}" r="{ring_radius:.1f}" fill="none" stroke="#d6dbe6" stroke-width="1" />'
        )

    points_text = " ".join(f"{x:.1f},{y:.1f}" for x, y in polygon_points)
    markers = "\n".join(
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4.5" fill="#f97316" stroke="#ffffff" stroke-width="2" />'
        for x, y in polygon_points
    )

    svg = f'''<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">
  <rect width="100%" height="100%" fill="#ffffff" />
  <g opacity="0.95">
    {''.join(rings)}
    {''.join(spokes)}
  </g>
  <polygon points="{points_text}" fill="#f97316" fill-opacity="0.18" stroke="#f97316" stroke-width="3" />
  {markers}
  <g>
    {''.join(labels)}
  </g>
</svg>
'''

    target_path.write_text(svg, encoding="utf-8")
    return str(target_path)


def render_team_report_event_bars_svg(result: Dict, output_path: Optional[str] = None) -> str:
    """Render a wide season event bar chart for points and placement."""
    events = result.get("season_events", [])
    if not events:
        raise ValueError("No event data available for season chart rendering.")

    if output_path is not None and output_path.strip():
        target_path = Path(output_path.strip())
    else:
        safe_team = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in result["team_name"].strip()).strip("_")
        if not safe_team:
            safe_team = "team"
        target_path = Path("data") / "tmp" / f"team_events_{safe_team}_{result['year']}.svg"
    target_path.parent.mkdir(parents=True, exist_ok=True)

    width = 1600
    height = 760
    margin_left = 95
    margin_right = 45
    margin_top = 48
    margin_bottom = 155
    plot_width = width - margin_left - margin_right
    plot_height = height - margin_top - margin_bottom
    baseline_y = margin_top + plot_height

    points_axis_min = float(result.get("points_axis_min", 30.0))
    points_axis_max = float(result.get("points_axis_max", points_axis_min))
    position_axis_min = 1.0
    position_axis_max = float(result.get("position_axis_max", 1.0))

    event_slot_width = plot_width / max(1, len(events))
    group_width = min(110.0, event_slot_width * 0.72)
    bar_width = min(40.0, group_width * 0.36)
    bar_gap = min(14.0, group_width * 0.12)

    def points_height(points_value: float) -> float:
        if points_axis_max <= points_axis_min:
            normalized = 1.0 if points_value >= points_axis_max else 0.0
        else:
            normalized = (points_value - points_axis_min) / (points_axis_max - points_axis_min)
        return plot_height * max(0.0, min(1.0, normalized))

    def position_height(position_value: Optional[int]) -> float:
        if position_value is None:
            return 0.0
        if position_axis_max <= position_axis_min:
            return plot_height
        normalized = (position_axis_max - float(position_value)) / (position_axis_max - position_axis_min)
        return plot_height * max(0.0, min(1.0, normalized))

    grid_lines = []
    for step in range(6):
        y = margin_top + plot_height * step / 5
        grid_lines.append(
            f'<line x1="{margin_left:.1f}" y1="{y:.1f}" x2="{width - margin_right:.1f}" y2="{y:.1f}" stroke="#e5e7eb" stroke-width="1" />'
        )

    bars = []
    labels = []
    value_labels = []
    x_axis = [
        f'<line x1="{margin_left:.1f}" y1="{baseline_y:.1f}" x2="{width - margin_right:.1f}" y2="{baseline_y:.1f}" stroke="#cbd5e1" stroke-width="1.5" />'
    ]

    for idx, event in enumerate(events):
        group_center = margin_left + event_slot_width * idx + event_slot_width / 2
        points_value = float(event.get("total_points") or 0)
        position_value = event.get("position")

        points_bar_height = points_height(points_value)
        position_bar_height = position_height(position_value)

        points_x = group_center - bar_gap / 2 - bar_width
        position_x = group_center + bar_gap / 2
        points_y = baseline_y - points_bar_height
        position_y = baseline_y - position_bar_height

        bars.append(
            f'<rect x="{points_x:.1f}" y="{points_y:.1f}" width="{bar_width:.1f}" height="{points_bar_height:.1f}" rx="7" fill="#2563eb" />'
        )
        bars.append(
            f'<rect x="{position_x:.1f}" y="{position_y:.1f}" width="{bar_width:.1f}" height="{position_bar_height:.1f}" rx="7" fill="#f97316" />'
        )

        points_label_x = points_x + bar_width / 2
        points_label_y = max(20.0, points_y - 42)
        position_label_x = position_x + bar_width / 2
        position_label_y = max(20.0, position_y - 42)
        value_labels.append(
            f'<text x="{points_label_x:.1f}" y="{points_label_y:.1f}" text-anchor="middle" font-size="16" font-weight="600" fill="#1e3a8a" transform="rotate(-90 {points_label_x:.1f} {points_label_y:.1f})">{points_value:.0f} Pts</text>'
        )
        pos_label = f"Pos. {int(position_value)}" if position_value is not None else "Pos. -"
        value_labels.append(
            f'<text x="{position_label_x:.1f}" y="{position_label_y:.1f}" text-anchor="middle" font-size="16" font-weight="600" fill="#c2410c" transform="rotate(-90 {position_label_x:.1f} {position_label_y:.1f})">{pos_label}</text>'
        )

        date_text = escape(str(event.get("event_date", "")))
        location_raw = str(event.get("location", "")).strip()
        if location_raw.casefold() == "gloriousbastards":
            location_raw = "Bastards"
        location_text = escape(location_raw[:18])
        labels.append(
            f'<text x="{group_center:.1f}" y="{baseline_y + 40:.1f}" text-anchor="end" font-size="18" font-weight="600" fill="#111827" transform="rotate(-90 {group_center:.1f} {baseline_y + 40:.1f})">{date_text}</text>'
            f'<text x="{group_center + 22:.1f}" y="{baseline_y + 40:.1f}" text-anchor="end" font-size="16" fill="#6b7280" transform="rotate(-90 {group_center + 22:.1f} {baseline_y + 40:.1f})">{location_text}</text>'
        )

    svg = f'''<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">
  <rect width="100%" height="100%" fill="#ffffff" />
  <g opacity="0.95">{''.join(grid_lines)}</g>
  <g>{''.join(x_axis)}</g>
  <g>{''.join(bars)}</g>
  <g>{''.join(value_labels)}</g>
  <g>{''.join(labels)}</g>
</svg>
'''

    target_path.write_text(svg, encoding="utf-8")
    return str(target_path)


def print_team_radar_report(
    team_name: str,
    year: int,
    min_events: int = 2,
    output_path: Optional[str] = None,
    db_path: str = DB_PATH_DEFAULT,
) -> None:
    """Print a team radar report and export an SVG radar plot."""
    result = get_team_radar_report(team_name=team_name, year=year, min_events=min_events, db_path=db_path)

    print(f"Radar report for {result['team_name']} ({result['year']})")
    print(f"Minimum events per round: {result['min_events']}")
    print()

    if not result["rounds"]:
        print("No round data found for this team in this year.")
        return

    print(f"{'Round':20}  {'Avg':>6}  {'Pos':>5}  {'Of':>4}  {'Norm Avg':>8}  {'Norm Pos':>8}")
    print("""--------------------  ------  -----  ----  --------  --------""")

    if not any(row["avg_points"] is not None for row in result["rounds"]):
        print("No round data found for this team in this year.")
        return

    for row in result["rounds"]:
        avg_text = f"{row['avg_points']:.2f}" if row["avg_points"] is not None else "-"
        pos_text = f"{row['position']}" if row["position"] is not None else "-"
        of_text = f"{row['total_teams']}" if row["total_teams"] else "-"
        print(
            f"{row['round_name'][:20]:20}  {avg_text:>6}  {pos_text:>5}  {of_text:>4}  {row['avg_score']:>8.2f}  {row['placement_score']:>8.2f}"
        )

    svg_path = render_team_radar_svg(result, output_path=output_path)
    print()
    print(f"Radar plot saved to: {svg_path}")


def get_team_bonus_efficiency_report(
    team_name: str,
    year: int,
    db_path: str = DB_PATH_DEFAULT,
) -> Dict:
    """Return per-event bonus efficiency and average for one team."""
    season_result = get_team_season_results(team_name, year, db_path)
    events = season_result["events"]

    team_ids = [event["team_id"] for event in events if event.get("team_id") is not None]
    score_rows: Dict[int, List[sqlite3.Row]] = {}
    if team_ids:
        placeholders = ",".join("?" * len(team_ids))
        with _connect(db_path) as conn:
            rows = conn.execute(
                f"""
                SELECT team_id, round_name, points
                FROM team_scores
                WHERE team_id IN ({placeholders})
                """,
                team_ids,
            ).fetchall()
        for row in rows:
            score_rows.setdefault(row["team_id"], []).append(row)

    result_events = []
    efficiency_values = []

    for event in events:
        selected_bonus_round = (event.get("bonus_round") or "").strip()
        rows_for_team = score_rows.get(event.get("team_id"), [])

        possible_candidates = []
        achieved_bonus_points = 0.0

        for row in rows_for_team:
            round_name = str(row["round_name"])
            raw_points = row["points"]
            if raw_points is None:
                continue

            observed_points = max(0.0, float(raw_points))
            if selected_bonus_round and round_name.casefold() == selected_bonus_round.casefold():
                observed_points = float(math.floor(observed_points / 2.0))
                achieved_bonus_points = observed_points

            possible_candidates.append(_bonus_points_from_normal_points(round_name, observed_points))

        possible_bonus_points = max(possible_candidates) if possible_candidates else 0.0
        bonus_efficiency = None
        if possible_bonus_points > 0.0:
            bonus_efficiency = achieved_bonus_points / possible_bonus_points
            efficiency_values.append(bonus_efficiency)

        result_events.append(
            {
                **event,
                "achieved_bonus_points": achieved_bonus_points,
                "possible_bonus_points": possible_bonus_points,
                "bonus_efficiency": bonus_efficiency,
            }
        )

    average_bonus_efficiency = (
        sum(efficiency_values) / len(efficiency_values) if efficiency_values else None
    )

    return {
        "team_name": season_result["team_name"],
        "year": year,
        "events": result_events,
        "average_bonus_efficiency": average_bonus_efficiency,
    }


def print_team_bonus_efficiency_report(
    team_name: str,
    year: int,
    db_path: str = DB_PATH_DEFAULT,
) -> None:
    """Print per-event bonus efficiency and its average for one team."""
    result = get_team_bonus_efficiency_report(team_name, year, db_path)
    events = result["events"]

    print(f"Bonus efficiency report for {result['team_name']} ({result['year']})")
    print()

    if not events:
        print("No events found for this team in this year.")
        return

    print(f"{'Date':10}  {'Location':20}  {'Bonus Round':14}  {'Achieved':>8}  {'Possible':>8}  {'Eff':>7}")
    print("""----------  --------------------  --------------  --------  --------  -------""")

    for event in events:
        efficiency = event["bonus_efficiency"]
        efficiency_text = "-" if efficiency is None else f"{efficiency * 100:6.1f}%"
        print(
            f"{event['event_date']:10}  {event['location'][:20]:20}  {(event.get('bonus_round') or '-')[:14]:14}  {event['achieved_bonus_points']:>8.1f}  {event['possible_bonus_points']:>8.1f}  {efficiency_text:>7}"
        )

    print("""----------  --------------------  --------------  --------  --------  -------""")
    average = result["average_bonus_efficiency"]
    if average is None:
        print("Average bonus efficiency: -")
    else:
        print(f"Average bonus efficiency: {average * 100:.1f}%")


def get_bonus_details_report(
    team_name: str,
    year: int,
    db_path: str = DB_PATH_DEFAULT,
) -> Dict:
    """Return hypothetical bonus totals per eligible round for one team and year."""
    canonical_team = _canonical_team_name(team_name)
    season_result = get_team_season_results(team_name, year, db_path)
    events = season_result["events"]

    team_ids = [event["team_id"] for event in events if event.get("team_id") is not None]
    if not team_ids:
        return {
            "team_name": canonical_team,
            "year": year,
            "events_count": 0,
            "rounds": [],
        }

    placeholders = ",".join("?" * len(team_ids))
    with _connect(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT ts.team_id, ts.round_name, ts.points, qt.bonus_round
            FROM team_scores ts
            JOIN quiz_teams qt ON qt.id = ts.team_id
            WHERE ts.team_id IN ({placeholders})
              AND ts.points IS NOT NULL
            """,
            team_ids,
        ).fetchall()

    per_round: Dict[str, Dict[str, float]] = {}
    for row in rows:
        round_name = str(row["round_name"])
        if round_name in BONUS_DETAILS_EXCLUDED_ROUNDS:
            continue

        normalized_points = _normalized_round_points(round_name, row["points"], row["bonus_round"])
        if normalized_points is None:
            continue

        bucket = per_round.setdefault(
            round_name,
            {
                "round_name": round_name,
                "events": 0,
                "normal_points_total": 0.0,
                "hypothetical_bonus_points_total": 0.0,
            },
        )
        bucket["events"] += 1
        bucket["normal_points_total"] += float(normalized_points)
        bucket["hypothetical_bonus_points_total"] += _bonus_details_points_from_normal_points(
            round_name,
            normalized_points,
        )

    round_order = CATEGORY_ORDER
    round_rows = []
    for row in sorted(per_round.values(), key=lambda item: round_order.get(item["round_name"], 999)):
        events_count = int(row["events"])
        normal_total = float(row["normal_points_total"])
        bonus_total = float(row["hypothetical_bonus_points_total"])
        round_rows.append(
            {
                **row,
                "normal_points_avg": (normal_total / events_count) if events_count else 0.0,
                "hypothetical_bonus_points_avg": (bonus_total / events_count) if events_count else 0.0,
            }
        )

    return {
        "team_name": canonical_team,
        "year": year,
        "events_count": len(events),
        "rounds": round_rows,
    }


def print_bonus_details_report(
    team_name: str,
    year: int,
    db_path: str = DB_PATH_DEFAULT,
) -> None:
    """Print hypothetical bonus totals per category for one team and year."""
    result = get_bonus_details_report(team_name=team_name, year=year, db_path=db_path)
    rounds = result["rounds"]

    print(f"Bonus Details for {result['team_name']} ({result['year']})")
    print(f"Events: {result['events_count']}")
    print("Excluded: Puzzle, Bilderrunde")
    print()

    if not rounds:
        print("No eligible round data found for this team in this year.")
        return

    print(
        f"{'Category':20}  {'Events':>6}  {'Normal Avg':>10}  {'Bonus Avg':>9}  {'Bonus Total':>11}"
    )
    print("""--------------------  ------  ----------  ---------  -----------""")
    for row in rounds:
        print(
            f"{row['round_name'][:20]:20}  {row['events']:>6}  {row['normal_points_avg']:>10.2f}  "
            f"{row['hypothetical_bonus_points_avg']:>9.3f}  {row['hypothetical_bonus_points_total']:>11.3f}"
        )


def get_team_profile_report(
    team_name: str,
    year: int,
    min_events: int = 2,
    db_path: str = DB_PATH_DEFAULT,
) -> Dict:
    """Return a consolidated team profile summary with radar chart output."""
    season_result = get_team_season_results(team_name, year, db_path)
    averages_result = get_team_round_averages(team_name, year, db_path)
    overall_averages_result = get_overall_round_averages(year, db_path)
    championship = get_championship_standings(year, db_path)
    radar_result = get_team_radar_report(team_name, year, min_events=min_events, db_path=db_path)
    radar_render_input = {
        **radar_result,
        "puzzle_average": averages_result["puzzle_average"],
        "puzzle_max_points": TEAM_REPORT_PUZZLE_MAX_POINTS,
        "overall_round_averages": overall_averages_result["round_averages"],
        "overall_puzzle_average": overall_averages_result["puzzle_average"],
    }
    puzzle_ranking = get_team_puzzle_ranking(team_name, year, min_events=min_events, db_path=db_path)
    radar_position_render_input = {
        **radar_result,
        "puzzle_position": puzzle_ranking["position"],
        "puzzle_total_teams": puzzle_ranking["total_teams"],
    }
    event_chart_render_input = {
        "team_name": season_result["team_name"],
        "year": year,
        "season_events": season_result["events"],
        "position_axis_max": float(championship["teams_count"] or 1),
        "points_axis_min": 30.0,
    }

    with _connect(db_path) as conn:
        best_total_row = conn.execute(
            """
            SELECT MAX(total) AS max_total
            FROM quiz_teams
            WHERE total IS NOT NULL
            """
        ).fetchone()
    event_chart_render_input["points_axis_max"] = float(best_total_row["max_total"]) if best_total_row and best_total_row["max_total"] is not None else 30.0
    radar_svg_path = render_team_report_radar_svg(radar_render_input)
    radar_position_svg_path = render_team_report_position_radar_svg(radar_position_render_input)

    bonus_efficiency_result = get_team_bonus_efficiency_report(team_name, year, db_path)
    events = bonus_efficiency_result["events"]

    total_points = sum(event["total_points"] or 0 for event in events)
    participation_count = len(events)
    average_points = (total_points / participation_count) if participation_count else None
    average_bonus_efficiency = bonus_efficiency_result["average_bonus_efficiency"]

    best_result = None
    if events:
        best_result = max(events, key=lambda event: event["total_points"] or 0)

    best_bonus_category = None
    if averages_result["round_averages"]:
        best_bonus_category = max(
            averages_result["round_averages"],
            key=lambda row: row["avg_points"] if row["avg_points"] is not None else float("-inf"),
        )

    championship_place = None
    championship_points = None
    for position, row in enumerate(championship["standings"], start=1):
        if row["team_name"].casefold() == season_result["team_name"].casefold():
            championship_place = position
            championship_points = row["points"]
            break

    return {
        "team_name": season_result["team_name"],
        "year": year,
        "participation_count": participation_count,
        "year_events_count": championship["events_count"],
        "teams_total": championship["teams_count"],
        "championship_points": championship_points,
        "championship_place": championship_place,
        "average_points": average_points,
        "bonus_efficiency_avg": average_bonus_efficiency,
        "best_bonus_category": best_bonus_category,
        "best_result": best_result,
        "radar_svg_path": radar_svg_path,
        "radar_position_svg_path": radar_position_svg_path,
        "event_chart_svg_path": render_team_report_event_bars_svg(event_chart_render_input),
        "season_events": events,
        "radar_rounds": radar_result["rounds"],
        "puzzle_average": averages_result["puzzle_average"],
        "puzzle_max_points": TEAM_REPORT_PUZZLE_MAX_POINTS,
        "round_averages": averages_result["round_averages"],
    }


def print_team_round_averages(team_name: str, year: int, db_path: str = DB_PATH_DEFAULT) -> None:
    """Print average points per round for a team in a given year."""
    result = get_team_round_averages(team_name, year, db_path)
    
    print(f"Round averages for {result['team_name']} ({result['year']})")
    print()
    
    if not result["round_averages"]:
        print("No data found for this team in this year.")
        return
    
    print(f"{'Round':>20}  {'Avg Points':>11}  {'Events'}")
    print("""--------------------  -----------  ------""")
    
    for round_info in result["round_averages"]:
        print(
            f"{round_info['round_name']:>20}  {round_info['avg_points']:>11.2f}  {round_info['appearances']:>6}"
        )
    
    print("""--------------------  -----------  ------""")
    if result["puzzle_average"] is not None:
        print(f"Puzzle average: {result['puzzle_average']:.2f}")


def get_consistency_report(year: int, min_events: int = 2, db_path: str = DB_PATH_DEFAULT) -> Dict:
    """Return team consistency metrics for a given year.

    Consistency is measured via standard deviation of event totals.
    Lower stddev means more consistent performance.
    """
    year_prefix = f"{year:04d}-%"

    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                e.id AS event_id,
                t.team_name,
                t.total
            FROM quiz_events e
            JOIN quiz_teams t ON t.event_id = e.id
            WHERE e.event_date LIKE ?
            ORDER BY e.event_date ASC, e.location ASC
            """,
            (year_prefix,),
        ).fetchall()

    by_team: Dict[str, Dict[int, int]] = {}
    for row in rows:
        canonical = _canonical_team_name(row["team_name"])
        event_id = row["event_id"]
        total = row["total"] if row["total"] is not None else 0
        if canonical not in by_team:
            by_team[canonical] = {}

        # If aliases accidentally appear twice in one event, keep the higher total.
        previous = by_team[canonical].get(event_id)
        if previous is None or total > previous:
            by_team[canonical][event_id] = total

    standings = []
    for team_name, event_totals_map in by_team.items():
        totals = list(event_totals_map.values())
        events_count = len(totals)
        if events_count < min_events:
            continue

        avg_points = sum(totals) / events_count
        variance = sum((x - avg_points) ** 2 for x in totals) / events_count
        stddev = variance ** 0.5
        cv = (stddev / avg_points * 100) if avg_points > 0 else 0.0

        standings.append(
            {
                "team_name": team_name,
                "events": events_count,
                "avg_points": avg_points,
                "stddev": stddev,
                "cv_percent": cv,
                "min_points": min(totals),
                "max_points": max(totals),
            }
        )

    standings.sort(key=lambda s: (-s["avg_points"], s["stddev"], s["team_name"].lower()))

    return {
        "year": year,
        "min_events": min_events,
        "teams_count": len(standings),
        "standings": standings,
    }


def print_consistency_report(year: int, min_events: int = 2, db_path: str = DB_PATH_DEFAULT) -> None:
    """Print team consistency report for a given year."""
    result = get_consistency_report(year=year, min_events=min_events, db_path=db_path)
    standings = result["standings"]

    print(f"Consistency report {result['year']}")
    print(f"Minimum events: {result['min_events']}")
    print(f"Teams: {result['teams_count']}")
    print()

    if not standings:
        print("No teams found for this year and filter.")
        return

    print(
        f"{'Pos':>4}  {'Team':30}  {'Events':>6}  {'Avg':>6}  {'StdDev':>7}  {'CV%':>6}  {'Max':>4}  {'Min':>4}"
    )
    print("""----  ------------------------------  ------  ------  -------  ------  ----  ----""")

    for pos, team in enumerate(standings, start=1):
        print(
            f"{pos:>4}  {team['team_name'][:30]:30}  {team['events']:>6}  {team['avg_points']:>6.2f}  {team['stddev']:>7.2f}  {team['cv_percent']:>6.2f}  {team['max_points']:>4}  {team['min_points']:>4}"
        )


def get_round_difficulty_report(year: int, db_path: str = DB_PATH_DEFAULT) -> Dict:
    """Return round difficulty metrics for a given year.

    Difficulty is measured by lower average points (harder rounds first).
    Bonus-round points are normalized back to normal scoring before aggregation.
    """
    year_prefix = f"{year:04d}-%"
    round_order = CATEGORY_ORDER

    with _connect(db_path) as conn:
        events_count_row = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM quiz_events
            WHERE event_date LIKE ?
            """,
            (year_prefix,),
        ).fetchone()

        rows = conn.execute(
            """
            SELECT
                ts.round_name,
                CASE
                    WHEN ts.round_name = qt.bonus_round THEN
                        CASE
                            WHEN ts.points % 2 = 0 THEN ts.points / 2
                            ELSE (ts.points - 1) / 2
                        END
                    ELSE ts.points
                END AS adjusted_points
            FROM team_scores ts
            JOIN quiz_teams qt ON qt.id = ts.team_id
            JOIN quiz_events e ON e.id = qt.event_id
            WHERE e.event_date LIKE ?
              AND ts.points IS NOT NULL
            """,
            (year_prefix,),
        ).fetchall()
        puzzle_rows = conn.execute(
            """
            SELECT qt.puzzle_points
            FROM quiz_teams qt
            JOIN quiz_events e ON e.id = qt.event_id
            WHERE e.event_date LIKE ?
              AND qt.puzzle_points IS NOT NULL
            """,
            (year_prefix,),
        ).fetchall()

    grouped: Dict[str, List[float]] = {}
    for row in rows:
        round_name = row["round_name"]
        adjusted_points = float(row["adjusted_points"])
        grouped.setdefault(round_name, []).append(adjusted_points)
    grouped[PUZZLE_NAME] = [float(row["puzzle_points"]) for row in puzzle_rows]

    rounds = []
    for round_name, values in grouped.items():
        count = len(values)
        if count == 0:
            continue

        avg_points = sum(values) / count
        variance = sum((x - avg_points) ** 2 for x in values) / count
        stddev = variance ** 0.5

        rounds.append(
            {
                "round_name": round_name,
                "samples": count,
                "avg_points": avg_points,
                "reachable_percent": (
                    avg_points
                    / (
                        TEAM_REPORT_PUZZLE_MAX_POINTS
                        if round_name == PUZZLE_NAME
                        else TEAM_REPORT_ROUND_MAX_POINTS.get(round_name, 5)
                    )
                    * 100
                ),
                "stddev": stddev,
                "min_points": min(values),
                "max_points": max(values),
            }
        )

    rounds.sort(key=lambda r: round_order.get(r["round_name"], 999))

    return {
        "year": year,
        "events_count": events_count_row["c"] if events_count_row else 0,
        "rounds_count": len(rounds),
        "rounds": rounds,
    }


def print_round_difficulty_report(year: int, db_path: str = DB_PATH_DEFAULT) -> None:
    """Print round difficulty report for a given year."""
    result = get_round_difficulty_report(year=year, db_path=db_path)
    rounds = result["rounds"]

    print(f"Round difficulty report {result['year']}")
    print(f"Events: {result['events_count']}")
    print(f"Rounds: {result['rounds_count']}")
    print()

    if not rounds:
        print("No round data found for this year.")
        return

    print(f"{'Pos':>4}  {'Round':20}  {'Avg':>6}  {'StdDev':>7}  {'Max':>4}  {'Min':>4}  {'Samples':>7}")
    print("""----  --------------------  ------  -------  ----  ----  -------""")
    for pos, row in enumerate(rounds, start=1):
        print(
            f"{pos:>4}  {row['round_name'][:20]:20}  {row['avg_points']:>6.2f}  {row['stddev']:>7.2f}  {row['max_points']:>4.1f}  {row['min_points']:>4.1f}  {row['samples']:>7}"
        )


def get_event_difficulty_report(
    db_path: str = DB_PATH_DEFAULT,
    event_id: Optional[int] = None,
    source_file: Optional[str] = None,
    event_date: Optional[str] = None,
    location: Optional[str] = None,
) -> Dict:
    """Compare round averages in one event with all other events of the same year."""
    resolved_event_id = _resolve_event_id(
        db_path, event_id=event_id, source_file=source_file, event_date=event_date, location=location
    )

    with _connect(db_path) as conn:
        event = conn.execute(
            """
            SELECT id, event_date, location, source_file
            FROM quiz_events
            WHERE id = ?
            """,
            (resolved_event_id,),
        ).fetchone()
        if event is None:
            raise ValueError(f"No event found with id={resolved_event_id}")

        year_prefix = f"{int(event['event_date'][:4]):04d}-%"

        event_rows = conn.execute(
            """
            SELECT
                ts.round_name,
                AVG(
                    CASE
                        WHEN ts.round_name = qt.bonus_round THEN
                            CASE
                                WHEN ts.points % 2 = 0 THEN ts.points / 2
                                ELSE (ts.points - 1) / 2
                            END
                        ELSE ts.points
                    END
                ) AS avg_points,
                COUNT(*) AS samples
            FROM team_scores ts
            JOIN quiz_teams qt ON qt.id = ts.team_id
            WHERE qt.event_id = ?
              AND ts.points IS NOT NULL
            GROUP BY ts.round_name
            """,
            (resolved_event_id,),
        ).fetchall()

        other_rows = conn.execute(
            """
            SELECT
                ts.round_name,
                AVG(
                    CASE
                        WHEN ts.round_name = qt.bonus_round THEN
                            CASE
                                WHEN ts.points % 2 = 0 THEN ts.points / 2
                                ELSE (ts.points - 1) / 2
                            END
                        ELSE ts.points
                    END
                ) AS avg_points,
                COUNT(*) AS samples
            FROM team_scores ts
            JOIN quiz_teams qt ON qt.id = ts.team_id
            JOIN quiz_events e ON e.id = qt.event_id
            WHERE e.event_date LIKE ?
              AND qt.event_id != ?
              AND ts.points IS NOT NULL
            GROUP BY ts.round_name
            """,
            (year_prefix, resolved_event_id),
        ).fetchall()
        event_puzzle_row = conn.execute(
            """
            SELECT AVG(puzzle_points) AS avg_points, COUNT(*) AS samples
            FROM quiz_teams
            WHERE event_id = ?
              AND puzzle_points IS NOT NULL
            """,
            (resolved_event_id,),
        ).fetchone()
        other_puzzle_row = conn.execute(
            """
            SELECT AVG(qt.puzzle_points) AS avg_points, COUNT(*) AS samples
            FROM quiz_teams qt
            JOIN quiz_events e ON e.id = qt.event_id
            WHERE e.event_date LIKE ?
              AND qt.event_id != ?
              AND qt.puzzle_points IS NOT NULL
            """,
            (year_prefix, resolved_event_id),
        ).fetchone()

    event_map = {row["round_name"]: {"avg_points": row["avg_points"], "samples": row["samples"]} for row in event_rows}
    other_map = {row["round_name"]: {"avg_points": row["avg_points"], "samples": row["samples"]} for row in other_rows}
    if event_puzzle_row["avg_points"] is not None:
        event_map[PUZZLE_NAME] = dict(event_puzzle_row)
    if other_puzzle_row["avg_points"] is not None:
        other_map[PUZZLE_NAME] = dict(other_puzzle_row)

    round_order = CATEGORY_ORDER
    round_names = sorted(
        set(event_map.keys()) | set(other_map.keys()),
        key=lambda name: round_order.get(name, 999),
    )

    rounds = []
    for round_name in round_names:
        event_avg = event_map.get(round_name, {}).get("avg_points")
        other_avg = other_map.get(round_name, {}).get("avg_points")
        diff = (event_avg - other_avg) if event_avg is not None and other_avg is not None else None

        rounds.append(
            {
                "round_name": round_name,
                "event_avg": event_avg,
                "other_avg": other_avg,
                "diff": diff,
                "event_samples": event_map.get(round_name, {}).get("samples", 0),
                "other_samples": other_map.get(round_name, {}).get("samples", 0),
            }
        )

    return {
        "event": dict(event),
        "year": int(event["event_date"][:4]),
        "rounds": rounds,
    }


def print_event_difficulty_report(
    db_path: str = DB_PATH_DEFAULT,
    event_id: Optional[int] = None,
    source_file: Optional[str] = None,
    event_date: Optional[str] = None,
    location: Optional[str] = None,
) -> None:
    """Print event round-average comparison against other events in same year."""
    result = get_event_difficulty_report(
        db_path=db_path,
        event_id=event_id,
        source_file=source_file,
        event_date=event_date,
        location=location,
    )
    event = result["event"]

    print(f"Event difficulty report: {event['event_date']} @ {event['location']} ({event['source_file']})")
    print(f"Comparison baseline: all other events in {result['year']}")
    print()

    if not result["rounds"]:
        print("No round data found for this event.")
        return

    print(f"{'Round':20}  {'Event Avg':>9}  {'Other Avg':>9}  {'Diff':>8}  {'N_evt':>5}  {'N_oth':>5}")
    print("""--------------------  ---------  ---------  --------  -----  -----""")
    for row in result["rounds"]:
        event_avg_text = f"{row['event_avg']:.2f}" if row["event_avg"] is not None else "-"
        other_avg_text = f"{row['other_avg']:.2f}" if row["other_avg"] is not None else "-"
        diff_text = f"{row['diff']:+.2f}" if row["diff"] is not None else "-"
        print(
            f"{row['round_name'][:20]:20}  {event_avg_text:>9}  {other_avg_text:>9}  {diff_text:>8}  {row['event_samples']:>5}  {row['other_samples']:>5}"
        )


def get_theme_difficulty_report(
    year: Optional[int] = None,
    db_path: str = DB_PATH_DEFAULT,
) -> Dict:
    """Return average points by event theme for Puzzle, Bild and Surprise rounds."""
    with _connect(db_path) as conn:
        year_filter = ""
        params: List = []
        if year is not None:
            year_filter = " WHERE e.event_date LIKE ?"
            params.append(f"{year:04d}-%")

        puzzle_points_query = """
            SELECT qt.event_id, AVG(CAST(qt.puzzle_points AS REAL)) AS puzzle_average_points
            FROM quiz_teams qt
            GROUP BY qt.event_id
        """
        round_points_query = """
            SELECT
                qt.event_id,
                ts.round_name,
                AVG(
                    CASE
                        WHEN LOWER(COALESCE(qt.bonus_round, '')) = LOWER(ts.round_name) THEN
                            CASE
                                WHEN ts.points % 2 = 0 THEN ts.points / 2.0
                                ELSE (ts.points - 1) / 2.0
                            END
                        ELSE ts.points
                    END
                ) AS avg_points
            FROM team_scores ts
            JOIN quiz_teams qt ON qt.id = ts.team_id
            GROUP BY qt.event_id, ts.round_name
        """

        puzzle_rows = conn.execute(puzzle_points_query).fetchall()
        round_rows = conn.execute(round_points_query).fetchall()

        event_rows = conn.execute(
            f"""
            SELECT
                e.id AS event_id,
                e.event_date,
                e.location,
                et.puzzle_category,
                et.puzzle_solution,
                et.image_round_topic,
                et.surprise_round_topic
            FROM quiz_events e
            LEFT JOIN event_themes et ON et.event_id = e.id
            {year_filter}
            ORDER BY e.event_date ASC, e.location ASC
            """,
            params,
        ).fetchall()

    puzzle_by_event = {int(row["event_id"]): float(row["puzzle_average_points"]) for row in puzzle_rows if row["puzzle_average_points"] is not None}
    round_by_event: Dict[int, Dict[str, float]] = {}
    for row in round_rows:
        event_id = int(row["event_id"])
        round_name = str(row["round_name"])
        round_by_event.setdefault(event_id, {})[round_name] = float(row["avg_points"])

    events = []
    for row in event_rows:
        event_id = int(row["event_id"])
        events.append(
            {
                "event_id": event_id,
                "event_date": row["event_date"],
                "location": row["location"],
                "puzzle_category": row["puzzle_category"],
                "puzzle_solution": row["puzzle_solution"],
                "puzzle_average_points": puzzle_by_event.get(event_id),
                "image_round_topic": row["image_round_topic"],
                "image_average_points": round_by_event.get(event_id, {}).get("Bilderrunde"),
                "surprise_round_topic": row["surprise_round_topic"],
                "surprise_average_points": round_by_event.get(event_id, {}).get("Überraschung"),
            }
        )

    return {
        "year": year,
        "events_count": len(events),
        "events": events,
    }


def print_theme_difficulty_report(
    year: Optional[int] = None,
    db_path: str = DB_PATH_DEFAULT,
) -> None:
    """Print average points per round theme for each event."""
    result = get_theme_difficulty_report(year=year, db_path=db_path)
    events = result["events"]
    year_text = f" ({year})" if year is not None else ""

    print(f"Theme difficulty report{year_text}")
    print()

    if not events:
        print("No event data found.")
        return

    print(
        f"{'Date':10}  {'Location':20}  {'Puzzle':>12}  {'Puzzle Theme':16}  {'Puzzle Solution':18}  {'Image':>9}  {'Image Theme':16}  {'Surprise':>10}  {'Surprise Theme':16}"
    )
    print(
        """----------  --------------------  ------------  ----------------  ------------------  ---------  ----------------  ----------  ----------------"""
    )
    for event in events:
        puzzle_avg = "-" if event["puzzle_average_points"] is None else f"{event['puzzle_average_points']:.2f}"
        image_avg = "-" if event["image_average_points"] is None else f"{event['image_average_points']:.2f}"
        surprise_avg = "-" if event["surprise_average_points"] is None else f"{event['surprise_average_points']:.2f}"
        print(
            f"{event['event_date']:10}  "
            f"{(event['location'] or '-')[:20]:20}  "
            f"{puzzle_avg:>12}  "
            f"{(event['puzzle_category'] or '-')[:16]:16}  "
            f"{(event['puzzle_solution'] or '-')[:18]:18}  "
            f"{image_avg:>9}  "
            f"{(event['image_round_topic'] or '-')[:16]:16}  "
            f"{surprise_avg:>10}  "
            f"{(event['surprise_round_topic'] or '-')[:16]:16}"
        )


def get_puzzle_category_report(
    year: Optional[int] = None,
    db_path: str = DB_PATH_DEFAULT,
) -> Dict:
    """Return the average puzzle points per puzzle category (over all teams and events)."""
    events = get_theme_difficulty_report(year=year, db_path=db_path)["events"]
    year_filter = ""
    params: List = []
    if year is not None:
        year_filter = " AND e.event_date LIKE ?"
        params.append(f"{year:04d}-%")

    with _connect(db_path) as conn:
        score_rows = conn.execute(
            f"""
            SELECT et.puzzle_category, qt.event_id, qt.team_name, qt.puzzle_points
            FROM event_themes et
            JOIN quiz_events e ON e.id = et.event_id
            JOIN quiz_teams qt ON qt.event_id = e.id
            WHERE et.puzzle_category IS NOT NULL
              AND TRIM(et.puzzle_category) != ''
              AND qt.puzzle_points IS NOT NULL
              {year_filter}
            """,
            params,
        ).fetchall()

    grouped: Dict[str, Dict] = {}
    for event in events:
        category = (event["puzzle_category"] or "").strip()
        average = event["puzzle_average_points"]
        if not category or average is None:
            continue
        entry = grouped.setdefault(category.casefold(), {"category": category, "values": [], "solutions": []})
        entry["values"].append(float(average))
        if event["puzzle_solution"]:
            entry["solutions"].append(f"{event['puzzle_solution']} ({event['event_date']})")

    for row in score_rows:
        category = str(row["puzzle_category"]).strip()
        entry = grouped.get(category.casefold())
        if entry is None:
            continue
        scores_by_team_event = entry.setdefault("scores_by_team_event", {})
        key = (_canonical_team_name(row["team_name"]), int(row["event_id"]))
        score = float(row["puzzle_points"])
        previous = scores_by_team_event.get(key)
        if previous is None or score > previous:
            scores_by_team_event[key] = score

    categories = [
        {
            "category": entry["category"],
            "events": len(entry["values"]),
            "avg_points": sum(entry["values"]) / len(entry["values"]),
            "min_points": min(entry["scores_by_team_event"].values()),
            "max_points": max(entry["scores_by_team_event"].values()),
            "solutions": entry["solutions"],
        }
        for entry in grouped.values()
        if entry.get("scores_by_team_event")
    ]
    categories.sort(key=lambda c: (-c["avg_points"], c["category"]))

    return {"year": year, "categories": categories}


def print_puzzle_category_report(
    year: Optional[int] = None,
    db_path: str = DB_PATH_DEFAULT,
) -> None:
    """Print the average puzzle points per puzzle category."""
    result = get_puzzle_category_report(year=year, db_path=db_path)
    year_text = f" ({year})" if year is not None else ""
    print(f"Puzzle category report{year_text}")
    print()
    if not result["categories"]:
        print("No puzzle category data found.")
        return
    print(f"{'Category':24}  {'Events':>6}  {'Avg':>6}  {'Max':>6}  {'Min':>6}")
    print("------------------------  ------  ------  ------  ------")
    for c in result["categories"]:
        print(f"{c['category'][:24]:24}  {c['events']:>6}  {c['avg_points']:>6.2f}  {c['max_points']:>6.2f}  {c['min_points']:>6.2f}")


def get_round_strength_ranking(
    year: int,
    round_name: Optional[str] = None,
    min_events: int = 2,
    db_path: str = DB_PATH_DEFAULT,
) -> Dict:
    """Return league-wide team strength ranking per round for a given year."""
    year_prefix = f"{year:04d}-%"
    allowed_rounds = set(CATEGORY_NAMES)
    if round_name is not None and round_name not in allowed_rounds:
        raise ValueError(
            f"Unknown round '{round_name}'. Allowed values: {', '.join(CATEGORY_NAMES)}"
        )

    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                qt.team_name,
                ts.round_name,
                CASE
                    WHEN ts.round_name = qt.bonus_round THEN
                        CASE
                            WHEN ts.points % 2 = 0 THEN ts.points / 2
                            ELSE (ts.points - 1) / 2
                        END
                    ELSE ts.points
                END AS adjusted_points
            FROM team_scores ts
            JOIN quiz_teams qt ON qt.id = ts.team_id
            JOIN quiz_events e ON e.id = qt.event_id
            WHERE e.event_date LIKE ?
              AND ts.points IS NOT NULL
            """,
            (year_prefix,),
        ).fetchall()

    round_team_scores: Dict[str, Dict[str, List[float]]] = {}
    for row in rows:
        row_round = row["round_name"]
        if row_round not in allowed_rounds:
            continue
        if round_name is not None and row_round != round_name:
            continue

        team = _canonical_team_name(row["team_name"])
        round_team_scores.setdefault(row_round, {}).setdefault(team, []).append(float(row["adjusted_points"]))

    round_order = CATEGORY_ORDER
    rankings = []
    for row_round in sorted(round_team_scores.keys(), key=lambda r: round_order.get(r, 999)):
        team_rows = []
        for team_name, values in round_team_scores[row_round].items():
            events = len(values)
            if events < min_events:
                continue
            avg_points = sum(values) / events
            team_rows.append(
                {
                    "team_name": team_name,
                    "avg_points": avg_points,
                    "events": events,
                    "best": max(values),
                    "worst": min(values),
                }
            )

        team_rows.sort(key=lambda t: (-t["avg_points"], -t["events"], t["team_name"].lower()))
        rankings.append({"round_name": row_round, "teams": team_rows})

    if round_name in (None, PUZZLE_NAME):
        puzzle_teams = _get_puzzle_leaderboard(
            year=year,
            min_events=min_events,
            db_path=db_path,
        )
        rankings.append(
            {
                "round_name": PUZZLE_NAME,
                "teams": puzzle_teams,
            }
        )
        rankings.sort(key=lambda block: CATEGORY_ORDER.get(block["round_name"], 999))

    return {
        "year": year,
        "min_events": min_events,
        "rankings": rankings,
    }


def print_round_strength_ranking(
    year: int,
    round_name: Optional[str] = None,
    min_events: int = 2,
    top: int = 10,
    team_name: Optional[str] = None,
    db_path: str = DB_PATH_DEFAULT,
) -> None:
    """Print league-wide team strength ranking per round."""
    result = get_round_strength_ranking(
        year=year,
        round_name=round_name,
        min_events=min_events,
        db_path=db_path,
    )

    print(f"Round strength ranking {result['year']}")
    print(f"Minimum events per team/round: {result['min_events']}")
    selected_team = _canonical_team_name(team_name) if team_name else None
    if selected_team is not None:
        print(f"Team filter: {selected_team}")
    print()

    if not result["rankings"]:
        print("No round data found for this year and filter.")
        return

    for block in result["rankings"]:
        print(f"{block['round_name']}")
        if not block["teams"]:
            print("  No teams match the filter.")
            print()
            continue

        if selected_team is not None:
            selected_row = None
            for pos, team in enumerate(block["teams"], start=1):
                if team["team_name"].casefold() == selected_team.casefold():
                    selected_row = (pos, team)
                    break

            if selected_row is None:
                print("  Team not ranked in this round (filter/min-events).")
                print()
                continue

            pos, team = selected_row
            total_ranked = len(block["teams"])
            print(f"{'Pos':>4}  {'Team':30}  {'Avg':>6}  {'Events':>6}  {'Max':>5}  {'Min':>5}  {'Of':>4}")
            print("""----  ------------------------------  ------  ------  -----  -----  ----""")
            print(
                f"{pos:>4}  {team['team_name'][:30]:30}  {team['avg_points']:>6.2f}  {team['events']:>6}  {team['best']:>5.1f}  {team['worst']:>5.1f}  {total_ranked:>4}"
            )
            print()
            continue

        print(f"{'Pos':>4}  {'Team':30}  {'Avg':>6}  {'Events':>6}  {'Max':>5}  {'Min':>5}")
        print("""----  ------------------------------  ------  ------  -----  -----""")
        for pos, team in enumerate(block["teams"][:top], start=1):
            print(
                f"{pos:>4}  {team['team_name'][:30]:30}  {team['avg_points']:>6.2f}  {team['events']:>6}  {team['best']:>5.1f}  {team['worst']:>5.1f}"
            )
        print()


def _get_puzzle_leaderboard(
    year: int,
    min_events: int = 2,
    db_path: str = DB_PATH_DEFAULT,
) -> List[Dict]:
    """Return puzzle average ranking across teams for one year."""
    year_prefix = f"{year:04d}-%"

    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                qt.team_name,
                qt.event_id,
                qt.puzzle_points
            FROM quiz_teams qt
            JOIN quiz_events e ON e.id = qt.event_id
            WHERE e.event_date LIKE ?
              AND qt.puzzle_points IS NOT NULL
            """,
            (year_prefix,),
        ).fetchall()

    by_team: Dict[str, Dict[int, float]] = {}
    for row in rows:
        team = _canonical_team_name(row["team_name"])
        event_id = row["event_id"]
        value = float(row["puzzle_points"])
        by_team.setdefault(team, {})

        # If aliases appear multiple times in one event, keep the better puzzle score.
        previous = by_team[team].get(event_id)
        if previous is None or value > previous:
            by_team[team][event_id] = value

    ranking = []
    for team_name, per_event in by_team.items():
        values = list(per_event.values())
        events = len(values)
        if events < min_events:
            continue
        avg_points = sum(values) / events
        ranking.append(
            {
                "team_name": team_name,
                "avg_points": avg_points,
                "events": events,
                "best": max(values),
                "worst": min(values),
            }
        )

    ranking.sort(key=lambda row: (-row["avg_points"], -row["events"], row["team_name"].lower()))
    return ranking


def _get_points_average_leaderboard(
    year: int,
    min_events: int = 2,
    db_path: str = DB_PATH_DEFAULT,
) -> List[Dict]:
    """Return average total-points leaderboard across teams for one year."""
    year_prefix = f"{year:04d}-%"

    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                qt.team_name,
                qt.event_id,
                qt.total,
                qt.team_rank
            FROM quiz_teams qt
            JOIN quiz_events e ON e.id = qt.event_id
            WHERE e.event_date LIKE ?
            """,
            (year_prefix,),
        ).fetchall()

    # Keep one canonical row per team/event, preferring better rank then higher score.
    by_team_event: Dict[str, Dict[int, Dict]] = {}
    for row in rows:
        team_name = _canonical_team_name(row["team_name"])
        event_id = row["event_id"]
        candidate = {
            "rank": row["team_rank"] if row["team_rank"] is not None else 9999,
            "total": float(row["total"] if row["total"] is not None else 0),
        }

        by_team_event.setdefault(team_name, {})
        existing = by_team_event[team_name].get(event_id)
        if existing is None:
            by_team_event[team_name][event_id] = candidate
            continue

        if candidate["rank"] < existing["rank"] or (
            candidate["rank"] == existing["rank"] and candidate["total"] > existing["total"]
        ):
            by_team_event[team_name][event_id] = candidate

    ranking = []
    for team_name, per_event in by_team_event.items():
        totals = [row["total"] for row in per_event.values()]
        events = len(totals)
        if events < min_events:
            continue

        avg_points = sum(totals) / events
        ranking.append(
            {
                "team_name": team_name,
                "avg_points": avg_points,
                "events": events,
            }
        )

    ranking.sort(key=lambda row: (-row["avg_points"], -row["events"], row["team_name"].lower()))
    return ranking


def _get_bonus_efficiency_leaderboard(
    year: int,
    min_events: int = 2,
    db_path: str = DB_PATH_DEFAULT,
) -> List[Dict]:
    """Return bonus-efficiency leaderboard across teams for one year."""
    year_prefix = f"{year:04d}-%"

    with _connect(db_path) as conn:
        team_rows = conn.execute(
            """
            SELECT
                qt.id AS team_id,
                qt.team_name,
                qt.event_id,
                qt.team_rank,
                qt.total,
                qt.bonus_round
            FROM quiz_teams qt
            JOIN quiz_events e ON e.id = qt.event_id
            WHERE e.event_date LIKE ?
            """,
            (year_prefix,),
        ).fetchall()

    # Keep one row per canonical team/event for consistent alias handling.
    selected_by_team_event: Dict[str, Dict[int, Dict]] = {}
    selected_team_ids = []
    for row in team_rows:
        team_name = _canonical_team_name(row["team_name"])
        event_id = row["event_id"]
        candidate = {
            "team_id": row["team_id"],
            "bonus_round": row["bonus_round"],
            "rank": row["team_rank"] if row["team_rank"] is not None else 9999,
            "total": float(row["total"] if row["total"] is not None else 0),
        }

        selected_by_team_event.setdefault(team_name, {})
        existing = selected_by_team_event[team_name].get(event_id)
        if existing is None:
            selected_by_team_event[team_name][event_id] = candidate
            selected_team_ids.append(candidate["team_id"])
            continue

        if candidate["rank"] < existing["rank"] or (
            candidate["rank"] == existing["rank"] and candidate["total"] > existing["total"]
        ):
            selected_team_ids.append(candidate["team_id"])
            selected_by_team_event[team_name][event_id] = candidate

    score_rows: Dict[int, List[sqlite3.Row]] = {}
    unique_team_ids = sorted(set(selected_team_ids))
    if unique_team_ids:
        placeholders = ",".join("?" * len(unique_team_ids))
        with _connect(db_path) as conn:
            rows = conn.execute(
                f"""
                SELECT team_id, round_name, points
                FROM team_scores
                WHERE team_id IN ({placeholders})
                """,
                unique_team_ids,
            ).fetchall()
        for row in rows:
            score_rows.setdefault(row["team_id"], []).append(row)

    leaderboard = []
    for team_name, per_event in selected_by_team_event.items():
        efficiencies = []

        for event_row in per_event.values():
            selected_bonus_round = (event_row.get("bonus_round") or "").strip()
            rows_for_team = score_rows.get(event_row["team_id"], [])

            possible_candidates = []
            achieved_bonus_points = 0.0

            for score_row in rows_for_team:
                round_name = str(score_row["round_name"])
                raw_points = score_row["points"]
                if raw_points is None:
                    continue

                observed_points = max(0.0, float(raw_points))
                if selected_bonus_round and round_name.casefold() == selected_bonus_round.casefold():
                    observed_points = float(math.floor(observed_points / 2.0))
                    achieved_bonus_points = observed_points

                possible_candidates.append(_bonus_points_from_normal_points(round_name, observed_points))

            possible_bonus_points = max(possible_candidates) if possible_candidates else 0.0
            if possible_bonus_points > 0.0:
                efficiencies.append(achieved_bonus_points / possible_bonus_points)

        events = len(efficiencies)
        if events < min_events:
            continue

        leaderboard.append(
            {
                "team_name": team_name,
                "avg_efficiency": sum(efficiencies) / events,
                "events": events,
            }
        )

    leaderboard.sort(
        key=lambda row: (-row["avg_efficiency"], -row["events"], row["team_name"].lower())
    )
    return leaderboard


def get_leaders_report(
    year: int,
    min_events: int = 2,
    db_path: str = DB_PATH_DEFAULT,
) -> Dict:
    """Return a leaders summary for championship, averages, bonus efficiency and round categories."""
    standings = get_championship_standings(year=year, db_path=db_path)
    championship_leader = standings["standings"][0] if standings["standings"] else None

    points_avg_leaderboard = _get_points_average_leaderboard(
        year=year,
        min_events=min_events,
        db_path=db_path,
    )
    points_avg_leader = points_avg_leaderboard[0] if points_avg_leaderboard else None

    bonus_eff_leaderboard = _get_bonus_efficiency_leaderboard(
        year=year,
        min_events=min_events,
        db_path=db_path,
    )
    bonus_efficiency_leader = bonus_eff_leaderboard[0] if bonus_eff_leaderboard else None

    round_strength = get_round_strength_ranking(
        year=year,
        round_name=None,
        min_events=min_events,
        db_path=db_path,
    )
    category_leaders = []
    for block in round_strength["rankings"]:
        if not block["teams"]:
            continue
        best = block["teams"][0]
        category_leaders.append(
            {
                "category_name": block["round_name"],
                "team_name": best["team_name"],
                "avg_points": best["avg_points"],
                "events": best["events"],
            }
        )

    puzzle_leaderboard = _get_puzzle_leaderboard(year=year, min_events=min_events, db_path=db_path)
    puzzle_leader = puzzle_leaderboard[0] if puzzle_leaderboard else None
    if puzzle_leader is not None:
        category_leaders.append(
            {
                "category_name": "Puzzle",
                "team_name": puzzle_leader["team_name"],
                "avg_points": puzzle_leader["avg_points"],
                "events": puzzle_leader["events"],
            }
        )

    return {
        "year": year,
        "min_events": min_events,
        "events_count": standings["events_count"],
        "teams_count": standings["teams_count"],
        "championship_leader": championship_leader,
        "points_average_leader": points_avg_leader,
        "bonus_efficiency_leader": bonus_efficiency_leader,
        "category_leaders": category_leaders,
    }


def print_leaders_report(
    year: int,
    min_events: int = 2,
    db_path: str = DB_PATH_DEFAULT,
) -> None:
    """Print leaders summary for one year."""
    result = get_leaders_report(year=year, min_events=min_events, db_path=db_path)

    print(f"Leaders report {result['year']}")
    print(f"Events: {result['events_count']}")
    print(f"Teams: {result['teams_count']}")
    print(f"Minimum events for averages/efficiency/categories: {result['min_events']}")
    print()

    championship_leader = result["championship_leader"]
    if championship_leader is None:
        print("No championship data found for this year.")
    else:
        print(
            "Championship leader: "
            f"{championship_leader['team_name']} "
            f"({championship_leader['points']} pts, "
            f"{championship_leader['events_count']} events, "
            f"{championship_leader['wins']} wins)"
        )

    points_leader = result["points_average_leader"]
    if points_leader is None:
        print("Best point average: -")
    else:
        print(
            "Best point average: "
            f"{points_leader['team_name']} "
            f"({points_leader['avg_points']:.2f} pts/event, {points_leader['events']} events)"
        )

    bonus_leader = result["bonus_efficiency_leader"]
    if bonus_leader is None:
        print("Best bonus efficiency: -")
    else:
        print(
            "Best bonus efficiency: "
            f"{bonus_leader['team_name']} "
            f"({bonus_leader['avg_efficiency'] * 100:.1f}%, {bonus_leader['events']} events)"
        )

    print()
    print(f"{'Category':20}  {'Leader Team':30}  {'Avg':>6}  {'Events':>6}")
    print("""--------------------  ------------------------------  ------  ------""")

    if not result["category_leaders"]:
        print("No category data found for this year and filter.")
        return

    for row in result["category_leaders"]:
        print(
            f"{row['category_name'][:20]:20}  {row['team_name'][:30]:30}  {row['avg_points']:>6.2f}  {row['events']:>6}"
        )


def get_standing_progress_report(
    year: int,
    top: int = 20,
    db_path: str = DB_PATH_DEFAULT,
) -> Dict:
    """Return cumulative championship points per event for top teams in final standings."""
    if top < 1:
        raise ValueError("top must be at least 1")

    year_prefix = f"{year:04d}-%"
    with _connect(db_path) as conn:
        events = conn.execute(
            """
            SELECT id, event_date, location, source_file
            FROM quiz_events
            WHERE event_date LIKE ?
            ORDER BY event_date ASC, location ASC
            """,
            (year_prefix,),
        ).fetchall()

        events = [event for event in events if not is_finale(event["source_file"])]
        if not events:
            return {
                "year": year,
                "top": top,
                "events": [],
                "teams": [],
                "y_max": 0,
            }

        event_points: Dict[int, Dict[str, int]] = {}
        final_points: Dict[str, int] = {}

        for event in events:
            rows = conn.execute(
                """
                SELECT team_name, team_rank, total, puzzle_points
                FROM quiz_teams
                WHERE event_id = ?
                ORDER BY COALESCE(team_rank, 9999), total DESC, puzzle_points DESC, team_name ASC
                """,
                (event["id"],),
            ).fetchall()

            per_event_points: Dict[str, int] = {}
            for fallback_pos, row in enumerate(rows, start=1):
                rank = row["team_rank"] if row["team_rank"] is not None else fallback_pos
                points = CHAMPIONSHIP_POINTS_BY_POSITION.get(rank, 0)
                if points <= 0:
                    continue

                team_name = _canonical_team_name(row["team_name"])
                existing = per_event_points.get(team_name)
                if existing is None or points > existing:
                    per_event_points[team_name] = points

            event_points[event["id"]] = per_event_points
            for team_name, points in per_event_points.items():
                final_points[team_name] = final_points.get(team_name, 0) + points

    selected_teams = sorted(
        final_points.keys(),
        key=lambda name: (-final_points[name], name.lower()),
    )[:top]

    cumulative = {team_name: 0 for team_name in selected_teams}
    event_list = []
    for event in events:
        event_id = int(event["id"])
        per_event = event_points.get(event_id, {})
        series_point = {}
        for team_name in selected_teams:
            cumulative[team_name] += int(per_event.get(team_name, 0))
            series_point[team_name] = cumulative[team_name]

        event_list.append(
            {
                "id": event_id,
                "event_date": event["event_date"],
                "location": event["location"],
                "label": f"{event['event_date']} {event['location']}",
                "series": series_point,
            }
        )

    teams = [
        {
            "team_name": team_name,
            "final_points": cumulative[team_name],
            "values": [event["series"][team_name] for event in event_list],
        }
        for team_name in selected_teams
    ]

    y_max = max((team["final_points"] for team in teams), default=0)
    return {
        "year": year,
        "top": top,
        "events": event_list,
        "teams": teams,
        "y_max": y_max,
    }


def _standing_progress_output_path(year: int, top: int, output_path: Optional[str] = None) -> Path:
    if output_path is not None and output_path.strip():
        selected = Path(output_path.strip())
        if selected.suffix.lower() != ".pdf":
            selected = selected.with_suffix(".pdf")
        return selected
    return Path("data") / "tmp" / f"standing_progress_{year}_top{top}.pdf"


def render_standing_progress_pdf(result: Dict, output_path: Optional[str] = None) -> str:
    """Render standing progress as an A4 portrait PDF line chart and return the path."""
    events = result.get("events", [])
    teams = result.get("teams", [])
    if not events or not teams:
        raise ValueError("No standing progress data available for rendering.")

    try:
        import matplotlib.pyplot as plt
        from matplotlib.patches import Patch
    except ImportError as exc:
        raise RuntimeError("matplotlib is required for standing-progress PDF export.") from exc

    target_path = _standing_progress_output_path(result["year"], result["top"], output_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)

    event_count = len(events)
    y_max_data = int(result.get("y_max", 0))
    y_max = max(100, int(math.ceil(max(1, y_max_data) / 20.0) * 20))

    palette = [
        "#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#17becf",
        "#bcbd22", "#8c564b", "#e377c2", "#7f7f7f", "#9467bd",
        "#aec7e8", "#ffbb78", "#98df8a", "#ff9896", "#9edae5",
        "#dbdb8d", "#c49c94", "#f7b6d2", "#c7c7c7", "#c5b0d5",
    ]

    x_values = list(range(event_count))
    x_labels = [f"{event['event_date'][5:]} {event['location'][:12]}" for event in events]

    fig, ax = plt.subplots(figsize=(8.27, 11.69))  # A4 portrait in inches

    # Use most of the page and keep a dedicated area below the x-axis for the legend.
    ax.set_position([0.14, 0.37, 0.74, 0.56])

    for team_idx, team in enumerate(teams):
        color = palette[team_idx % len(palette)]
        ax.plot(
            x_values,
            team["values"],
            color=color,
            linewidth=2.5,
            marker="o",
            markersize=3.8,
            markeredgecolor="#ffffff",
            markeredgewidth=0.8,
        )

    ax.set_xlim(-0.2, event_count - 0.8 if event_count > 1 else 0.2)
    ax.set_ylim(0, y_max)
    ax.grid(axis="y", color="#dfe4ea", linewidth=1)

    ax.set_ylabel("Meisterschaftspunkte", fontsize=12, color="#374151")
    ax.set_xlabel("Events", fontsize=11, color="#374151", labelpad=36)

    ax.set_xticks(x_values)
    ax.set_xticklabels(x_labels, rotation=35, ha="right", fontsize=8)
    ax.tick_params(axis="y", labelsize=10)

    for spine_name in ("top", "right"):
        ax.spines[spine_name].set_visible(False)
    ax.spines["left"].set_color("#94a3b8")
    ax.spines["bottom"].set_color("#94a3b8")

    fig.suptitle(
        f"Punkteentwicklung Top {result['top']} Teams ({result['year']})",
        fontsize=18,
        fontweight="bold",
        y=0.965,
    )

    legend_order = sorted(
        enumerate(teams),
        key=lambda pair: pair[1]["final_points"],
        reverse=True,
    )
    legend_handles = []
    for team_idx, team in legend_order:
        color = palette[team_idx % len(palette)]
        legend_handles.append(
            Patch(facecolor=color, edgecolor=color, label=f"{team['team_name']} ({int(team['final_points'])})")
        )

    if len(legend_handles) <= 8:
        legend_cols = 2
    elif len(legend_handles) <= 16:
        legend_cols = 3
    else:
        legend_cols = 4

    fig.legend(
        handles=legend_handles,
        loc="lower center",
        bbox_to_anchor=(0.5, 0.06),
        ncol=legend_cols,
        frameon=False,
        fontsize=8,
        handlelength=1.0,
        handletextpad=0.5,
        columnspacing=1.2,
    )

    fig.savefig(target_path, format="pdf")
    plt.close(fig)
    return str(target_path)


def print_standing_progress_report(
    year: int,
    top: int = 20,
    output_path: Optional[str] = None,
    db_path: str = DB_PATH_DEFAULT,
) -> None:
    """Print summary and export standing-progress chart for a year."""
    result = get_standing_progress_report(year=year, top=top, db_path=db_path)

    print(f"Standing progress report {result['year']}")
    print(f"Teams (top): {result['top']}")
    print(f"Events: {len(result['events'])}")
    print()

    if not result["events"] or not result["teams"]:
        print("No event/team data found for this year.")
        return

    chart_path = render_standing_progress_pdf(result=result, output_path=output_path)

    print(f"{'Pos':>4}  {'Team':30}  {'Points':>6}")
    print("""----  ------------------------------  ------""")
    for pos, team in enumerate(result["teams"], start=1):
        print(f"{pos:>4}  {team['team_name'][:30]:30}  {team['final_points']:>6}")

    print()
    print(f"Chart saved to: {chart_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Print quiz event summaries and results from the SQLite database.")
    parser.add_argument("--db", default=DB_PATH_DEFAULT, help="Path to the SQLite database file.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser("list", help="Print a list of imported quiz events.")

    result_parser = subparsers.add_parser("result", help="Print results for a single imported event.")
    result_parser.add_argument("--event-id", type=int, help="Event id to show.")
    result_parser.add_argument("--source-file", help="Source Excel filename of the event.")
    result_parser.add_argument("--date", dest="event_date", help="Event date in YYYY-MM-DD format.")
    result_parser.add_argument("--location", help="Event location string.")

    standings_parser = subparsers.add_parser(
        "standings", help="Print championship standings for a given year."
    )
    standings_parser.add_argument("--year", type=int, required=True, help="Year, e.g. 2026")

    team_parser = subparsers.add_parser(
        "team", help="Print season results for a team in a given year."
    )
    team_parser.add_argument("--team", type=str, required=True, help="Team name to show.")
    team_parser.add_argument("--year", type=int, required=True, help="Year, e.g. 2026")

    averages_parser = subparsers.add_parser(
        "averages", help="Print round and puzzle point averages for a team in a given year."
    )
    averages_parser.add_argument("--team", type=str, required=True, help="Team name to show.")
    averages_parser.add_argument("--year", type=int, required=True, help="Year, e.g. 2026")

    radar_parser = subparsers.add_parser(
        "radar", help="Print and export a radar plot for a team in a given year."
    )
    radar_parser.add_argument("--team", type=str, required=True, help="Team name to show.")
    radar_parser.add_argument("--year", type=int, required=True, help="Year, e.g. 2026")
    radar_parser.add_argument(
        "--min-events",
        type=int,
        default=2,
        help="Minimum events per team in a round (default: 2).",
    )
    radar_parser.add_argument(
        "--output",
        type=str,
        help="Optional SVG path for the generated radar plot.",
    )

    consistency_parser = subparsers.add_parser(
        "consistency", help="Print team consistency report for a given year."
    )
    consistency_parser.add_argument("--year", type=int, required=True, help="Year, e.g. 2026")
    consistency_parser.add_argument(
        "--min-events",
        type=int,
        default=2,
        help="Minimum events per team to include in consistency ranking (default: 2).",
    )

    difficulty_parser = subparsers.add_parser(
        "difficulty", help="Print round difficulty report for a given year."
    )
    difficulty_parser.add_argument("--year", type=int, required=True, help="Year, e.g. 2026")

    event_difficulty_parser = subparsers.add_parser(
        "event-difficulty",
        help="Compare round averages in one event against all other events in the same year.",
    )
    event_difficulty_parser.add_argument("--event-id", type=int, help="Event id to show.")
    event_difficulty_parser.add_argument("--source-file", help="Source Excel filename of the event.")
    event_difficulty_parser.add_argument("--date", dest="event_date", help="Event date in YYYY-MM-DD format.")
    event_difficulty_parser.add_argument("--location", help="Event location string.")

    round_strength_parser = subparsers.add_parser(
        "round-strength",
        help="League-wide ranking per round: best teams in Allgemeinwissen, Musik, etc.",
    )
    round_strength_parser.add_argument("--year", type=int, required=True, help="Year, e.g. 2026")
    round_strength_parser.add_argument("--round", dest="round_name", help="Optional single round name filter.")
    round_strength_parser.add_argument(
        "--min-events",
        type=int,
        default=2,
        help="Minimum events per team in that round (default: 2).",
    )
    round_strength_parser.add_argument(
        "--top",
        type=int,
        default=10,
        help="How many teams to print per round (default: 10).",
    )
    round_strength_parser.add_argument(
        "--team",
        type=str,
        help="Optional team name. If set, prints this team's rank in each round.",
    )

    leaders_parser = subparsers.add_parser(
        "leaders",
        help="Print championship/average/bonus/category leaders for a year.",
    )
    leaders_parser.add_argument("--year", type=int, required=True, help="Year, e.g. 2026")
    leaders_parser.add_argument(
        "--min-events",
        type=int,
        default=2,
        help="Minimum events for average-based leader metrics (default: 2).",
    )

    standing_progress_parser = subparsers.add_parser(
        "standing-progress",
        help="Export a line chart of cumulative championship points for the top teams.",
    )
    standing_progress_parser.add_argument("--year", type=int, required=True, help="Year, e.g. 2026")
    standing_progress_parser.add_argument(
        "--top",
        type=int,
        default=20,
        help="How many teams from the final standings to include (default: 20).",
    )
    standing_progress_parser.add_argument(
        "--output",
        type=str,
        help="Optional PDF path for the generated chart.",
    )

    bonus_details_parser = subparsers.add_parser(
        "bonus-details",
        help="Show hypothetical bonus totals per category for one team and year.",
    )
    bonus_details_parser.add_argument("--team", type=str, required=True, help="Team name to show.")
    bonus_details_parser.add_argument("--year", type=int, required=True, help="Year, e.g. 2026")

    theme_difficulties_parser = subparsers.add_parser(
        "theme-difficulties",
        help="Print average points per theme for Puzzle, Bilderrunde, and Überraschung by event.",
    )
    theme_difficulties_parser.add_argument(
        "--year",
        type=int,
        help="Optional year filter (e.g. 2026). If omitted, all years are included.",
    )

    team_category_detail_parser = subparsers.add_parser(
        "team-category-detail",
        help="Print event-wise puzzle/image/surprise details for one team.",
    )
    team_category_detail_parser.add_argument("--team", type=str, required=True, help="Team name to show.")
    team_category_detail_parser.add_argument(
        "--year",
        type=int,
        help="Optional year filter (e.g. 2026). If omitted, all years are included.",
    )

    args = parser.parse_args()
    if args.command == "list":
        print_event_list(args.db)
    elif args.command == "result":
        print_event_results(
            db_path=args.db,
            event_id=args.event_id,
            source_file=args.source_file,
            event_date=args.event_date,
            location=args.location,
        )
    elif args.command == "standings":
        print_championship_standings(args.year, args.db)
    elif args.command == "team":
        print_team_season_results(args.team, args.year, args.db)
    elif args.command == "averages":
        print_team_round_averages(args.team, args.year, args.db)
    elif args.command == "radar":
        print_team_radar_report(args.team, args.year, args.min_events, args.output, args.db)
    elif args.command == "consistency":
        print_consistency_report(args.year, args.min_events, args.db)
    elif args.command == "difficulty":
        print_round_difficulty_report(args.year, args.db)
    elif args.command == "event-difficulty":
        print_event_difficulty_report(
            db_path=args.db,
            event_id=args.event_id,
            source_file=args.source_file,
            event_date=args.event_date,
            location=args.location,
        )
    elif args.command == "round-strength":
        print_round_strength_ranking(
            year=args.year,
            round_name=args.round_name,
            min_events=args.min_events,
            top=args.top,
            team_name=args.team,
            db_path=args.db,
        )
    elif args.command == "leaders":
        print_leaders_report(
            year=args.year,
            min_events=args.min_events,
            db_path=args.db,
        )
    elif args.command == "standing-progress":
        print_standing_progress_report(
            year=args.year,
            top=args.top,
            output_path=args.output,
            db_path=args.db,
        )
    elif args.command == "bonus-details":
        print_bonus_details_report(
            team_name=args.team,
            year=args.year,
            db_path=args.db,
        )
    elif args.command == "theme-difficulties":
        print_theme_difficulty_report(
            year=args.year,
            db_path=args.db,
        )
    elif args.command == "team-category-detail":
        print_team_event_theme_report(
            team_name=args.team,
            year=args.year,
            db_path=args.db,
        )
