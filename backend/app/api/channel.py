"""Which front door a request came through: the MCP proxy marks itself with a header, everything else is the UI."""

from typing import Annotated, Literal

from fastapi import Depends, Header

Channel = Literal["mcp", "ui"]


def get_channel(x_proposer_channel: Annotated[str | None, Header()] = None) -> Channel:
    return "mcp" if x_proposer_channel == "mcp" else "ui"


ChannelDep = Annotated[Channel, Depends(get_channel)]
