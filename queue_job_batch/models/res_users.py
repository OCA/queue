# Copyright 2025 Camptocamp SA (https://www.camptocamp.com).
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import models

from odoo.addons.mail.tools.discuss import Store


class Users(models.Model):
    _inherit = "res.users"

    def _store_init_global_fields(self, res: Store.FieldList):
        result = super()._store_init_global_fields(res)
        res.attr(
            "hasQueueJobBatchUserGroup",
            self.env.user.has_group("queue_job_batch.group_queue_job_batch_user"),
        )
        return result

    def _get_queue_job_batches(self):
        # See controllers.webclient.WebClient.store_systray_get_queue_job_batches
        self.ensure_one()
        return self.env["queue.job.batch"].search(
            [
                ("user_id", "=", self.id),
                ("is_read", "=", False),
            ]
        )
