import importlib.util
import sqlite3
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "air_schedule", Path(__file__).resolve().parents[1] / "selovideomanager" / "air_schedule.py"
)
schedule = importlib.util.module_from_spec(spec)
spec.loader.exec_module(schedule)


class Form(dict):
    def getlist(self, key):
        return self.get(key, [])


class AirScheduleTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE series_category(id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE tv_series(id INTEGER PRIMARY KEY, name TEXT, poster_path TEXT,
                                   category_id INTEGER, broadcast_channel TEXT DEFAULT '');
            CREATE TABLE series_air_day(series_id INTEGER, weekday INTEGER,
                                        PRIMARY KEY(series_id, weekday));
            INSERT INTO tv_series(id, name) VALUES (1, 'Dizi A'), (2, 'Dizi B');
        """)

    def tearDown(self):
        self.db.close()

    def test_multiple_days_and_edit(self):
        channel, days = schedule.parse_schedule(Form(broadcast_channel=" TRT 1 ", air_days=["2", "0", "2"]))
        self.assertEqual((channel, days), ("TRT 1", [0, 2]))
        schedule.save_schedule(self.db, 1, channel, days)
        self.assertEqual(len(schedule.schedule_rows(self.db, 0)), 1)
        self.assertEqual(len(schedule.schedule_rows(self.db, 1)), 0)
        self.assertEqual(len(schedule.schedule_rows(self.db)), 2)
        schedule.save_schedule(self.db, 1, "Kanal D", [4])
        self.assertEqual(len(schedule.schedule_rows(self.db, 0)), 0)
        self.assertEqual(schedule.schedule_rows(self.db, 4)[0]["broadcast_channel"], "Kanal D")

    def test_validation(self):
        for form in (Form(air_days=["7"]), Form(air_days=["x"]),
                     Form(air_days=["1"]), Form(broadcast_channel="x" * 101)):
            with self.assertRaises(ValueError):
                schedule.parse_schedule(form)
        self.assertEqual(schedule.parse_schedule(Form()), ("", []))

    def test_today_is_valid(self):
        self.assertIn(schedule.today_weekday(), range(7))


if __name__ == "__main__":
    unittest.main()