"""Export the reviewed profile templates for a new membership, without host credentials."""
import json

from hermes import harness


def templates() -> dict:
    declared = harness.load(apply_overrides=False)
    return {
        name: {
            "config": harness.render_config(spec, None),
            "soul": (
                f"You serve as {', '.join(spec.roles)} for the active organization. "
                "Use only the supplied proposal brief, approved company facts and commercial terms. "
                "Ask for missing evidence before making a claim about the organization."
            ),
        }
        for name, spec in declared.profiles.items()
    }


if __name__ == "__main__":
    print(json.dumps(templates(), sort_keys=True))
