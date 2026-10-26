"""The layout kit (the layout editor's output, checked item by item before the export uses it). A stub in this task: Tasks 7
and 8 extend it in place.

Import rules (Global Constraints): the module-level imports stay pydantic, typing, hashlib, re, types.SimpleNamespace,
layout.report and layout.holes.LIMITS. Everything from export_check, adversarial, document_service and layout.registry is
imported inside the functions that need it (Task 8): export_check/checks.py imports export_check/model.py, which imports
layout/report.py, so a module-level import of either here would be a cycle that leaves ExportFacts undefined."""

from app.services.layout.report import Declined  # noqa: F401  (re-exported: kit.Declined is the one name every task uses)
