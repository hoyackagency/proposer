"""Shared fixtures: the planning-suite Appendix B worked example as frozen inputs.

24 EPs and 8 LFs over five requirements; subtype mix ILF 7, EIF 1, EI 14, EO 4, EQ 6.
R-002 has two EPs rated CPLX High; every R-005 item is CPLX High.
Every EO derives data, with its quote (6.3.2: a retrieval-only output is an EQ, not an EO).
"""

from app.estimation.engine.schemas import (
    ElementaryProcess,
    FunctionList,
    ItemClassification,
    LogicalFile,
    Requirement,
    UncertaintyFlags,
)

# (r_id, ILF count, EIF count, EI, EO, EQ, number of EPs rated CPLX High, uncertainty flag count)
LAYOUT = [
    ("R-001", 1, 0, 2, 1, 1, 0, 0),
    ("R-002", 2, 0, 4, 1, 1, 2, 1),
    ("R-003", 2, 0, 3, 1, 1, 0, 1),
    ("R-004", 2, 0, 3, 1, 1, 0, 1),
    ("R-005", 0, 1, 2, 0, 2, 4, 3),
]
FLAG_SETS = {
    0: UncertaintyFlags(),
    1: UncertaintyFlags(undocumented_external=True),
    3: UncertaintyFlags(derived=False, undocumented_external=True, no_acceptance_criterion=True, new_technology=True),
}
QUOTE = "The client said so."
TOPIC = {"R-001": "accounts", "R-002": "ordering", "R-003": "catalog", "R-004": "admin", "R-005": "payments"}
WORDS = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"]


def appendix_b(ai_class: str = "feature_code") -> tuple[list[Requirement], FunctionList, list[ItemClassification]]:
    requirements: list[Requirement] = []
    lfs: list[LogicalFile] = []
    eps: list[ElementaryProcess] = []
    classes: list[ItemClassification] = []
    orders_ilf = "LF-R-002-1"
    for r_id, n_ilf, n_eif, n_ei, n_eo, n_eq, n_high, n_flags in LAYOUT:
        requirements.append(Requirement(r_id=r_id, provenance="client_stated", flags=FLAG_SETS[n_flags]))
        own: list[str] = []
        for i in range(1, n_ilf + n_eif + 1):
            lf_id = f"LF-{r_id}-{i}"
            kind = "ILF" if i <= n_ilf else "EIF"
            lfs.append(LogicalFile(lf_id=lf_id, name=f"{TOPIC[r_id]} records {WORDS[i - 1]}", kind=kind, r_ids=[r_id], quote=QUOTE, provenance="client_stated"))
            own.append(lf_id)
            high = r_id == "R-005"
            classes.append(ItemClassification(item_id=lf_id, ai_activity_class=ai_class, complexity="high" if high else "nominal"))
        subtypes = ["EI"] * n_ei + ["EO"] * n_eo + ["EQ"] * n_eq
        for j, subtype in enumerate(subtypes, start=1):
            ep_id = f"EP-{r_id}-{j}"
            eps.append(
                ElementaryProcess(
                    ep_id=ep_id,
                    name=f"{TOPIC[r_id]} {WORDS[j - 1]}",
                    subtype=subtype,
                    reads=[own[(j - 1) % len(own)]] if subtype != "EI" else [],
                    maintains=([own[(j - 1) % n_ilf]] if n_ilf else [orders_ilf]) if subtype == "EI" else [],
                    derives_data=subtype == "EO",
                    flag_quotes={"derives_data": QUOTE} if subtype == "EO" else {},
                    r_ids=[r_id],
                    quote=QUOTE,
                    provenance="client_stated",
                )
            )
            classes.append(ItemClassification(item_id=ep_id, ai_activity_class=ai_class, complexity="high" if j <= n_high else "nominal"))
    return requirements, FunctionList(logical_files=lfs, elementary_processes=eps), classes
