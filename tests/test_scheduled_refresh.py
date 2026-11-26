# -*- coding: utf-8 -*-

from __future__ import annotations

import unittest
from datetime import datetime
from unittest.mock import patch

from intraday_ds_advisor import key_window_trigger
from scheduled_refresh import (
    FAST_COMMAND_TIMEOUTS,
    SCHEDULED_JOBS,
    default_state,
    due_jobs,
    job_key,
    refresh_price_pair,
    recover_interrupted_state,
)


class ScheduledRefreshTest(unittest.TestCase):
    def test_schedule_includes_close_refresh_at_1500(self):
        schedule_times = [job["time"] for job in SCHEDULED_JOBS]

        self.assertEqual(
            schedule_times,
            ["09:25", "09:33", "09:39", "09:40", "10:00", "10:50", "13:05", "13:30", "14:00", "14:30", "14:50", "15:00", "15:05", "15:10", "15:15", "15:20"],
        )

    def test_schedule_refreshes_opening_levels(self):
        for job in [item for item in SCHEDULED_JOBS if item["time"] <= "15:00"]:
            self.assertIn("opening-levels-live", job["commands"])

    def test_close_workflow_trains_predicts_and_reports(self):
        jobs = {job["time"]: job["commands"] for job in SCHEDULED_JOBS}
        self.assertEqual(jobs["15:05"], ["dataset", "quality"])
        self.assertEqual(jobs["15:10"], ["model-train", "probability-train"])
        self.assertIn("holding-period-advice", jobs["14:30"])
        self.assertIn("holding-period-advice", jobs["14:50"])
        self.assertNotIn("holding-period-advice", jobs["15:15"])
        self.assertEqual(jobs["15:20"], ["prediction-review", "daily-report", "performance-report"])

    def test_close_advice_runs_before_network_heavy_tail_tasks(self):
        jobs = {job["time"]: job["commands"] for job in SCHEDULED_JOBS}

        self.assertLess(jobs["14:30"].index("holding-period-advice"), jobs["14:30"].index("intraday-ds-force"))
        self.assertLess(jobs["14:30"].index("holding-period-advice"), jobs["14:30"].index("model-predict"))
        self.assertEqual(FAST_COMMAND_TIMEOUTS["intraday-ds-force"], 35)

    def test_due_jobs_runs_missed_jobs_once_per_day(self):
        state = default_state()
        current = datetime(2026, 8, 25, 14, 1)

        jobs = due_jobs(state, current)

        self.assertEqual([job["time"] for job in jobs], ["09:25", "09:33", "09:39", "09:40", "10:00", "10:50", "13:05", "13:30", "14:00"])

        state["last_runs"][job_key(jobs[0])] = "2026-08-25"
        jobs_after_first_run = due_jobs(state, current)

        self.assertEqual([job["time"] for job in jobs_after_first_run], ["09:33", "09:39", "09:40", "10:00", "10:50", "13:05", "13:30", "14:00"])

    def test_ds_key_windows_cover_fifteen_minutes_before_and_after(self):
        self.assertTrue(key_window_trigger(datetime(2026, 11, 23, 12, 50)))
        self.assertTrue(key_window_trigger(datetime(2026, 11, 23, 13, 5)))
        self.assertTrue(key_window_trigger(datetime(2026, 11, 23, 13, 45)))
        self.assertTrue(key_window_trigger(datetime(2026, 11, 23, 15, 5)))
        self.assertEqual(key_window_trigger(datetime(2026, 11, 23, 12, 49)), "")

    def test_auction_job_is_due_after_0925(self):
        state = default_state()
        current = datetime(2026, 8, 25, 9, 26)

        jobs = due_jobs(state, current)

        self.assertEqual([job["time"] for job in jobs], ["09:25"])

    def test_due_jobs_skips_weekend(self):
        state = default_state()
        saturday = datetime(2026, 8, 29, 15, 30)

        self.assertEqual(due_jobs(state, saturday), [])

    @patch("scheduled_refresh.append_log")
    @patch("scheduled_refresh.write_state")
    def test_stale_running_state_is_recovered(self, write_state, append_log):
        state = default_state()
        state.update({"running": True, "last_started_at": "2026-08-26 09:43:53"})

        recovered = recover_interrupted_state(state, datetime(2026, 10, 26, 9, 25))

        self.assertFalse(recovered["running"])
        self.assertIn("自动恢复", recovered["last_error"])
        write_state.assert_called_once()
        append_log.assert_called_once()

    @patch("scheduled_refresh.append_log")
    @patch("scheduled_refresh.write_state")
    def test_recent_running_state_is_kept(self, write_state, append_log):
        state = default_state()
        state.update({"running": True, "last_started_at": "2026-10-26 09:20:00"})

        recovered = recover_interrupted_state(state, datetime(2026, 10, 26, 9, 25))

        self.assertTrue(recovered["running"])
        write_state.assert_not_called()
        append_log.assert_not_called()

    @patch("scheduled_refresh.append_log")
    @patch("scheduled_refresh.write_state")
    def test_new_lock_owner_recovers_even_recent_interrupted_job(self, write_state, append_log):
        state = default_state()
        state.update({"running": True, "last_started_at": "2026-11-26 14:00:15"})
        current = datetime(2026, 11, 26, 14, 1)

        recovered = recover_interrupted_state(state, current, lock_acquired=True)

        self.assertFalse(recovered["running"])
        self.assertTrue(any(job["time"] == "14:00" for job in due_jobs(recovered, current)))
        write_state.assert_called_once()

    @patch("scheduled_refresh.run_main_command")
    def test_price_pair_does_not_use_old_levels_if_refresh_fails(self, run):
        run.return_value = {"command": "opening-levels-live", "success": False}

        self.assertEqual(len(refresh_price_pair()), 1)
        run.assert_called_once_with("opening-levels-live", migrate=False)


if __name__ == "__main__":
    unittest.main()
