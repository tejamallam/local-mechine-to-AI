"""Through the real MCP protocol, with the server in-process."""

import json
import sys

import pytest
from mcp import Client

from localmcp.config import init_config, load_settings
from localmcp.server import build_server

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell")


@pytest.fixture
def server(tmp_path):
    init_config("test.ngrok-free.app", home=tmp_path / "home")
    mcp, _ = build_server(load_settings(tmp_path / "home"))
    return mcp


async def call(client, tool, args):
    result = await client.call_tool(tool, args)
    return json.loads("".join(c.text for c in result.content))


@pytest.mark.anyio
async def test_tools_and_flows(server, tmp_path):
    work = str(tmp_path)
    async with Client(server) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert {"run_command", "read_file", "write_file", "start_job", "upload_file"} <= names
        assert "delete_file" not in names

        done = await call(client, "run_command", {"command": "'hi'", "working_directory": work})
        assert done["status"] == "done" and done["stdout"].strip() == "hi" and done["exit_code"] == 0

        blocked = await call(client, "run_command", {"command": "rm x", "working_directory": work})
        assert blocked["status"] == "blocked"

        args = {"command": "setx LOCALMCP_TEST_UNUSED 1", "working_directory": work}
        ask = await call(client, "run_command", args)
        assert ask["status"] == "needs_approval"
        bad = await call(client, "run_command", {**args, "command": "setx OTHER 1", "approval_id": ask["approval_id"]})
        assert bad["status"] == "needs_approval"

        info = await call(client, "system_info", {})
        assert info["running_as_admin"] is False or info["running_as_admin"] is True

        secret_read = await call(client, "read_file", {"path": str(tmp_path / "home" / "config.toml")})
        assert secret_read["status"] == "error"


@pytest.fixture
def anyio_backend():
    return "asyncio"
