"""One door for every paid generation (NRST-117 phase 3, plan 07: D-13, D-19).

A workspace has one counter. The app, a machine key (the MCP path) and a Sales-Funnel-Hub handoff all spend it, a
member of a subscribed workspace writes under the workspace's plan, and nothing reaches the proposal writer around
``generation_usage.check``.

Two kinds of test:

* behavior, against the real `core` (the ``spine`` tests, which need AUTH_TEST_POSTGRES_URL and SPINE_PATH, as
  tests/test_plan_windows.py does): three doors, one counter, in every order; a member under the owner's plan;
* structure, with the standard library ``ast`` module over the application package (no source-text search, so a rename
  is followed): every reference to the writer entry function is behind the check, and a new one is not until the test
  is told what it is. ``Analysis`` is the analyzer; its own tests give it small sources so the rule is proved on code
  that breaks it as well as on the application.
"""

from __future__ import annotations

import ast
import itertools
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlmodel import Session, select

import app as application
from app.models import Proposal, WriteJob
from app.services import generation_usage
from tests import spine_db
from tests import test_sales_funnel as hub
from tests.test_auth_postgres import _bearer, _work, app_engine, client, superuser, world  # noqa: F401  (fixtures)
from tests.test_plan_windows import _client_workspace, _row, _subscribe

spine = pytest.mark.skipif(
    not spine_db.AVAILABLE,
    reason="needs AUTH_TEST_POSTGRES_URL and SPINE_PATH (a northstar-spine checkout with migrations 0023 to 0025)")


@pytest.fixture(autouse=True)
def _organization_plans():
    """Overrides tests/conftest.py's fake of the same name: the plan is read from the real `core`."""


@pytest.fixture(autouse=True)
def _organization_kinds():
    """Overrides tests/conftest.py's fake of the same name: the kind is read from the real `core`."""


@pytest.fixture(autouse=True)
def _organization_owners():
    """Overrides tests/conftest.py's fake of the same name: owners are read from the real `core`."""


# --- behavior: three doors, one counter ------------------------------------------------------------------------------

DOORS = ("app", "api_key", "handoff")
WRITE_FROM_INPUT = "/api/v1/proposals/{}/agents/write-from-input?background=true"


def _workspace(client, world, superuser, app_engine, monkeypatch, *, plan="founder", status="active",
               counted: int = 4):
    """A subscribed client workspace with ``counted`` generations already made, and a way in by each door: a member
    signed in to the app, a machine key bound to the workspace, and a signed Sales-Funnel-Hub handoff.

    The plan is Founder Edition by default, because only it includes MCP access (phase 3, plan 09): a machine key of a
    Sales Rep workspace is refused on every request, so the machine-key door has a counter to share only on Founder
    (five generations in any rolling 24 hours). ``status`` is applied after the proposals are made: a workspace whose
    payment failed cannot make them through the key."""
    from app.core.config import get_settings
    from app.services import api_credentials

    organization, member = _client_workspace(world, "doorco")
    world.member(organization, "olive@doorco.test", "owner")
    now = datetime.now(timezone.utc)
    _subscribe(superuser, organization, plan, "active", now - timedelta(days=10), now + timedelta(days=20))
    for hours in range(counted):
        _row(app_engine, now - timedelta(hours=hours + 1), organization=organization)
    with Session(app_engine) as session:
        _, key = api_credentials.create(session, organization, "mcp", "member")
        session.commit()
    machine = {"Authorization": f"Bearer {key}"}
    monkeypatch.setattr(get_settings(), "sales_funnel_hub_signing_secret", hub.SECRET)
    monkeypatch.setattr(get_settings(), "sales_funnel_hub_organization_id", organization)
    proposals = {"app": _work(client, member, "App")[1], "api_key": _work(client, machine, "Key")[1]}
    if status != "active":
        from sqlalchemy import text

        with superuser.begin() as conn:
            conn.execute(text("UPDATE core.organization_billing SET status = :status WHERE organization_id = :org"),
                         {"status": status, "org": organization})

    def knock(door):
        if door == "handoff":
            return hub.receive(client, hub.brief(organization_id=organization), organization_id=organization)
        headers = member if door == "app" else machine
        return client.post(WRITE_FROM_INPUT.format(proposals[door]), headers=headers, json={"input_text": "Notes."})

    return organization, member, knock


