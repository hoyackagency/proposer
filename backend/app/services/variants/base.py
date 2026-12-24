from collections.abc import Callable
from dataclasses import dataclass

from pydantic import BaseModel

# (payment_terms, signature_block, *, short=False, hidden=False, internal=True) -> writing-rules block.
# Passed in by the caller so variants never import proposal_writer_service,
# which would be circular.
WritingRulesRenderer = Callable[..., str]


@dataclass(frozen=True)
class ProposalVariant:
    """One proposal flavour: its agent identity, draft shape, and writing rules."""

    key: str
    agent_key: str
    draft_model: type[BaseModel]
    render_writing_rules: WritingRulesRenderer
