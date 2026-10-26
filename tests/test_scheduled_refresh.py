# -*- coding: utf-8 -*-

from __future__ import annotations

import unittest
from datetime import datetime
from unittest.mock import patch

from scheduled_refresh import SCHEDULED_JOBS, default_state, due_jobs, job_key, recover_interrupted_state


class ScheduledRefreshTest(unittest.TestCase):
    def test_schedule_includes_close_refresh_at_1500(self):
        schedule_times = [job["time"] for job in SCHEDULED_JOBS]

        self.assertEqual(
            schedule_times,
            ["09:25", "09:33", "09:39", "09:40", "10:00", "10:50", "13:30", "14:00", "14:30", "15:00"],
        )

    def test_schedule_refreshes_opening_levels(self):
        for job in SCHEDULED_JOBS:
            self.assertIn("opening-levels", job["commands"])

    def test_due_jobs_runs_missed_jobs_once_per_day(self):
        state = default_state()
        current = datetime(2026, 8, 25, 14, 1)

        jobs = due_jobs(state, current)

        self.assertEqual([job["time"] for job in jobs], ["09:25", "09:33", "09:39", "09:40", "10:00", "10:50", "13:30", "14:00"])

        state["last_runs"][job_key(jobs[0])] = "2026-08-25"
        jobs_after_first_run = due_jobs(state, current)

        self.assertEqual([job["time"] for job in jobs_after_first_run], ["09:33", "09:39", "09:40", "10:00", "10:50", "13:30", "14:00"])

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


if __name__ == "__main__":
    unittest.main()