def _refused_with_the_limit(door, response) -> None:
    assert response.status_code == 402, f"{door}: {response.status_code} {response.text}"
    body = response.json()["detail"]
    if door == "handoff":  # Sales-Funnel-Hub reads a plain message
        assert isinstance(body, str) and "proposal generations" in body, body
    else:
        assert (body["code"], body["limit_kind"], body["limit"]) == (
            "generation_limit_reached", "proposal_generations_per_day", 5), body


@spine
@pytest.mark.parametrize("order", list(itertools.permutations(DOORS)), ids="-".join)
def test_the_app_a_machine_key_and_a_sales_handoff_spend_one_workspace_counter(
        client, world, superuser, app_engine, monkeypatch, order):
    organization, _, knock = _workspace(client, world, superuser, app_engine, monkeypatch, counted=4)

    first, *others = order
    admitted = knock(first)

    assert admitted.status_code == 202, f"{first}: {admitted.status_code} {admitted.text}"  # the fifth, and last
    for door in others:
        _refused_with_the_limit(door, knock(door))
    with Session(app_engine) as session:  # only the admitted one made work
        assert len(session.exec(select(WriteJob)).all()) == 1
        assert len(session.exec(select(Proposal)).all()) == 2 + (first == "handoff")


@spine
@pytest.mark.parametrize("door", DOORS)
def test_a_workspace_whose_payment_failed_is_refused_at_every_door(
        client, world, superuser, app_engine, monkeypatch, door):
    _, _, knock = _workspace(client, world, superuser, app_engine, monkeypatch, status="past_due", counted=0)

    refused = knock(door)

    assert refused.status_code == 402, refused.text
    detail = refused.json()["detail"]
    if door == "handoff":
        assert isinstance(detail, str) and "payment" in detail.lower()
    else:
        assert detail["code"] == "payment_required", detail
    with Session(app_engine) as session:
        assert session.exec(select(WriteJob)).all() == []  # no write was queued


@spine
def test_a_member_with_the_lowest_writing_role_writes_under_the_plan_the_owner_subscribed(
        client, world, superuser, app_engine, monkeypatch):
    organization, member, knock = _workspace(client, world, superuser, app_engine, monkeypatch, counted=0)
    viewer = _bearer(world.member(organization, "vic@doorco.test", "viewer"))

    admitted = knock("app")

    assert admitted.status_code == 202, admitted.text  # `member` owns no subscription of its own: the workspace's plan
    usage = client.get("/api/v1/usage", headers=member).json()
    assert (usage["plan"], usage["plan_required"], usage["payment_required"]) == ("founder", False, False)
    assert usage["proposal_generations"]["in_progress"] == 1  # the workspace's counter, held by this member's write
    other = client.get("/api/v1/usage", headers=viewer).json()["proposal_generations"]
    assert (other["limit"], other["in_progress"]) == (5, 1)  # every member reads the same counter
    proposal = _work(client, member, "For the viewer")[1]
    refused = client.post(WRITE_FROM_INPUT.format(proposal), headers=viewer, json={"input_text": "Notes."})
    assert (refused.status_code, refused.json()["code"]) == (403, "insufficient_role")  # the role gate, not the plan's


# --- structure: nothing reaches the writer around the check -----------------------------------------------------------

@dataclass(frozen=True)
class Use:
    """A reference to a name that resolves to ``target``, inside ``caller``: called, or passed as a value."""

    caller: str
    target: str
    line: int
    keywords: dict = field(default_factory=dict, hash=False, compare=False)  # of the call it is the function of
    unconditional: bool = True  # on every path through the caller: not under an if, loop, handler, lambda or closure
    called: bool = False  # the reference is the function of a call


