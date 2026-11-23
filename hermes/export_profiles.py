"""Export the reviewed profile templates for a new membership, without host credentials."""
import json

from hermes import harness


def templates() -> dict:
    declared = harness.load(apply_overrides=False)
    return {
        name: {"config": harness.render_config(spec, None), "soul": harness.soul_text(spec)}
        for name, spec in declared.profiles.items()
    }


if __name__ == "__main__":
    print(json.dumps(templates(), sort_keys=True))
