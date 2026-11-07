"""Print {profile: largest prompt_tokens} from the llm_call ledger as JSON (read-only; NULL counts ignored).

Run inside the live backend container; the host saves the output to hermes/state/role-prompt-sizes.json.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import func
from sqlmodel import Session, select

from app.core.db import engine
from app.models.llm_call import LlmCall


def largest_prompts(session: Session) -> dict[str, int]:
    rows = session.exec(
        select(LlmCall.profile, func.max(LlmCall.prompt_tokens))
        .where(LlmCall.prompt_tokens.is_not(None))
        .group_by(LlmCall.profile)
    ).all()
    return {profile: int(top) for profile, top in rows if top is not None}


def main() -> int:
    with Session(engine) as session:
        print(json.dumps(largest_prompts(session), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