class Analysis:
    """The references between the functions of a set of modules, resolved through their imports.

    ``sources`` maps a module name to its source. A function is the outermost one (a module's function or a class's
    method); a reference inside a closure belongs to it. Module level code is the function ``<module>``."""

    def __init__(self, sources: dict[str, str], *, writer: str, gates: set[str], packages: frozenset[str] = frozenset()):
        self.writer, self.packages = writer, packages
        self.defs: set[str] = set()
        self.uses: dict[str, list[Use]] = {}
        trees = {name: ast.parse(text, filename=name) for name, text in sources.items()}
        for module, tree in trees.items():
            top = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
            imports = self._imports(module, tree.body)
            for scope, nodes in self._functions(module, tree):
                self.defs.add(scope)
                local = imports | self._imports(module, nodes)
                self.uses[scope] = list(self._uses(module, scope, nodes, local, top))
        self.gates = self._gate_closure(gates)

    # -- building

    def _imports(self, module: str, nodes) -> dict[str, str]:
        out: dict[str, str] = {}
        for root in nodes:
            for node in ast.walk(root):
                if isinstance(node, ast.ImportFrom):
                    base = node.module or ""
                    if node.level:  # a relative import
                        package = module if module in self.packages else module.rpartition(".")[0]
                        parts = package.split(".")[: len(package.split(".")) - (node.level - 1)]
                        base = ".".join(parts + ([node.module] if node.module else []))
                    for alias in node.names:
                        out[alias.asname or alias.name] = f"{base}.{alias.name}"
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        out[alias.asname or alias.name.split(".")[0]] = alias.name if alias.asname else alias.name.split(".")[0]
        return out

    @staticmethod
    def _functions(module: str, tree: ast.Module):
        loose = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield f"{module}.{node.name}", [node]
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        yield f"{module}.{node.name}.{item.name}", [item]
                    else:
                        loose.append(item)
            else:
                loose.append(node)
        yield f"{module}.<module>", loose

    def _uses(self, module: str, scope: str, nodes, imports: dict[str, str], top: set[str]):
        def resolve(node) -> str | None:
            if isinstance(node, ast.Name):
                if node.id in imports:
                    return imports[node.id]
                return f"{module}.{node.id}" if node.id in top else None
            if isinstance(node, ast.Attribute):
                base = resolve(node.value)
                return f"{base}.{node.attr}" if base else None
            return None

        calls: dict[int, ast.Call] = {}
        for root in nodes:
            for node in ast.walk(root):
                if isinstance(node, ast.Call):
                    calls[id(node.func)] = node
        conditional = self._conditional(nodes)
        for root in nodes:
            for node in ast.walk(root):
                if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
                    target = resolve(node)
                    if target is None:
                        continue
                    keywords, call = {}, calls.get(id(node))
                    if call is not None:
                        for keyword in call.keywords:
                            value = keyword.value
                            keywords[keyword.arg] = (value.value if isinstance(value, ast.Constant)
                                                     else resolve(value) or "<expression>")
                    yield Use(scope, target, node.lineno, keywords, id(node) not in conditional, call is not None)

    @staticmethod
    def _conditional(nodes) -> set[int]:
        """The ids of the nodes that are not on every path through their function: under an if, a loop, an exception
        handler or the else of a try, a conditional expression, a boolean operator, a comprehension, a lambda or a
        nested function."""
        skipped: set[int] = set()

        def branches(node, field: str, child) -> bool:
            if isinstance(node, (ast.If, ast.While, ast.IfExp)):
                return field != "test"
            if isinstance(node, (ast.For, ast.AsyncFor)):
                return field != "iter"
            if isinstance(node, ast.BoolOp):
                return child is not node.values[0]
            if isinstance(node, ast.Try):
                return field in ("handlers", "orelse")
            return isinstance(node, (ast.ExceptHandler, ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef, ast.ListComp,
                                     ast.SetComp, ast.DictComp, ast.GeneratorExp))

        def mark(node, conditional: bool) -> None:
            if conditional:
                skipped.add(id(node))
            for field, value in ast.iter_fields(node):
                for child in value if isinstance(value, list) else [value]:
                    if isinstance(child, ast.AST):
                        mark(child, conditional or branches(node, field, child))

        for root in nodes:
            # the function is the outermost, not a nested one: only the statements of its body are examined
            for statement in root.body if isinstance(root, (ast.FunctionDef, ast.AsyncFunctionDef)) else [root]:
                mark(statement, False)
        return skipped

    def _gate_closure(self, primitives: set[str]) -> set[str]:
        """The primitives, and every function that references one of them: calling it is going through a check."""
        gates = set(primitives)
        while True:
            more = {scope for scope, uses in self.uses.items() if any(u.target in gates for u in uses)} - gates
            if not more:
                return gates
            gates |= more

    # -- the rule

    def callers_of(self, target: str) -> list[Use]:
        return [u for uses in self.uses.values() for u in uses if u.target == target and u.caller != target]

    def gated(self, scope: str, line: int) -> bool:
        """Whether a check runs, on every path, before ``line`` of ``scope``."""
        return any(u.target in self.gates and u.unconditional and u.line < line for u in self.uses.get(scope, ()))

    def unchecked(self, target: str | None = None, *, exempt=frozenset(), _seen=frozenset()) -> list[str]:
        """The places from which ``target`` (the writer by default) is reached with no check before them: a use of the
        writer, or of a function that reaches it, that no check precedes in its function and in every caller of that
        function, up to the functions nothing calls (a route, a worker). ``exempt`` names functions that start from
        work already admitted."""
        target = target or self.writer
        found = []
        for use in self.callers_of(target):
            if use.caller in exempt or use.caller in _seen:
                continue
            explicit = use.keywords.get("writer")
            if explicit is not None and explicit != self.writer:  # run_write(..., writer=another) never reaches it
                continue
            if self.gated(use.caller, use.line):
                continue
            if self.callers_of(use.caller):
                found += self.unchecked(use.caller, exempt=exempt, _seen=_seen | {use.caller})
            else:
                found.append(f"{use.caller} (line {use.line}) reaches {target} with no check before it")
        return found


