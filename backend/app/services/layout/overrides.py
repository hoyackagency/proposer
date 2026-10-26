"""What the layout pass changes in one render of the print HTML. Only the sentinel switch so far; the repair fields are
added here as the layout pass grows."""

from dataclasses import dataclass


@dataclass
class LayoutOverrides:
    sentinels: bool = False
