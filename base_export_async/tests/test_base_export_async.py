# Copyright 2019 ACSONE SA/NV
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

import json
from unittest import mock
from unittest.mock import patch

import freezegun
from dateutil.relativedelta import relativedelta

import odoo.tests.common as common
from odoo import fields
from odoo.exceptions import AccessError
from odoo.service.model import get_public_method

from odoo.addons.web.controllers.export import ExcelExport

data_csv = {
    "data": """{"format": "csv", "model": "res.partner",
            "fields": [{"name": "id", "label": "External ID"},
                    {"name": "display_name", "label": "Display Name"},
                    {"name": "email", "label": "Email"},
                    {"name": "phone", "label": "Phone"}],
            "ids": false,
            "domain": [],
            "context": {"lang": "en_US", "tz": "Europe/Brussels", "uid": 2},
            "import_compat": false,
            "user_ids": [6]
            }"""
}

data_xls = {
    "data": """{"format": "xls", "model": "res.partner",
            "fields": [{"name": "id", "label": "External ID"},
                    {"name": "display_name", "label": "Display Name"},
                    {"name": "email", "label": "Email"},
                    {"name": "phone", "label": "Phone"}],
            "ids": false,
            "domain": [],
            "context": {"lang": "en_US", "tz": "Europe/Brussels", "uid": 2},
            "import_compat": false,
            "user_ids": [6]
            }"""
}


class TestBaseExportAsync(common.TransactionCase):
    def setUp(self):
        super().setUp()
        self.delay_export_obj = self.env["delay.export"]
        self.job_obj = self.env["queue.job"]
        self.user = self.env["res.users"].create(
            {
                "login": "base_export_async_user",
                "name": "base_export_async_user",
                "email": "base_export_async_user@example.com",
                "group_ids": self.env.ref("base.group_user").ids,
            }
        )
        with patch("odoo.http._request_stack") as mock_request_stack:
            mock_request = mock.Mock(env=self.env)
            mock_request_stack.push(mock_request)
            self.addCleanup(mock_request_stack.pop)

    def _get_params(self, data):
        params = json.loads(data.get("data"))
        params["user_ids"] = self.user.ids
        return params

    def test_delay_export(self):
        """Check that the call creates a new job that sends the file to the
        user who exports, whatever the recipients sent by the client"""
        jobs = self.job_obj.search([])
        self.delay_export_obj.with_user(self.user).delay_export(data_csv)
        new_job = self.job_obj.search([]) - jobs
        self.assertEqual(len(new_job), 1)
        self.assertNotEqual(json.loads(data_csv["data"])["user_ids"], self.user.ids)
        self.assertEqual(new_job.args[0]["user_ids"], self.user.ids)

    def test_export_not_callable_remotely(self):
        """Check that the export, which takes the recipients as parameter,
        can only be run through delay_export over RPC"""
        with self.assertRaises(AccessError):
            get_public_method(self.delay_export_obj, "export")
        self.assertTrue(get_public_method(self.delay_export_obj, "delay_export"))

    def test_export_csv(self):
        """Check that the export generate an attachment and email"""
        params = self._get_params(data_csv)
        mails = self.env["mail.mail"].search([])
        attachments = self.env["ir.attachment"].search([])
        self.delay_export_obj.export(params)
        new_mail = self.env["mail.mail"].search([]) - mails
        new_attachment = self.env["ir.attachment"].search([]) - attachments
        self.assertEqual(len(new_mail), 1)
        self.assertEqual(new_attachment.name, "Contact (res.partner).csv")

    def test_export_csv_content(self):
        """Check that the file holds the selected records, or the domain's"""
        partners = self.env["res.partner"].create(
            [
                {"name": "Async Export Partner A", "email": "a@example.com"},
                {"name": "Async Export Partner B", "email": "b@example.com"},
            ]
        )
        params = self._get_params(data_csv)
        params["ids"] = partners[0].ids
        content = self.delay_export_obj._get_file_content(params).decode()
        self.assertIn("Async Export Partner A", content)
        self.assertNotIn("Async Export Partner B", content)

        params = self._get_params(data_csv)
        params["domain"] = [("name", "like", "Async Export Partner")]
        lines = self.delay_export_obj._get_file_content(params).decode().splitlines()
        # Header + one line per partner
        self.assertEqual(len(lines), 3)
        self.assertIn("b@example.com", lines[2])

    def test_export_xls(self):
        """Check that the export generate an attachment and email"""
        params = self._get_params(data_xls)
        mails = self.env["mail.mail"].search([])
        attachments = self.env["ir.attachment"].search([])
        with patch.object(ExcelExport, "from_data", return_value=b"\x41\x42\x43\x44"):
            self.delay_export_obj.export(params)
        new_mail = self.env["mail.mail"].search([]) - mails
        new_attachment = self.env["ir.attachment"].search([]) - attachments
        self.assertEqual(len(new_mail), 1)
        self.assertEqual(new_attachment.name, "Contact (res.partner).xls")

    def test_export_xlsx_content(self):
        """Check that a real xlsx file is written, with typed columns"""
        params = self._get_params(data_xls)
        params["format"] = "xlsx"
        params["model"] = "res.currency"
        params["ids"] = self.env.ref("base.EUR").ids
        params["fields"] = [
            {"name": "name", "label": "Currency", "type": "char"},
            {"name": "rounding", "label": "Rounding Factor", "type": "float"},
        ]
        # The xlsx writer reads the environment from the request
        with patch(
            "odoo.addons.web.controllers.export.request", mock.Mock(env=self.env)
        ):
            content = self.delay_export_obj._get_file_content(params)
        # xlsx files are zip archives
        self.assertEqual(content[:2], b"PK")

    def test_cron_delete(self):
        """Check that cron delete attachment after TTL"""
        params = self._get_params(data_csv)
        attachments = self.env["ir.attachment"].search([])
        self.delay_export_obj.export(params)
        new_attachment = self.env["ir.attachment"].search([]) - attachments
        time_to_live = (
            self.env["ir.config_parameter"].sudo().get_param("attachment.ttl", 7)
        )
        date_today = fields.Datetime.now()
        date_past_ttl = date_today + relativedelta(days=int(time_to_live))
        with freezegun.freeze_time(date_past_ttl):
            self.delay_export_obj.cron_delete()

        # The attachment must be deleted
        self.assertFalse(new_attachment.exists())

    def test_portal_export(self):
        """Check that we make attachments externally accessible for portal users"""
        portal_user = self.env["res.users"].create(
            {
                "login": "base_export_async_portal_user",
                "name": "base_export_async_portal_user",
                "group_ids": self.env.ref("base.group_portal").ids,
            }
        )
        params = self._get_params(data_csv)
        params["user_ids"] = portal_user.ids
        attachments = self.env["ir.attachment"].search([])
        mails = self.env["mail.mail"].search([])
        self.delay_export_obj.export(params)
        new_attachment = self.env["ir.attachment"].search([]) - attachments
        self.assertTrue(new_attachment.access_token)
        new_mail = self.env["mail.mail"].search([]) - mails
        self.assertIn("&amp;access_token=", new_mail.body)
