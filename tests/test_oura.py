import unittest
from datetime import date, timedelta
from unittest.mock import patch

import click
import psycopg
from click.testing import CliRunner

from kurashi.cli import main
from kurashi.oura import daily_rows, pages, upsert

DAY = "2026-12-17"
DATE = date.fromisoformat(DAY)


class OuraTests(unittest.TestCase):
    def test_main_sleep_and_daily_metrics(self):
        sleep = [
            dict(day=DAY, type="long_sleep", total_sleep_duration=25000, lowest_heart_rate=48, average_hrv=40, average_breath=13.5),
            dict(day=DAY, type="long_sleep", total_sleep_duration=12000, average_hrv=20),
            dict(day=DAY, type="late_nap", total_sleep_duration=2000),
        ]
        rows = daily_rows(sleep, [dict(day=DAY, temperature_deviation=0)], [dict(day=DAY, spo2_percentage={"average": 97.5})], DATE, DATE)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["day"], DAY)
        self.assertEqual(rows[0]["total_sleep_seconds"], 25000)
        self.assertEqual(rows[0]["temp_deviation_c"], 0)
        self.assertEqual(rows[0]["sleep_spo2_avg_pct"], 97.5)
        self.assertIsNone(rows[0]["average_sleep_hr_bpm"])

    def test_sleep_details_use_main_session_and_oura_day(self):
        main_sleep = {
            "day": DAY,
            "type": "long_sleep",
            "total_sleep_duration": 25000,
            "bedtime_start": "2026-12-16T23:30:00-05:00",
            "bedtime_end": "2026-12-17T11:00:00Z",
            "efficiency": 91,
            "awake_time": 0,
        }
        shorter_sleep = dict(main_sleep, total_sleep_duration=12000, awake_time=300, efficiency=99)
        (row,) = daily_rows([main_sleep, shorter_sleep], [], [], DATE, DATE)
        self.assertEqual(row["day"], DAY)
        self.assertEqual(row["bedtime_start"], "2026-12-16T23:30:00-05:00")
        self.assertEqual(row["bedtime_end"], "2026-12-17T11:00:00+00:00")
        self.assertEqual(row["sleep_efficiency_pct"], 91)
        self.assertEqual(row["awake_seconds"], 0)

        partial_sleep = dict(main_sleep, bedtime_start="2026-12-16T23:30:00", bedtime_end="invalid", efficiency=0, awake_time=None)
        (row,) = daily_rows([partial_sleep], [], [], DATE, DATE)
        self.assertIsNone(row["bedtime_start"])
        self.assertIsNone(row["bedtime_end"])
        self.assertEqual(row["sleep_efficiency_pct"], 0)
        self.assertIsNone(row["awake_seconds"])

    @patch("kurashi.oura.request")
    def test_pagination(self, request):
        request.side_effect = [{"data": [{"day": DAY}], "next_token": "next"}, {"data": [], "next_token": None}]
        self.assertEqual(list(pages(None, "access", "sleep", DATE, DATE)), [{"day": DAY}])
        self.assertEqual(request.call_args_list[-1].kwargs["params"]["next_token"], "next")

    @patch("kurashi.oura.psycopg.connect")
    def test_upsert_preserves_existing_values_when_response_has_gaps(self, connect):
        rows = [{"day": DAY, "temp_deviation_c": -0.1}]
        upsert(rows)
        connect.assert_called_once_with()
        connection = connect.return_value.__enter__.return_value
        sql, (payload,) = connection.execute.call_args.args
        self.assertIn("jsonb_to_recordset(%s)", sql)
        self.assertIn("ON CONFLICT (day)", sql)
        self.assertIn("COALESCE(EXCLUDED.lowest_sleep_hr_bpm, target.lowest_sleep_hr_bpm)", sql)
        for column in ("bedtime_start", "bedtime_end", "sleep_efficiency_pct", "awake_seconds"):
            self.assertIn(f"COALESCE(EXCLUDED.{column}, target.{column})", sql)
        self.assertIn("bedtime_start timestamptz", sql)
        self.assertIn("bedtime_end timestamptz", sql)
        self.assertIn("public.oura_daily_metrics", sql)
        self.assertNotIn(DAY, sql)
        self.assertEqual(payload.obj, rows)
        connect.return_value.__exit__.assert_called_once_with(None, None, None)

    @patch("kurashi.oura.psycopg.connect", side_effect=psycopg.OperationalError("private connection details"))
    @patch("kurashi.oura.pages")
    def test_db_error_does_not_expose_details(self, pages, connect):
        pages.side_effect = [[], [{"day": DAY, "temperature_deviation": 0.5}], [], [], []]
        result = CliRunner().invoke(main, ["oura", "--start", DAY, "--end", DAY], env={"OURA_ACCESS_TOKEN": "local-test"})
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("PostgreSQLへの接続に失敗", result.output)
        self.assertNotIn("private connection details", result.output)
        self.assertNotIn("local-test", result.output)
        connect.assert_called_once_with()

    @patch("kurashi.oura.psycopg.connect")
    @patch("kurashi.oura.pages")
    def test_db_write_error_reports_only_sqlstate(self, pages, connect):
        pages.side_effect = [[], [{"day": DAY, "temperature_deviation": 0.5}], [], [], []]
        connection = connect.return_value.__enter__.return_value
        connection.execute.side_effect = psycopg.errors.InsufficientPrivilege("private query details")
        result = CliRunner().invoke(main, ["oura", "--start", DAY, "--end", DAY], env={"OURA_ACCESS_TOKEN": "local-test"})
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("PostgreSQLへの書き込みに失敗しました (SQLSTATE 42501)", result.output)
        self.assertNotIn("private query details", result.output)

    @patch("kurashi.oura.psycopg.connect")
    @patch("kurashi.oura.pages")
    def test_sync_dry_run_never_calls_db(self, pages, connect):
        pages.side_effect = [[], [{"day": DAY, "temperature_deviation": 0.5}], [], [], []]
        result = CliRunner().invoke(main, ["oura", "--start", DAY, "--end", DAY, "--dry-run"], env={"OURA_ACCESS_TOKEN": "local-test"})
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("1 日分", result.output)
        self.assertEqual(pages.call_count, 5)
        self.assertEqual(pages.call_args_list[2].args[2], "daily_spo2")
        self.assertEqual(pages.call_args.args[1], "local-test")
        connect.assert_not_called()

    @patch("kurashi.oura.upsert")
    @patch("kurashi.oura.pages")
    def test_oura_writes_normalized_rows(self, pages, upsert):
        pages.side_effect = [[], [{"day": DAY, "temperature_deviation": 0.5}], [{"day": DAY, "spo2_percentage": {"average": 97.5}}], [], []]
        result = CliRunner().invoke(main, ["oura", "--start", DAY, "--end", DAY], env={"OURA_ACCESS_TOKEN": "local-test"})
        self.assertEqual(result.exit_code, 0, result.output)
        upsert.assert_called_once_with(
            [
                {
                    "day": DAY,
                    "temp_deviation_c": 0.5,
                    "sleep_spo2_avg_pct": 97.5,
                    "readiness_score": None,
                    "temperature_trend_deviation": None,
                    "breathing_disturbance_index": None,
                }
            ]
        )

    @patch("kurashi.oura.psycopg.connect")
    @patch("kurashi.oura.request")
    def test_rerun_explicit_30_day_window(self, request, connect):
        start = DATE - timedelta(days=29)
        sleep = dict(day=DAY, type="long_sleep", total_sleep_duration=25000, awake_time=0)
        request.side_effect = [{"data": [sleep]}, *({"data": []} for _ in range(4))] * 2
        args = ["oura", "--start", start.isoformat(), "--end", DAY]
        for _ in range(2):
            result = CliRunner().invoke(main, args, env={"OURA_ACCESS_TOKEN": "local-test"})
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("1 日分", result.output)

        for call in request.call_args_list:
            self.assertEqual(call.kwargs["params"], {"start_date": start.isoformat(), "end_date": DAY})
        writes = connect.return_value.__enter__.return_value.execute.call_args_list
        self.assertEqual(len(writes), 2)
        for write in writes:
            sql, (payload,) = write.args
            self.assertIn("ON CONFLICT (day)", sql)
            self.assertEqual(len(payload.obj), 1)
            self.assertEqual(payload.obj[0]["day"], DAY)
            self.assertEqual(payload.obj[0]["awake_seconds"], 0)

    @patch("kurashi.oura.upsert")
    @patch("kurashi.oura.pages")
    def test_additional_metrics_join_on_day(self, pages, upsert):
        previous = (DATE - timedelta(days=1)).isoformat()
        pages.side_effect = [
            [],
            [{"day": DAY, "score": 72, "temperature_trend_deviation": 0.25}, {"day": previous, "score": "malformed"}],
            [{"day": previous, "spo2_percentage": [], "breathing_disturbance_index": 0}],
            [{"day": "invalid", "stress_high": 42}, {"day": previous, "stress_high": 0}, {"day": DAY, "recovery_high": 19}],
            [{"day": DAY, "non_wear_time": 0}, {"day": previous, "non_wear_time": None}],
        ]
        result = CliRunner().invoke(main, ["oura", "--start", previous, "--end", DAY, "--spo2"], env={"OURA_ACCESS_TOKEN": "local-test"})
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("日付が不正なレコード", result.output)
        previous_row, current_row = upsert.call_args.args[0]
        self.assertEqual(previous_row["day"], previous)
        self.assertEqual(previous_row["stress_high"], 0)
        self.assertEqual(previous_row["breathing_disturbance_index"], 0)
        self.assertIsNone(previous_row["sleep_spo2_avg_pct"])
        self.assertIsNone(previous_row["readiness_score"])
        self.assertIsNone(previous_row["non_wear_time"])
        self.assertEqual(current_row["day"], DAY)
        self.assertEqual(current_row["readiness_score"], 72)
        self.assertEqual(current_row["temperature_trend_deviation"], 0.25)
        self.assertEqual(current_row["recovery_high"], 19)
        self.assertEqual(current_row["non_wear_time"], 0)

    @patch("kurashi.oura.upsert")
    @patch("kurashi.oura.pages")
    def test_supplemental_failure_still_imports_without_spo2(self, pages, upsert):
        pages.side_effect = [[], [{"day": DAY, "score": 70}], click.ClickException("HTTP 403"), []]
        result = CliRunner().invoke(main, ["oura", "--start", DAY, "--end", DAY, "--no-spo2"], env={"OURA_ACCESS_TOKEN": "local-test"})
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("daily_stress をスキップ", result.output)
        self.assertIn("HTTP 403", result.output)
        self.assertEqual([call.args[2] for call in pages.call_args_list], ["sleep", "daily_readiness", "daily_stress", "daily_activity"])
        (row,) = upsert.call_args.args[0]
        self.assertEqual(row["readiness_score"], 70)
        self.assertNotIn("breathing_disturbance_index", row)

    @patch("kurashi.oura.pages")
    def test_missing_token_is_rejected_before_network(self, pages):
        result = CliRunner().invoke(main, ["oura"], env={"OURA_ACCESS_TOKEN": None})
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("OURA_ACCESS_TOKEN", result.output)
        pages.assert_not_called()
