"""Which tools tell the client that they change nothing.

A client such as Codex runs a tool without asking the user only when the tool lists readOnlyHint.
Every tool tagged read lists it, except the tools named in WRITES_OUTSIDE_JENKINS with the reason.
A tool of any other tier never lists it, so the client still asks before it builds, stops or cancels.
"""

from collections.abc import Sequence

from fastmcp.server.transforms import GetToolNext, Transform
from fastmcp.tools import Tool
from fastmcp.utilities.versions import VersionSpec
from mcp.types import ToolAnnotations

READ_TAG = 'read'

# Read tools that store a copy outside Jenkins.
WRITES_OUTSIDE_JENKINS: dict[str, str] = {
    'export_build_log': 'uploads the log to the export S3 bucket',
    'export_build_artifact': 'uploads the artifact to the export S3 bucket',
}


def _with_hint(tool: Tool) -> Tool:
    if READ_TAG not in tool.tags or tool.name in WRITES_OUTSIDE_JENKINS:
        return tool
    annotations = (tool.annotations or ToolAnnotations()).model_copy(update={'readOnlyHint': True})
    return tool.model_copy(update={'annotations': annotations})


class ReadOnlyHint(Transform):
    """Sets readOnlyHint on every read tool that changes nothing."""

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [_with_hint(tool) for tool in tools]

    async def get_tool(self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None) -> Tool | None:
        tool = await call_next(name, version=version)
        return None if tool is None else _with_hint(tool)
