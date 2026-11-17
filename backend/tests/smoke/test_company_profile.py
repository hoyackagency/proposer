import pytest

from tests.pipeline import flow
from tests.smoke.test_workspace import _launch

pytestmark = pytest.mark.smoke


def test_company_profile_page_saves_prepared_by_and_keeps_every_other_field(served) -> None:
    """The Company Profile page shows the "Prepared by" name and saves it. PUT /company-profile is a full replace, so the
    page must send the name with the rest: after the save every other field is what it was."""
    from playwright.sync_api import expect, sync_playwright

    url, p = served
    before = p.http.get(f"{flow.API}/company-profile").json()
    assert before["prepared_by"] == "Brandon Cross"
    errors: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = _launch(pw)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 1050})
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(f"{url}/profile")
                field = page.get_by_label("Prepared by")
                expect(field).to_have_value("Brandon Cross", timeout=15_000)
                save = page.get_by_role("button", name="Save Company Profile")
                field.fill("   ")
                expect(save).to_be_disabled()  # a blank name is never sent
                field.fill("Hoyack Proposals Desk")
                save.click()
                saved = flow.wait_until(lambda: p.http.get(f"{flow.API}/company-profile").json(),
                                        lambda profile: profile["prepared_by"] == "Hoyack Proposals Desk", budget=15)
                assert {**saved, "prepared_by": "Brandon Cross"} == before
            finally:
                browser.close()
    finally:
        p.http.put(f"{flow.API}/company-profile", json=before)
    assert errors == [], errors
