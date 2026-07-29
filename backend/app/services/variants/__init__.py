"""Proposal writer variants.

A variant supplies the parts of proposal generation that differ by deal type:
the writing-rules block, the draft model, and (from the Thunderstaff variant
onward) the pricing strategy. Everything else -- sanitizing, MSA rendering,
section regeneration, run logging -- stays shared in proposal_writer_service.
"""

from app.services.variants.base import ProposalVariant

__all__ = ["ProposalVariant"]
