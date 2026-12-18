# Copyright 2019 Versada UAB
# License LGPL-3 or later (https://www.gnu.org/licenses/lgpl).

from datetime import datetime, timedelta

from .common import JobCommonCase


class TestQueueJobAutovacuumCronJob(JobCommonCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cron_job = cls.env.ref("queue_job.ir_cron_autovacuum_queue_jobs")

    def test_old_jobs_are_deleted_by_cron_job(self):
        """Old jobs are deleted by the autovacuum cron job."""
        date_done = datetime.now() - timedelta(
            days=self.queue_job._removal_interval + 1
        )
        stored = self._create_job()
        stored.write({"date_done": date_done})
        self.cron_job.method_direct_trigger()
        self.assertFalse(stored.exists())

    def test_autovacuum(self):
        # test default removal interval
        stored = self._create_job()
        date_done = datetime.now() - timedelta(days=29)
        stored.write({"date_done": date_done})
        self.env["queue.job"].autovacuum()
        self.assertEqual(
            len(self.env["queue.job"].search([("channel", "!=", False)])), 1
        )

        date_done = datetime.now() - timedelta(days=31)
        stored.write({"date_done": date_done})
        self.env["queue.job"].autovacuum()
        self.assertEqual(
            len(self.env["queue.job"].search([("channel", "!=", False)])), 0
        )

    def test_autovacuum_multi_channel(self):
        root_channel = self.env.ref("queue_job.channel_root")
        channel_60days = self.env["queue.job.channel"].create(
            {"name": "60days", "removal_interval": 60, "parent_id": root_channel.id}
        )
        date_done = datetime.now() - timedelta(days=31)
        job_root = self._create_job()
        job_root.write({"date_done": date_done})
        job_60days = self._create_job()
        job_60days.write(
            {"channel": channel_60days.complete_name, "date_done": date_done}
        )

        self.assertEqual(
            len(self.env["queue.job"].search([("channel", "!=", False)])), 2
        )
        self.env["queue.job"].autovacuum()
        self.assertEqual(
            len(self.env["queue.job"].search([("channel", "!=", False)])), 1
        )

        date_done = datetime.now() - timedelta(days=61)
        job_60days.write({"date_done": date_done})
        self.env["queue.job"].autovacuum()
        self.assertEqual(
            len(self.env["queue.job"].search([("channel", "!=", False)])), 0
        )

    def test_autovacuum_keeps_failed_jobs_by_default(self):
        stored = self._create_job()
        stored.write(
            {"state": "failed", "date_started": datetime.now() - timedelta(days=400)}
        )
        self.env["queue.job"].autovacuum()
        self.assertTrue(stored.exists())

    def test_autovacuum_failed_removal_interval(self):
        root_channel = self.env.ref("queue_job.channel_root")
        root_channel.write({"remove_failed_jobs": True, "failed_removal_interval": 90})
        failed = self._create_job()
        failed.write(
            {"state": "failed", "date_started": datetime.now() - timedelta(days=89)}
        )
        started = self._create_job()
        started.write(
            {"state": "started", "date_started": datetime.now() - timedelta(days=91)}
        )
        self.env["queue.job"].autovacuum()
        self.assertTrue(failed.exists())
        self.assertTrue(started.exists())

        failed.write({"date_started": datetime.now() - timedelta(days=91)})
        self.env["queue.job"].autovacuum()
        self.assertFalse(failed.exists())
        self.assertTrue(started.exists())

    def test_autovacuum_failed_removal_interval_keeps_graph_jobs(self):
        root_channel = self.env.ref("queue_job.channel_root")
        root_channel.write({"remove_failed_jobs": True, "failed_removal_interval": 1})
        stored = self._create_job()
        stored.write(
            {
                "state": "failed",
                "date_started": datetime.now() - timedelta(days=10),
                "graph_uuid": "test-graph",
            }
        )
        self.env["queue.job"].autovacuum()
        self.assertTrue(stored.exists())