def _application() -> Analysis:
    root = Path(application.__file__).parent
    sources, packages = {}, set()
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root.parent).with_suffix("")
        parts = relative.parts[:-1] if relative.name == "__init__" else relative.parts
        if relative.name == "__init__":
            packages.add(".".join(parts))
        sources[".".join(parts)] = path.read_text()
    return Analysis(sources, writer=WRITER, gates=GATES, packages=frozenset(packages))


WRITER = "app.services.proposal_writer_service.run_proposal_writer"
GATES = {"app.services.generation_usage.check", "app.services.generation_usage.check_organization"}

# Work that starts from a job the check already admitted, or that is not a customer's generation. Each is named so a new
# one is a decision made in review, not by default.
ADMITTED_WORK = {
    "app.services.write_jobs.execute": (
        "Runs a job write_jobs.enqueue queued after generation_usage.check. A job admitted before a limit was reached "
        "still runs (D-19); test_only_the_check_gated_functions_make_write_jobs proves nothing else makes a job."),
}
SYSTEM_WORK = {  # an LLM call in the writer or revision role that is not a customer's proposal generation
    "app.services.adversarial.revision.call_writer": (
        "The one master revision after an adversarial review (a panel the platform runs on a draft already counted): "
        "system work, neither counted nor refused (test_the_master_revision_after_a_review_is_not_a_generation)."),
    "app.services.adversarial.revision.call_answers_writer": (
        "The owner-answer pass of the same master revision: system work."),
    "app.services.engine_pricing.describe_milestones": (
        "The planning calculator's milestone scopes (Hoyack's internal calibrated hours; a client organization is "
        "refused the calculator by auth.PLANNING_CALCULATOR_ROUTES): not a proposal generation."),
}
SYSTEM_CALLERS = {  # who may reference a system writer: the adversarial worker, which runs a panel or a pass from its queue
    "app.services.adversarial.revision.call_writer": ("app.services.adversarial.worker",),
    "app.services.adversarial.revision.call_answers_writer": ("app.services.adversarial.worker",
                                                              "app.services.adversarial.answers"),
}
WRITER_ROLES = ("writer", "revision")
CALL_JSON = "app.services.gov_writer_service._call_json"


@pytest.fixture(scope="module")
def code() -> Analysis:
    return _application()


