# Copyright 2024 Camptocamp
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).

from odoo.tests.common import RecordCapturer, TransactionCase
from odoo.tools import BinaryBytes

from odoo.addons.queue_job.job import Job

from ..models.base_import_import import OPT_USE_QUEUE


class TestBaseImportImport(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.res_partners = cls.env["res.partner"]
        cls.import_wizard = cls.env["base_import.import"]

    def test_normal_import_res_partners(self):
        values = [
            [
                "name",
                "email",
                "city",
            ],
            [
                "partner 1",
                "partner1@example.com",
                "Paris",
            ],
            [
                "partner 2",
                "partner2@example.com",
                "Lyon",
            ],
        ]
        import_vals = {
            "res_model": self.res_partners._name,
            "file": BinaryBytes("\n".join([";".join(row) for row in values]).encode()),
            "file_type": "text/csv",
        }
        self.import_wizard |= self.import_wizard.create(import_vals)
        opts = {"quoting": '"', "separator": ";", "has_headers": True}
        preview = self.import_wizard.parse_preview(opts)
        self.assertEqual(
            preview["matches"],
            {
                0: ["name"],
                1: ["email"],
                2: ["city"],
            },
        )
        with RecordCapturer(self.res_partners, []) as capture:
            results = self.import_wizard.execute_import(
                [fnames[0] for fnames in preview["matches"].values()],
                [],
                opts,
            )
        # if result is empty, no import error
        self.assertItemsEqual(results["messages"], [])
        records_created = capture.records
        self.assertEqual(len(records_created), 2)
        self.assertIn("partner1", records_created[0].email)

    def test_wrong_import_res_partners(self):
        values = [
            [
                "name",
                "email",
                # res.partner.date removed in Odoo 19; use float field for parse error
                "partner_latitude",
            ],
            [
                "partner 1",
                "partner1@example.com",
                "invalid_float",
            ],
            [
                "partner 2",
                "partner2@example.com",
                "bad_value",
            ],
        ]
        opts = {
            "quoting": '"',
            "separator": ";",
            "has_headers": True,
            OPT_USE_QUEUE: True,
        }
        import_vals = {
            "res_model": self.res_partners._name,
            "file": BinaryBytes("\n".join([";".join(row) for row in values]).encode()),
            "file_type": "text/csv",
        }
        import_wizard = self.import_wizard.create(import_vals)
        results = import_wizard.execute_import(
            ["name", "email", "partner_latitude"],
            ["name", "email", "partner_latitude"],
            opts,
        )
        self.assertTrue(any(msg["type"] == "error" for msg in results["messages"]))

    def test_async_import_res_partners(self):
        values = [
            ["name", "email", "city"],
            ["async partner 1", "async1@example.com", "Paris"],
            ["async partner 2", "async2@example.com", "Lyon"],
        ]
        import_wizard = self.import_wizard.create(
            {
                "res_model": self.res_partners._name,
                "file": BinaryBytes(
                    "\n".join(";".join(row) for row in values).encode()
                ),
                "file_name": "partners.csv",
                "file_type": "text/csv",
            }
        )
        opts = {
            "quoting": '"',
            "separator": ";",
            "has_headers": True,
            OPT_USE_QUEUE: True,
        }
        preview = import_wizard.parse_preview(opts)
        with RecordCapturer(self.res_partners, []) as capture:
            result = import_wizard.execute_import(
                [fnames[0] for fnames in preview["matches"].values()],
                [],
                opts,
            )
            self.assertEqual(result, [])
            split_job = self.env["queue.job"].search(
                [("method_name", "=", "_split_file")], order="id desc", limit=1
            )
            self.assertTrue(split_job)
            Job.load(self.env, split_job.uuid).perform()
            chunk_jobs = self.env["queue.job"].search(
                [("method_name", "=", "_import_one_chunk")], order="id desc"
            )
            self.assertTrue(chunk_jobs)
            for chunk_job in chunk_jobs:
                Job.load(self.env, chunk_job.uuid).perform()
        self.assertEqual(len(capture.records), 2)
        self.assertEqual(
            set(capture.records.mapped("email")),
            {"async1@example.com", "async2@example.com"},
        )
