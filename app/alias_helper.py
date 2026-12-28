from app.models.workflow_alias import WorkflowModuleAlias
from app.extensions import db
from app.utils.batch_reads import once


def get_approval_module(module_code):
    """The module whose approval path this module uses: its own, unless an alias says another."""
    # a small settings table: every permission check asks for it, a screen reads it once
    aliases = once("workflow_module_alias", lambda: dict(
        db.session.query(WorkflowModuleAlias.module_code, WorkflowModuleAlias.approval_module_code)))
    return aliases.get(module_code, module_code)
