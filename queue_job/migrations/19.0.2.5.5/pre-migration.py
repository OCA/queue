# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)
from odoo import api, models
from odoo.tools import SQL, sql

from odoo.addons.queue_job.models.queue_job import QueueJob


def migrate(cr, version):
    """Give an index the comment its model declares, before the models load

    The ORM drops and creates again an index whose comment is not the one of its
    model, and a big table makes it slow. The model is not in the registry yet, so
    the indexes are read from the class that declares them.
    """
    env = api.Environment(cr, api.SUPERUSER_ID, {})
    # A pre-migration runs before the models of the module are loaded, so
    # env["queue.job"]._table is not available yet at this point.
    table = QueueJob._table or QueueJob._name.replace(".", "_")
    for table_object in QueueJob._table_object_definitions:
        if not isinstance(table_object, models.Index):
            continue
        name = sql.make_identifier(f"{table}_{table_object.name}")
        _indexdef, comment = sql.index_definition(cr, name)
        definition = table_object.get_definition(env.registry)
        if not comment or comment == definition:
            continue
        cr.execute(SQL("COMMENT ON INDEX %s IS %s", SQL.identifier(name), definition))
