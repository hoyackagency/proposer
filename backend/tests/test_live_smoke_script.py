from scripts.live_smoke import summary_row, find_or_create_client


class FakeHttp:
    def __init__(self, existing):
        self.existing, self.created = existing, []

    def get(self, path, **kw):
        class R: status_code = 200
        R.json = lambda self_: self.existing
        return R()

    def post(self, path, json):
        self.created.append(json)
        class R: status_code = 201
        R.json = lambda self_: {"id": "new", **json}
        return R()


def test_find_or_create_client_reuses_by_name() -> None:
    http = FakeHttp([{"id": "c1", "company_name": "ACME Smoke (synthetic)"}])
    assert find_or_create_client(http, "ACME Smoke (synthetic)")["id"] == "c1" and http.created == []
    http = FakeHttp([])
    assert find_or_create_client(http, "ACME Smoke (synthetic)")["id"] == "new" and http.created[0]["company_name"] == "ACME Smoke (synthetic)"


def test_summary_row_is_one_markdown_table_line() -> None:
    row = summary_row({"when": "2026-10-18T20:00Z", "proposal": "abc", "write_s": 301.2, "model": "hermes/proposal-writer",
                       "valid_reviews": 16, "verdict": "BLOCKED", "authored": 0, "export_warns": 3, "export_blocks": 0})
    assert row == "| 2026-10-18T20:00Z | abc | 301 s | hermes/proposal-writer | 16/16 | BLOCKED | 0 | 3 warn / 0 block |"
