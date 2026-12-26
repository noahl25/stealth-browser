"""Agent-local stdio proxy for an existing streamable-HTTP browser MCP server."""

import argparse
import asyncio
from pathlib import Path
from urllib.parse import urlparse

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent

from file_transfer import decode_file, read_file, workspace_path, write_file


def local_schema(description: str) -> dict:
    return {
        "type": "object",
        "properties": {
            "ref": {"type": "string", "description": "Snapshot reference or selector"},
            "path": {"type": "string", "description": description},
            "session": {"type": ["string", "null"], "description": "Browser tab session"},
        },
        "required": ["ref", "path"],
        "additionalProperties": False,
    }


class RemoteBrowser:
    def __init__(self, client: ClientSession, workspace: Path):
        self.client = client
        self.workspace = workspace.resolve()

    async def list_tools(self):
        tools = (await self.client.list_tools()).tools
        local = []
        for tool in tools:
            if tool.name == "dump_cookies":
                # Cookie dumps contain session credentials, not ordinary files.
                continue
            if tool.name in {"upload_file", "download_file"}:
                upload = tool.name == "upload_file"
                tool = tool.model_copy(update={
                    "inputSchema": local_schema("Existing agent-local file" if upload else "New agent-local destination file"),
                    "outputSchema": None,
                    "description": ("Select a website file input using an agent-local file. "
                                    if upload else "Click one download control and save the file on the agent's machine. ")
                                   + "Paths must be inside the configured workspace; max 10 MB.",
                })
            local.append(tool)
        return local

    async def call_tool(self, name: str, arguments: dict):
        if name == "dump_cookies":
            raise ValueError("Cookie export is only available in local browser mode.")
        if name not in {"upload_file", "download_file"}:
            return await self.client.call_tool(name, arguments)
        if set(arguments) - {"ref", "path", "session"} or "path" not in arguments:
            raise ValueError("Supply ref, path, and optionally session.")
        target = workspace_path(self.workspace, arguments["path"])
        params = {key: arguments[key] for key in ("ref", "session") if key in arguments}
        if name == "upload_file":
            return await self.client.call_tool(name, {**params, **read_file(target)})
        if target.exists() or not target.parent.is_dir():
            raise ValueError("Choose a new destination in an existing directory")
        result = await self.client.call_tool(name, params)
        if result.isError:
            return result
        payload = (result.meta or {}).get("download")
        if not isinstance(payload, dict) or not isinstance(payload.get("data_base64"), str):
            raise ValueError("Remote browser returned no file; do not repeat the click blindly.")
        data = decode_file(payload["data_base64"])
        try:
            size = write_file(target, data)
        except OSError:
            return CallToolResult(content=[TextContent(type="text", text="Browser download captured, but the local file could not be saved. Inspect the destination before retrying.")], isError=True)
        return CallToolResult(content=[TextContent(type="text", text=f"Saved {target} ({size} bytes).")])


async def run(url: str, workspace: Path):
    # The existing Docker server is not a public internet service. Use loopback
    # (including SSH port forwarding) or an authenticated private HTTPS proxy.
    parsed = urlparse(url)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}):
        raise ValueError("Use a loopback HTTP endpoint or a trusted HTTPS endpoint.")
    async with streamablehttp_client(url, timeout=90) as (read, write, _):
        async with ClientSession(read, write) as client:
            await client.initialize()
            proxy = RemoteBrowser(client, workspace)
            server = Server("stealth-browser-local")
            server.list_tools()(proxy.list_tools)
            server.call_tool()(proxy.call_tool)
            async with stdio_server() as (local_read, local_write):
                await server.run(local_read, local_write, server.create_initialization_options())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000/mcp")
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    args = parser.parse_args()
    asyncio.run(run(args.url, args.workspace))