def test_the_analysis_sees_the_functions_it_is_told_about(code):
    """Without this a renamed writer would leave every rule below passing on nothing."""
    for name in (WRITER, *GATES, *ADMITTED_WORK, *SYSTEM_WORK, *SYSTEM_CALLERS,
                 "app.services.write_jobs.enqueue", "app.services.write_jobs.reserve",
                 "app.api.routes.agents.write_proposal", "app.api.routes.agents.regenerate_draft_section"):
        assert name in code.defs or name.rpartition(".")[0] in {d.rpartition(".")[0] for d in code.defs}, name
    assert code.callers_of(WRITER), "nothing references the writer: the analysis has lost it"
    assert {"app.services.write_jobs.enqueue", "app.api.routes.agents._refuse_over_limit"} <= code.gates


def test_every_reference_to_the_proposal_writer_is_behind_the_plan_check(code):
    """Each is inside a function the test can follow up to a route or worker through a check that runs on every path
    before it, except the work named in ADMITTED_WORK. A new reference, or a new caller of a function that reaches the
    writer, fails here until it passes through generation_usage.check (or check_organization) or is named."""
    assert code.unchecked(exempt=frozenset(ADMITTED_WORK)) == []


def test_the_sites_the_writer_is_reached_from_are_the_ones_the_plan_names(code):
    """The proof above is only as good as the chain it follows: pin the four places the writer is referenced."""
    sites = {(u.caller.rsplit(".", 1)[1], u.caller.rsplit(".", 1)[0].rsplit(".", 1)[1]) for u in code.callers_of(WRITER)}
    assert sites == {("write_proposal", "agents"), ("_write_from_input_now", "agents"), ("call_writer", "write_jobs"),
                     ("regenerate_proposal_section", "proposal_writer_service")}, sites
    assert {u.caller for u in code.callers_of("app.services.proposal_writer_service.regenerate_proposal_section")} == {
        "app.api.routes.agents.regenerate_draft_section"}


def test_only_the_check_gated_functions_make_write_jobs(code):
    """A job runs without a second check (``execute``), so a row of write_job may only be made where a check ran: by
    ``enqueue`` (which checks) and ``reserve`` (reached only after one)."""
    makers = {u.caller for uses in code.uses.values() for u in uses
              if u.called and u.target.split(".")[-1] == "WriteJob" and u.target.startswith("app.models")}
    assert makers == {"app.services.write_jobs.enqueue", "app.services.write_jobs.reserve"}, makers
    enqueue = next(u for u in code.uses["app.services.write_jobs.enqueue"] if u.called and u.target.endswith(".WriteJob"))
    assert code.gated("app.services.write_jobs.enqueue", enqueue.line)
    assert code.unchecked("app.services.write_jobs.reserve") == []


def test_every_call_of_a_writer_role_model_is_named_as_system_work_and_called_from_its_worker(code):
    """The master revision calls the writer and revision roles through ``_call_json``, not through the proposal writer.
    It is system work and the test names it; any other call of those roles is a new door until it is named."""
    calls = {u.caller for u in code.callers_of(CALL_JSON) if u.keywords.get("role") in WRITER_ROLES}
    assert calls <= set(SYSTEM_WORK), f"unclassified call of a writer-role model: {sorted(calls - set(SYSTEM_WORK))}"
    assert {"app.services.adversarial.revision.call_writer"} <= calls
    for system, modules in SYSTEM_CALLERS.items():
        outside = {u.caller for u in code.callers_of(system) if not u.caller.startswith(tuple(m + "." for m in modules))}
        assert outside == set(), f"{system} is referenced outside {modules}: {sorted(outside)}"


def test_the_master_revision_neither_checks_nor_records_a_generation(code):
    inside = {u.caller for uses in code.uses.values() for u in uses
              if u.target.startswith("app.services.generation_usage.")
              and u.caller.startswith("app.services.adversarial.")}
    assert inside == set(), sorted(inside)


# --- the analysis itself, on code that breaks the rule ---------------------------------------------------------------

def _analysis(**sources: str) -> Analysis:
    return Analysis(sources, writer="svc.writer.run", gates={"svc.usage.check"})


WRITER_MODULE = "def run(*args):\n    return 1\n"
USAGE_MODULE = "def check(*args):\n    return None\n"


