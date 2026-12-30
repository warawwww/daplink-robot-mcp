import asyncio
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SESSION_TOOLS = {"connect", "start_recording", "stop_recording", "disconnect"}


def test_real_stdio_client_only_sees_observations_and_local_session_controls():
    async def run():
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "robot_dap.server", "--demo"]
        )
        async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
            init = await client.initialize()
            assert "ID change or undo" in init.instructions
            assert "replug the PC-side DAPLink" in init.instructions
            assert "Wait for confirmation" in init.instructions
            tools = (await client.list_tools()).tools
            names = {t.name for t in tools}
            assert names == SESSION_TOOLS | {
                "get_history",
                "get_latest",
                "list_probes",
                "identify_firmware",
                "search_symbols",
                "describe_type",
                "read_variables",
                "inventory",
                "switch_status",
                "inspect_can",
                "read_rtt",
                "capture",
            }
            assert {t.name for t in tools if not t.annotations.readOnlyHint} == SESSION_TOOLS
            assert not any(t.annotations.destructiveHint for t in tools)
            inv = await client.call_tool("inventory", {})
            assert not inv.isError and inv.structuredContent["mode"] == "demo"
            assert (await client.call_tool("switch_status", {})).isError

    asyncio.run(run())


def test_live_server_only_marks_the_opt_in_consumer_destructive():
    from robot_dap.server import create_server
    from robot_dap.service import Robot

    async def run():
        tools = await create_server(Robot(mode="live")).list_tools()
        writable = [t for t in tools if not t.annotations.readOnlyHint]
        assert {t.name for t in writable} == SESSION_TOOLS | {"consume_rtt"}
        assert [t.name for t in writable if t.annotations.destructiveHint] == ["consume_rtt"]
        tool = next(t for t in writable if t.name == "consume_rtt")
        assert tool.annotations.destructiveHint and not tool.annotations.idempotentHint
        assert set(tool.inputSchema["required"]) == {"board", "elf_sha256"}
        assert set(tool.inputSchema["properties"]) == {"board", "elf_sha256", "duration", "limit"}

    asyncio.run(run())
