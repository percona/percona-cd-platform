"""The readOnlyHint that a client sees on each tool.

Every read tool lists the hint, except the tools named in WRITES_OUTSIDE_JENKINS. No tool of another
tier lists it, so a client still asks the user before it builds, stops, replays or cancels.
"""

import pytest
from fastmcp import Client

from mcp_jenkins.server import mcp
from mcp_jenkins.server.tool_hints import READ_TAG, WRITES_OUTSIDE_JENKINS

_ALL_TIERS = {'read', 'operate', 'manage', 'write'}


@pytest.fixture
def all_tiers():
    mcp.enable(tags=_ALL_TIERS, only=True)
    yield
    mcp.enable(tags=_ALL_TIERS, only=True)


async def _client_hints() -> dict[str, bool]:
    async with Client(mcp) as client:
        listed = await client.list_tools()
    return {t.name: bool(t.annotations and t.annotations.readOnlyHint) for t in listed}


@pytest.mark.asyncio
async def test_hint_follows_the_read_tag(all_tiers):
    tags = {t.name: set(t.tags or ()) for t in await mcp.list_tools()}
    hints = await _client_hints()

    assert hints.keys() == tags.keys()
    for name, tool_tags in tags.items():
        expected = READ_TAG in tool_tags and name not in WRITES_OUTSIDE_JENKINS
        assert hints[name] is expected, name
    assert sum(hints.values()) == len([n for n, t in tags.items() if READ_TAG in t]) - len(WRITES_OUTSIDE_JENKINS)


@pytest.mark.asyncio
async def test_client_sees_the_hint_on_reads_only(all_tiers):
    hints = await _client_hints()

    for name in ('list_masters', 'get_readme', 'get_build_console_output', 'get_item_config', 'query_items'):
        assert hints[name] is True, name
    for name in ('build_item', 'replay_build', 'stop_build', 'stop_builds', 'cancel_queue_item'):
        assert hints[name] is False, name
    for name in ('create_item', 'set_item_config', 'delete_item', 'run_groovy_script', 'set_node_config'):
        assert hints[name] is False, name
    for name in WRITES_OUTSIDE_JENKINS:
        assert hints[name] is False, name


@pytest.mark.asyncio
async def test_get_tool_returns_the_hint(all_tiers):
    assert (await mcp.get_tool('list_masters')).annotations.readOnlyHint is True
    build_item = await mcp.get_tool('build_item')
    assert not (build_item.annotations and build_item.annotations.readOnlyHint)


@pytest.mark.asyncio
async def test_every_exception_is_a_registered_read_tool_with_a_reason(all_tiers):
    tags = {t.name: set(t.tags or ()) for t in await mcp.list_tools()}

    for name, reason in WRITES_OUTSIDE_JENKINS.items():
        assert READ_TAG in tags[name], name
        assert reason.strip(), name
