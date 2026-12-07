# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
from unittest.mock import patch

from odoo.tests.common import TransactionCase

from ..controllers.main import RunJobController
from ..job import Job


class TestRunJobController(TransactionCase):
    def setUp(self):
        super().setUp()

        def _clean_queue_job():
            self.env["queue.job"].search([]).unlink()

        self.addCleanup(_clean_queue_job)

    def test_get_failure_values(self):
        method = self.env["res.users"].mapped
        job = Job(method)
        ctrl = RunJobController()
        rslt = ctrl._get_failure_values(job, "info", Exception("zero", "one"))
        self.assertEqual(
            rslt, {"exc_info": "info", "exc_name": "Exception", "exc_message": "zero"}
        )

    def test_job_on_fail(self):
        function = self.env.ref("queue_job.job_function_queue_job__test_job")
        function.on_fail_method = "_test_on_fail"
        job = Job.load(
            self.env, self.env["queue.job"].with_delay()._test_job(failure_rate=1).uuid
        )
        fail_vals = {"exc_info": "info", "exc_name": "JobError", "exc_message": "msg"}
        with patch(
            "odoo.addons.queue_job.models.queue_job.QueueJob._test_on_fail"
        ) as mocked_hook:
            job.on_fail(fail_vals)
        mocked_hook.assert_called_once_with(**fail_vals)

    def test_job_on_fail_job_env(self):
        function = self.env.ref("queue_job.job_function_queue_job__test_job")
        function.on_fail_method = "_test_on_fail"
        job = Job.load(
            self.env, self.env["queue.job"].with_delay()._test_job(failure_rate=1).uuid
        )
        job.env = job.env(context=dict(job.env.context, test_on_fail_env=True))
        with patch.object(
            type(self.env["queue.job"]), "_test_on_fail", autospec=True
        ) as mocked_hook:
            job.on_fail({"exc_info": "info", "exc_name": "JobError"})
        records = mocked_hook.call_args.args[0]
        self.assertTrue(records.env.context.get("test_on_fail_env"))

    def test_job_on_fail_not_configured(self):
        job = Job.load(
            self.env, self.env["queue.job"].with_delay()._test_job(failure_rate=1).uuid
        )
        self.assertFalse(job.on_fail_method_name)
        job.on_fail({"exc_info": "info", "exc_name": "JobError", "exc_message": "msg"})