def test_a_route_that_checks_first_is_clean():
    routes = ("from svc import usage, writer\n"
              "def route(session):\n"
              "    usage.check(session)\n"
              "    return writer.run(session)\n")
    assert _analysis(**{"svc.writer": WRITER_MODULE, "svc.usage": USAGE_MODULE, "svc.routes": routes}).unchecked() == []


def test_a_new_call_that_does_not_check_fails():
    routes = ("from svc import usage, writer\n"
              "def route(session):\n"
              "    usage.check(session)\n"
              "    return writer.run(session)\n"
              "def scheduled(session):\n"
              "    return writer.run(session)\n")
    found = _analysis(**{"svc.writer": WRITER_MODULE, "svc.usage": USAGE_MODULE, "svc.routes": routes}).unchecked()
    assert found == ["svc.routes.scheduled (line 6) reaches svc.writer.run with no check before it"]


def test_a_check_that_runs_only_on_one_branch_does_not_cover_the_other():
    routes = ("from svc import usage, writer\n"
              "def route(session, background):\n"
              "    if background:\n"
              "        usage.check(session)\n"
              "    return writer.run(session)\n")
    found = _analysis(**{"svc.writer": WRITER_MODULE, "svc.usage": USAGE_MODULE, "svc.routes": routes}).unchecked()
    assert len(found) == 1 and "svc.routes.route" in found[0]


def test_a_check_after_the_writer_does_not_count():
    routes = ("from svc import usage, writer\n"
              "def route(session):\n"
              "    run = writer.run(session)\n"
              "    usage.check(session)\n"
              "    return run\n")
    assert _analysis(**{"svc.writer": WRITER_MODULE, "svc.usage": USAGE_MODULE, "svc.routes": routes}).unchecked()


def test_a_helper_that_reaches_the_writer_is_followed_to_its_caller():
    routes = ("from svc import usage, writer\n"
              "def helper(session):\n"
              "    return writer.run(session)\n"
              "def checked(session):\n"
              "    usage.check(session)\n"
              "    return helper(session)\n"
              "def unchecked(session):\n"
              "    return helper(session)\n")
    found = _analysis(**{"svc.writer": WRITER_MODULE, "svc.usage": USAGE_MODULE, "svc.routes": routes}).unchecked()
    assert found == ["svc.routes.unchecked (line 8) reaches svc.routes.helper with no check before it"]


def test_a_check_through_a_helper_that_checks_counts():
    routes = ("from svc import usage, writer\n"
              "def admit(session):\n"
              "    usage.check(session)\n"
              "def route(session):\n"
              "    admit(session)\n"
              "    return writer.run(session)\n")
    assert _analysis(**{"svc.writer": WRITER_MODULE, "svc.usage": USAGE_MODULE, "svc.routes": routes}).unchecked() == []


def test_the_writer_passed_as_a_value_is_a_reference_and_another_writer_is_not():
    routes = ("from svc import writer, runner\n"
              "def passes(session):\n"
              "    return runner.go(session, writer=writer.run)\n"
              "def other(session):\n"
              "    return runner.go(session, writer=print)\n")
    runner = "def go(session, writer=None):\n    return (writer or __import__('svc.writer').run)(session)\n"
    found = _analysis(**{"svc.writer": WRITER_MODULE, "svc.usage": USAGE_MODULE, "svc.routes": routes,
                         "svc.runner": runner}).unchecked()
    assert [f.split(" ")[0] for f in found] == ["svc.routes.passes"]


def test_an_exempt_function_is_not_followed():
    jobs = ("from svc import writer\n"
            "def execute(job):\n"
            "    return writer.run(job)\n")
    code = _analysis(**{"svc.writer": WRITER_MODULE, "svc.usage": USAGE_MODULE, "svc.jobs": jobs})
    assert code.unchecked() and code.unchecked(exempt={"svc.jobs.execute"}) == []


def test_a_relative_import_is_resolved():
    package = ("from . import writer\n"
               "def route(session):\n"
               "    return writer.run(session)\n")
    code = _analysis(**{"svc.writer": WRITER_MODULE, "svc.usage": USAGE_MODULE, "svc.routes": package})
    assert code.unchecked() == ["svc.routes.route (line 3) reaches svc.writer.run with no check before it"]
