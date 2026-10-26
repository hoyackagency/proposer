"""What the layout pass changes in one render of the print HTML. A stub: Task 5 adds the repair fields in place."""

from dataclasses import dataclass


@dataclass
class LayoutOverrides:
    sentinels: bool = False
