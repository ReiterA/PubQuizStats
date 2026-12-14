import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook
from openpyxl.styles import Font

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import db_report
import import_quiz_results
import web_app
from finale import is_finale


class FinaleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.db = str(self.directory / "quiz.db")

    def import_event(self, filename, teams):
        path = self.directory / filename
        book = Workbook()
        sheet = book.active
        sheet.append(["#", "Teamname", "PP", 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, "Gesamt"])
        for rank, name, bonus in teams:
            sheet.append([rank, name, 5, 3, 3, 3, 3, 3, 3, 7, 3, 3, 3, 39 + bonus])
            for cell in sheet[sheet.max_row][3:13]:
                cell.font = Font(color="FF000000")
        book.save(path)
        return import_quiz_results.import_quiz_file(str(path), self.db)

    def test_import_scoring_reimport_and_reports(self):
        self.import_event("20260501_Pub.xlsx", [(1, "Sphinxi", 0), (2, "Beta", 0)])
        self.import_event(
            "20261201_Finale.xlsx",
            [(1, "Sphinxi & Indiana Jones +3", 3), (2, "Beta+2", 2),
             (3, "Gamma +1", 1), (4, "Delta", 0)],
        )
        self.import_event("20251201_Finale.xlsx", [(3, "Sphinxi+1", 1)])
        self.import_event("20241201_Finale.xlsx", [(2, "Sphinxi", 0)])
        imported = self.import_event(
            "20261201_Finale.xlsx",
            [(1, "Sphinxi & Indiana Jones +3", 3), (2, "Beta+2", 2),
             (3, "Gamma +1", 1), (4, "Delta", 0)],
        )
        self.assertFalse(imported["is_new_event"])

        result = db_report.get_finale_results(2026, self.db)
        self.assertEqual(len(result["events"]), 1)
        teams = result["events"][0]["teams"]
        self.assertEqual(
            [(t["team_name"], t["game_points"], t["finale_bonus"], t["total"]) for t in teams],
            [("Sphinxi & Indiana Jones", 39, 3, 42), ("Beta", 39, 2, 41),
             ("Gamma", 39, 1, 40), ("Delta", 39, 0, 39)],
        )
        self.assertEqual(db_report.get_finale_results(2023, self.db)["events"], [])
        self.assertEqual(
            db_report.get_finale_podium("Sphinxi", self.db),
            {"first": 1, "second": 1, "third": 1},
        )
        self.assertEqual(db_report.get_finale_podium("Gamma", self.db)["third"], 1)
        self.assertIn("Gamma", db_report.get_year_team_names(2026, self.db))

        standings = db_report.get_championship_standings(2026, self.db)
        self.assertEqual(standings["events_count"], 1)
        self.assertEqual([(t["team_name"], t["points"]) for t in standings["standings"]],
                         [("Sphinxi und Indiana Jones", 100), ("Beta", 80)])
        progress = db_report.get_standing_progress_report(2026, db_path=self.db)
        self.assertEqual(len(progress["events"]), 1)
        self.assertEqual(progress["teams"][0]["final_points"], 100)

        event_id = result["events"][0]["event"]["id"]
        detailed = db_report.get_event_team_result("Sphinxi", event_id=event_id, db_path=self.db)
        self.assertEqual(detailed["team"]["championship_points"], 0)
        event_progress = db_report.get_event_progress_report(event_id=event_id, db_path=self.db)
        self.assertEqual(event_progress["rounds"][0], "Finale-Bonus")
        self.assertEqual(event_progress["teams"][0]["cumulative"][-1], 42)
        season = db_report.get_team_season_results("Sphinxi", 2026, self.db)
        self.assertEqual(len(season["events"]), 2)
        self.assertEqual(season["finale_podium"], {"first": 1, "second": 1, "third": 1})

        with patch.object(web_app, "current_db", return_value=self.db):
            api_result = web_app.run_report("finale", web_app.Params({"year": ["2026"]}))
        self.assertEqual(api_result["data"], result)

    def test_regular_names_are_not_stripped_and_filename_must_match(self):
        self.import_event("20260101_FinaleBar.xlsx", [(1, "Team+1", 0)])
        result = db_report.get_championship_standings(2026, self.db)
        self.assertEqual(result["standings"][0]["team_name"], "Team+1")
        self.assertEqual(result["standings"][0]["points"], 100)
        self.assertFalse(is_finale("20260101_FinaleBar.xlsx"))
        self.assertFalse(is_finale("20260101_Finale.xlsm"))
        self.assertTrue(is_finale("20260101_Finale.xlsx"))

    def test_finale_category_scores_are_per_team_and_keep_missing_values(self):
        self.import_event(
            "20261201_Finale.xlsx", [(1, "Alpha+3", 3), (2, "Beta", 0)]
        )
        self.import_event("20261101_Finale.xlsx", [(1, "Other", 0)])
        with sqlite3.connect(self.db) as conn:
            ids = dict(conn.execute(
                """SELECT t.team_name, t.id FROM quiz_teams t
                   JOIN quiz_events e ON e.id = t.event_id
                   WHERE e.source_file = ?""",
                ("20261201_Finale.xlsx",),
            ))
            conn.execute(
                "UPDATE team_scores SET points = 8 WHERE team_id = ? AND round_name = ?",
                (ids["Alpha"], "Allgemeinwissen"),
            )
            conn.execute(
                "UPDATE team_scores SET points = NULL WHERE team_id = ? AND round_name = ?",
                (ids["Beta"], "Allgemeinwissen"),
            )
            conn.execute(
                "UPDATE team_scores SET points = 0 WHERE team_id = ? AND round_name = ?",
                (ids["Beta"], "Geographie"),
            )
            conn.execute(
                "INSERT INTO team_scores (team_id, round_name, points) VALUES (?, ?, ?)",
                (ids["Alpha"], "Extra", 2),
            )

        results = db_report.get_finale_results(2026, self.db)["events"]
        self.assertEqual(len(results), 2)
        first, second = results
        self.assertNotIn("Extra", first["categories"])
        self.assertEqual(first["teams"][0]["team_name"], "Other")
        self.assertEqual(second["categories"][0], "Puzzle")
        self.assertEqual(second["categories"][-1], "Extra")
        alpha, beta = second["teams"]
        self.assertEqual(alpha["category_points"]["Puzzle"], 5)
        self.assertEqual(alpha["category_points"]["Allgemeinwissen"], 8)
        self.assertEqual(alpha["category_points"]["Extra"], 2)
        self.assertIsNone(beta["category_points"]["Allgemeinwissen"])
        self.assertEqual(beta["category_points"]["Geographie"], 0)
        self.assertNotIn("Extra", beta["category_points"])

    def test_best_placements_use_all_years_and_championship_standings(self):
        self.import_event("20240101_Pub.xlsx", [(1, "Beta", 0), (2, "Sphinxi", 0)])
        self.import_event("20240201_Pub.xlsx", [(1, "Sphinxi", 0), (2, "Beta", 0)])
        self.import_event("20250101_Pub.xlsx", [(1, "Beta", 0), (2, "Sphinxi", 0)])
        self.import_event("20260101_Pub.xlsx", [(1, "Sphinxi", 0), (2, "Beta", 0)])
        self.import_event("20241201_Finale.xlsx", [(5, "Sphinxi+1", 1)])
        self.import_event("20251201_Finale.xlsx", [(4, "Sphinxi & Indiana Jones+2", 2)])
        self.import_event("20261201_Finale.xlsx", [(4, "Sphinxi+3", 3)])

        with patch.object(web_app, "current_db", return_value=self.db):
            report = web_app.run_report(
                "team", web_app.Params({"year": ["2025"], "team": ["Sphinxi"]})
            )["data"]
        self.assertEqual(report["best_championship_placement"], {"rank": 1, "years": [2026]})
        self.assertEqual(report["finale_participations"], 3)
        self.assertEqual(report["best_finale_placement"], {"rank": 4, "years": [2025, 2026]})
        self.assertEqual(report["finale_podium"], {"first": 0, "second": 0, "third": 0})

        self.assertIsNone(db_report.get_best_championship_placement("Unbekannt", self.db))
        self.assertIsNone(db_report.get_team_finale_stats("Unbekannt", self.db)["best"])

    def test_best_placement_excludes_finale_only_years_and_handles_ties(self):
        self.import_event("20240101_Pub.xlsx", [(1, "Alpha", 0), (2, "Beta", 0)])
        self.import_event("20250101_Pub.xlsx", [(1, "Alpha", 0), (2, "Beta", 0)])
        self.import_event("20261201_Finale.xlsx", [(1, "Beta+3", 3), (2, "Finalist", 0)])
        self.assertEqual(db_report.get_best_championship_placement("Alpha", self.db),
                         {"rank": 1, "years": [2024, 2025]})
        self.assertEqual(db_report.get_best_championship_placement("Beta", self.db),
                         {"rank": 2, "years": [2024, 2025]})
        self.assertIsNone(db_report.get_best_championship_placement("Finalist", self.db))
        self.assertEqual(db_report.get_team_finale_stats("Finalist", self.db)["best"],
                         {"rank": 2, "years": [2026]})
        self.assertIsNone(db_report.get_team_finale_stats("Alpha", self.db)["best"])
        self.assertEqual(db_report.get_team_finale_stats("Alpha", self.db)["participations"], 0)

    def test_finale_participations_count_each_event_once_including_aliases(self):
        self.import_event(
            "20241201_Finale.xlsx",
            [(1, "Sphinxi+3", 3), (2, "Sphinxi & Indiana Jones", 0)],
        )
        self.import_event("20251201_Finale.xlsx", [(4, "Sphinxi+1", 1)])
        self.import_event("20251202_Finale.xlsx", [(5, "Sphinxi", 0)])
        self.import_event("20261201_Pub.xlsx", [(1, "Sphinxi", 0)])
        with patch.object(web_app, "current_db", return_value=self.db):
            report = web_app.run_report(
                "team", web_app.Params({"year": ["2026"], "team": ["Sphinxi"]})
            )["data"]
        self.assertEqual(report["finale_participations"], 3)
        self.assertEqual(report["finale_podium"], {"first": 1, "second": 0, "third": 0})

    def test_legacy_database_without_bonus_column(self):
        self.import_event("20260101_Pub.xlsx", [(1, "Alpha", 0)])
        with sqlite3.connect(self.db) as conn:
            conn.execute("ALTER TABLE quiz_teams DROP COLUMN finale_bonus")
            conn.execute(
                "INSERT INTO quiz_events VALUES (?, ?, ?, ?, ?)",
                (2, "2026-12-01", "Finale", "20261201_Finale.xlsx", "now"),
            )
            conn.execute(
                "INSERT INTO quiz_teams (event_id, team_rank, team_name, puzzle_points, total) VALUES (?, ?, ?, ?, ?)",
                (2, 1, "Alpha +2", 5, 41),
            )
        team = db_report.get_finale_results(2026, self.db)["events"][0]["teams"][0]
        self.assertEqual((team["team_name"], team["finale_bonus"], team["game_points"]),
                         ("Alpha", 2, 39))
        self.assertEqual(db_report.get_finale_podium("Alpha", self.db)["first"], 1)
        self.assertEqual(db_report.get_event_team_result("Alpha", event_id=2, db_path=self.db)
                         ["team"]["championship_points"], 0)
        self.import_event("20261201_Finale.xlsx", [(1, "Alpha+2", 2)])
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT team_name, finale_bonus FROM quiz_teams WHERE event_id = 2").fetchone(),
                             ("Alpha", 2))


if __name__ == "__main__":
    unittest.main()
