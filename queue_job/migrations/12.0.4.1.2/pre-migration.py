# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

from odoo.tools.sql import table_exists


def migrate(cr, version):
    if not table_exists(cr, "queue_job"):
        return
    # Drop index 'queue_job_identity_key_state_partial_index' when it misses
    # the 'wait_dependencies' state, it will be recreated during the update.
    # An index already built with the new predicate (e.g. created
    # concurrently beforehand on a big table) is kept.
    cr.execute(
        "SELECT indexdef FROM pg_indexes "
        "WHERE indexname = 'queue_job_identity_key_state_partial_index'"
    )
    row = cr.fetchone()
    if row and "wait_dependencies" not in row[0]:
        cr.execute("DROP INDEX queue_job_identity_key_state_partial_index;")
