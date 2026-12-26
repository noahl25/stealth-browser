import asyncio
import base64
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from mcp.types import CallToolResult, Tool

import mcp_server
from file_transfer import MAX_FILE_BYTES
from remote_client import RemoteBrowser


class HttpBrowser:
    """Exercise actual MCP HTTP serialization without a real website."""
    def __init__(self, client):
        self.client = client
        self.headers = {"Accept": "application/json, text/event-stream"}
        self.message_id = 0

    async def rpc(self, method, params=None, notification=False):
        self.message_id += 1
        body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notification:
            body["id"] = self.message_id
        response = await self.client.post("/mcp", headers=self.headers, json=body)
        response.raise_for_status()
        if notification:
            return None
        if "mcp-session-id" in response.headers:
            self.headers["mcp-session-id"] = response.headers["mcp-session-id"]
        return response.json()["result"]

    async def initialize(self):
        await self.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                      "clientInfo": {"name": "test", "version": "1"}})
        await self.rpc("notifications/initialized", notification=True)

    async def list_tools(self):
        response = await self.rpc("tools/list")
        return SimpleNamespace(tools=[Tool.model_validate(tool) for tool in response["tools"]])

    async def call_tool(self, name, arguments):
        result = await self.rpc("tools/call", {"name": name, "arguments": arguments})
        return CallToolResult.model_validate(result)


class RemoteFileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.agent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.server = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = b"\x00\xffPDF arbitrary bytes\x00"
        self.input = self.agent / "report.pdf"
        self.input.write_bytes(self.data)
        self.artifact = self.server / "download"
        self.artifact.write_bytes(self.data)
        self.download = SimpleNamespace(suggested_filename="report.pdf", path=AsyncMock(return_value=self.artifact),
                                        cancel=AsyncMock(), delete=AsyncMock(side_effect=self.artifact.unlink))
        self.listeners = {}
        async def click(**kwargs):
            if event := self.listeners.get("download"):
                event(self.download)
        self.locator = SimpleNamespace(set_input_files=AsyncMock(), click=AsyncMock(side_effect=click))
        self.page = SimpleNamespace(locator=Mock(return_value=SimpleNamespace(first=self.locator)),
                                    on=self.listeners.__setitem__, remove_listener=lambda event, cb: self.listeners.pop(event))
        refs = SimpleNamespace(resolve=lambda ref: ref)
        self.state = SimpleNamespace(resolve=Mock(return_value=(self.page, refs, "s1")))
        self.enterContext(patch.object(mcp_server, "_state", self.state))
        self.control = self.enterContext(patch.object(mcp_server._takeover, "assert_agent_control"))
        self.enterContext(patch.object(mcp_server, "_LOCAL_STDIO", False))

    async def test_roundtrip_through_mcp_http_with_separate_directories(self):
        server = mcp_server.FastMCP("file-transfer-test", **mcp_server.file_transport_options())
        server.add_tool(mcp_server.upload_file)
        server.add_tool(mcp_server.download_file, structured_output=False)
        server.add_tool(mcp_server.dump_cookies)
        app = server.streamable_http_app()
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000") as client:
                remote = HttpBrowser(client)
                await remote.initialize()
                proxy = RemoteBrowser(remote, self.agent)
                tools = {t.name: t for t in await proxy.list_tools()}
                self.assertNotIn("dump_cookies", tools)
                self.assertEqual(set(tools["upload_file"].inputSchema["required"]), {"ref", "path"})
                result = await proxy.call_tool("upload_file", {"ref": "input[type=file]", "path": "report.pdf", "session": "s2"})
                self.assertFalse(result.isError)
                self.locator.set_input_files.assert_awaited_once_with(
                    {"name": "report.pdf", "mimeType": "application/pdf", "buffer": self.data}, timeout=15000)
                self.state.resolve.assert_called_with("s2")
                # A raw HTTP client cannot read/write the browser filesystem.
                rejected = await remote.call_tool("upload_file", {"ref": "input", "path": str(self.artifact)})
                self.assertTrue(rejected.isError)
                rejected = await remote.call_tool("download_file", {"ref": "#download", "path": str(self.server / "out")})
                self.assertTrue(rejected.isError)
                self.locator.click.assert_not_awaited()
                result = await proxy.call_tool("download_file", {"ref": "#download", "path": "downloaded.pdf"})
                self.assertFalse(result.isError)
                self.assertIsNone(result.meta)
                self.assertEqual((self.agent / "downloaded.pdf").read_bytes(), self.data)
                self.assertFalse(self.artifact.exists())
                self.assertFalse(self.listeners)
                self.assertNotIn(base64.b64encode(self.data).decode(), result.model_dump_json())
                # Transport accepts a payload larger than the legacy 4 MiB body limit.
                self.input.write_bytes(b"x" * MAX_FILE_BYTES)
                result = await proxy.call_tool("upload_file", {"ref": "input", "path": "report.pdf"})
                self.assertFalse(result.isError)
                self.assertEqual(len(self.locator.set_input_files.await_args.args[0]["buffer"]), MAX_FILE_BYTES)

    async def test_proxy_blocks_outside_workspace_and_overwrites_before_remote_click(self):
        remote = SimpleNamespace(call_tool=AsyncMock())
        proxy = RemoteBrowser(remote, self.agent)
        (self.agent / "escape").symlink_to(self.server, target_is_directory=True)
        for name, path in (("upload_file", str(self.artifact)), ("upload_file", "escape/download"),
                           ("download_file", "report.pdf"), ("download_file", "escape/new"),
                           ("download_file", "../new"), ("download_file", "missing/new")):
            with self.subTest(name=name, path=path), self.assertRaises(ValueError):
                await proxy.call_tool(name, {"ref": "input", "path": path})
        remote.call_tool.assert_not_awaited()

    async def test_download_oversize_is_discarded(self):
        self.artifact.write_bytes(b"x" * (MAX_FILE_BYTES + 1))
        result = await mcp_server.download_file("button")
        self.assertTrue(result.isError)
        self.assertFalse(self.artifact.exists())
        self.assertIsNone(result.meta)

    async def test_invalid_upload_does_not_touch_browser(self):
        for filename, encoded in (("../secret", "eA=="), ("valid", "bad!")):
            with self.assertRaises(ValueError):
                await mcp_server.upload_file("input", filename=filename, content_type="text/plain", data_base64=encoded)
        self.state.resolve.assert_not_called()
        self.locator.set_input_files.assert_not_awaited()

    async def test_takeover_still_blocks_transfers(self):
        self.control.side_effect = RuntimeError("User has control")
        with self.assertRaises(RuntimeError):
            await mcp_server.upload_file("input", filename="a", content_type="text/plain", data_base64="")
        with self.assertRaises(RuntimeError):
            await mcp_server.download_file("button")
        self.state.resolve.assert_not_called()

    async def test_local_stdio_upload_and_download_still_support_paths(self):
        with patch.object(mcp_server, "_LOCAL_STDIO", True):
            result = await mcp_server.upload_file("input", path=str(self.input))
            self.assertIn("report.pdf", result)
            result = await mcp_server.download_file("button", path=str(self.agent / "saved.pdf"))
            self.assertFalse(result.isError)
            self.assertEqual((self.agent / "saved.pdf").read_bytes(), self.data)
            self.assertFalse(self.artifact.exists())
