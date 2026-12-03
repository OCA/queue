# Copyright 2026 Odoo Community Association (OCA)
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl.html)

from odoo.exceptions import AccessError
from odoo.tests import HttpCase, new_test_user, tagged

from odoo.addons.mail.tools.discuss import Store
from odoo.addons.queue_job.job import Job


@tagged("post_install", "-at_install")
class TestQueueJobBatch(HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company_2 = cls.env["res.company"].create({"name": "Company 2"})
        cls.batch_user = new_test_user(
            cls.env,
            login="batch_user",
            groups="base.group_user,queue_job_batch.group_queue_job_batch_user",
        )
        cls.other_batch_user = new_test_user(
            cls.env,
            login="other_batch_user",
            groups="base.group_user,queue_job_batch.group_queue_job_batch_user",
        )
        cls.plain_user = new_test_user(
            cls.env,
            login="plain_user",
            groups="base.group_user",
        )
        cls.manager = new_test_user(
            cls.env,
            login="batch_manager",
            groups="base.group_user,queue_job.group_queue_job_manager",
        )
        cls.company_2_manager = new_test_user(
            cls.env,
            login="company_2_manager",
            groups="base.group_user,queue_job.group_queue_job_manager",
            company_id=cls.company_2.id,
            company_ids=[cls.company_2.id],
        )
        cls.portal_user = new_test_user(
            cls.env,
            login="batch_portal_user",
            groups="base.group_portal",
        )

    def test_access_rules_and_lifecycle(self):
        Batch = self.env["queue.job.batch"]
        batch_user = Batch.with_user(self.batch_user).get_new_batch("User 1 batch")
        batch_other = Batch.with_user(self.other_batch_user).get_new_batch(
            "User 2 batch"
        )
        # User sees only their own batches and cannot create or unlink directly
        self.assertEqual(Batch.with_user(self.batch_user).search([]), batch_user)
        with self.assertRaises(AccessError):
            batch_other.with_user(self.batch_user).read(["name"])
        with self.assertRaises(AccessError):
            Batch.with_user(self.batch_user).create(
                {"name": "Direct", "user_id": self.batch_user.id}
            )
        with self.assertRaises(AccessError):
            batch_user.with_user(self.batch_user).unlink()

        # Plain user without batch group cannot access batches
        with self.assertRaises(AccessError):
            Batch.with_user(self.plain_user).search([])
        with self.assertRaises(AccessError):
            batch_user.with_user(self.plain_user).read(["name"])

        # Manager sees all batches in active company
        visible_for_manager = Batch.with_user(self.manager).search(
            [("id", "in", [batch_user.id, batch_other.id])]
        )
        self.assertEqual(visible_for_manager, batch_user | batch_other)

        # User in another company cannot see company 1 batches
        self.assertFalse(
            Batch.with_user(self.company_2_manager).search(
                [("id", "in", [batch_user.id, batch_other.id])]
            )
        )

        # Finished empty batch can be marked as read by owning user
        batch_user.sudo().check_state()
        self.assertEqual(batch_user.state, "finished")
        batch_user.with_user(self.batch_user).set_read()
        self.assertTrue(batch_user.is_read)

    def test_batch_job_lifecycle(self):
        Batch = self.env["queue.job.batch"]
        QueueJob = self.env["queue.job"]
        batch = Batch.with_user(self.batch_user).get_new_batch("Job lifecycle")
        self.assertEqual(batch.state, "pending")
        self.assertFalse(batch.job_ids)

        # Unfinished batch cannot be marked as read
        partner_model = self.env["res.partner"].with_context(job_batch=batch)
        job_1 = partner_model.with_delay().search([], limit=1)
        job_2 = partner_model.with_delay().search([], limit=1)
        job_1_rec = QueueJob.browse(job_1.db_record().id)
        job_2_rec = QueueJob.browse(job_2.db_record().id)
        self.assertEqual(batch.job_ids, job_1_rec | job_2_rec)
        self.assertEqual(batch.job_count, 2)
        batch.with_user(self.batch_user).set_read()
        self.assertFalse(batch.is_read)

        sentinel_ctx = {"_job_edit_sentinel": QueueJob.EDIT_SENTINEL}
        job_1_rec.sudo().with_context(**sentinel_ctx).write({"state": "enqueued"})
        batch.sudo().check_state()
        self.assertEqual(batch.state, "enqueued")

        # Marking a batch job as done enqueues check_state on the batch
        existing_uuids = [job_1.uuid, job_2.uuid]
        job_1_rec.sudo().with_context(**sentinel_ctx).write({"state": "done"})
        check_jobs = QueueJob.search(
            [
                ("model_name", "=", "queue.job.batch"),
                ("method_name", "=", "check_state"),
                ("uuid", "not in", existing_uuids),
            ]
        )
        self.assertEqual(len(check_jobs), 1)
        Job.load(self.env, check_jobs.uuid).perform()
        self.assertEqual(batch.state, "progress")
        self.assertEqual(batch.finished_job_count, 1)
        self.assertEqual(batch.completeness, 0.5)

        job_2_rec.sudo().with_context(**sentinel_ctx).write({"state": "failed"})
        batch.sudo().check_state()
        self.assertEqual(batch.state, "finished")
        self.assertEqual(batch.failed_job_count, 1)
        self.assertEqual(batch.failed_percentage, 0.5)

        batch.with_user(self.batch_user).set_read()
        self.assertTrue(batch.is_read)
        self.assertNotIn(batch, self.batch_user._get_queue_job_batches())

    def test_store_init_global_fields(self):
        store_batch_user = Store()
        store_batch_user.add_global_values(
            self.batch_user.with_user(self.batch_user)._store_init_global_fields
        )
        self.assertTrue(
            store_batch_user.as_dict()["Store"]["hasQueueJobBatchUserGroup"]
        )

        store_plain_user = Store()
        store_plain_user.add_global_values(
            self.plain_user.with_user(self.plain_user)._store_init_global_fields
        )
        self.assertFalse(
            store_plain_user.as_dict()["Store"]["hasQueueJobBatchUserGroup"]
        )

    def test_store_handler_systray_batches(self):
        batch = (
            self.env["queue.job.batch"]
            .with_user(self.batch_user)
            .get_new_batch("Systray batch")
        )
        self.authenticate(self.batch_user.login, self.batch_user.login)
        data = self.make_jsonrpc_request(
            "/mail/store",
            {"fetch_params": ["systray_get_queue_job_batches"]},
        )
        self.assertEqual(data["Store"]["queueJobBatchCounter"], 1)
        self.assertIn("queueJobBatchCounterBusId", data["Store"])
        batch_records = data.get("queue.job.batch", [])
        self.assertEqual([rec["id"] for rec in batch_records], [batch.id])
        self.assertEqual(batch_records[0]["name"], "Systray batch")
        self.assertEqual(batch_records[0]["state"], "pending")
        self.assertEqual(batch_records[0]["job_count"], 0)

        # After finishing and marking read, batch disappears from systray
        batch.sudo().check_state()
        batch.with_user(self.batch_user).set_read()
        updated_data = self.make_jsonrpc_request(
            "/mail/store",
            {"fetch_params": ["systray_get_queue_job_batches"]},
        )
        self.assertEqual(updated_data["Store"]["queueJobBatchCounter"], 0)
        self.assertFalse(updated_data.get("queue.job.batch"))

        # Portal users must not trigger audience="internal" handler
        self.authenticate(self.portal_user.login, self.portal_user.login)
        with self.assertLogs(
            "odoo.addons.mail.tools.store_handler", level="WARNING"
        ) as logs:
            portal_data = self.make_jsonrpc_request(
                "/mail/store",
                {"fetch_params": ["systray_get_queue_job_batches"]},
            )
        expected_msg = (
            'User does not have access to store handler "systray_get_queue_job_batches"'
        )
        self.assertTrue(any(expected_msg in msg for msg in logs.output))
        self.assertNotIn("queueJobBatchCounter", portal_data.get("Store", {}))
        self.assertFalse(portal_data.get("queue.job.batch"))
