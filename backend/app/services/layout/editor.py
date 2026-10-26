"""The layout editor: the sidecar run that prepares the layout kit for a finished draft. A stub in this task: Task 10
completes it.

Import rules (Global Constraints): KitState is re-exported from layout.report; proposal_writer_service may be imported at module
level (it reaches neither document_service nor export_check); document_service is imported only inside the job function."""

from app.services.layout.report import KitState  # noqa: F401  (re-exported: editor.KitState)

AGENT_NAME = "layout_editor"
