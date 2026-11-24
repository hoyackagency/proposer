from uuid import uuid4

import pytest

from app.core.config import get_settings
from app.services import msa_template_service as templates


def test_each_organization_owns_its_templates(tmp_path, monkeypatch):
    legacy, team, other = uuid4(), uuid4(), uuid4()
    monkeypatch.setattr(templates, "DOCS_DIR", tmp_path / "legacy")
    monkeypatch.setattr(get_settings(), "generated_documents_dir", str(tmp_path / "exports"))
    monkeypatch.setattr(get_settings(), "legacy_msa_organization_id", legacy)
    monkeypatch.setattr(get_settings(), "storage_bucket", "")
    templates.save_msa_template("MSA-Team.md", "Legacy terms", legacy)
    templates.save_msa_template("MSA-Team.md", "Team terms", team)
    assert templates.read_msa_template("MSA-Team.md", team) == "Team terms"
    assert templates.read_msa_template("MSA-Team.md", legacy) == "Legacy terms"
    assert templates.list_msa_templates(other) == []
    with pytest.raises(FileNotFoundError):
        templates.delete_msa_template("MSA-Team.md", other)
    templates.rename_msa_template("MSA-Team.md", "MSA-Renamed.md", team)
    assert templates.read_msa_template("MSA-Renamed.md", team) == "Team terms"
