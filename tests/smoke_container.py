"""Run inside the built image with the Compose security and filesystem settings."""

import asyncio
import sys

import httpx

from browser_utils import take_snapshot
from human_takeover import HumanTakeoverManager
from mcp_server import BrowserState


async def main():
    state = BrowserState()
    takeover = HumanTakeoverManager(state)
    try:
        print(await state.open(enable_human_takeover=True), flush=True)
        page, refs, sid = state.resolve()
        page.set_default_timeout(5000)
        await page.goto('data:text/html,<input type="checkbox" aria-label="Choice"><button>First</button><button>Second</button>', wait_until="domcontentloaded")
        snapshot = await take_snapshot(page, refs)
        assert '[checkbox] "Choice"' in snapshot and "checked" not in snapshot, snapshot
        assert '[button] "Second"' in snapshot, snapshot
        await page.locator(refs.resolve("@e3")).click()
        await page.locator(refs.resolve("@e1")).check()
        checked_snapshot = await take_snapshot(page, refs)
        assert any("[checkbox]" in line and "checked" in line
                   for line in checked_snapshot.splitlines()), checked_snapshot
        await page.goto("data:text/html,<title>Navigation</title>")
        assert refs.count == 0

        other_sid = await state.open_session()
        other_page, _, _ = state.resolve(other_sid)
        await other_page.close()
        assert other_sid not in state.sessions

        assets = takeover._check_requirements()
        await takeover._start_x11vnc("testpass")
        reader, writer = await asyncio.open_connection("127.0.0.1", takeover._vnc_port)
        assert (await reader.readexactly(12)).startswith(b"RFB ")
        writer.close()
        await writer.wait_closed()
        await takeover._start_gateway(assets)
        async with httpx.AsyncClient() as client:
            response = await client.get(f"http://127.0.0.1:{takeover._gateway_port}/healthz")
            assert response.status_code == 200 and response.text == "ok"
        print("PASS: headed Chromium, snapshots, navigation, tab cleanup, VNC, and HTTP gateway", flush=True)
    finally:
        await takeover.shutdown()
        await state.close()

    server = await asyncio.create_subprocess_exec(
        sys.executable, "mcp_server.py", "--transport", "streamable-http",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        async with httpx.AsyncClient() as client:
            for _ in range(100):
                try:
                    response = await client.get("http://127.0.0.1:8000/mcp")
                    assert response.status_code == 406, response.text
                    break
                except httpx.ConnectError:
                    if server.returncode is not None:
                        raise RuntimeError((await server.stdout.read()).decode())
                    await asyncio.sleep(0.05)
            else:
                raise RuntimeError("MCP HTTP server did not start")
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        async with streamablehttp_client("http://127.0.0.1:8000/mcp") as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.list_tools()
                assert any(tool.name == "open_browser" for tool in result.tools)
        print("PASS: MCP HTTP startup, client initialization, and tool discovery", flush=True)
    finally:
        if server.returncode is None:
            server.terminate()
        output, _ = await asyncio.wait_for(server.communicate(), timeout=10)
        assert b"Application shutdown complete" in output, output.decode()


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), timeout=60))
