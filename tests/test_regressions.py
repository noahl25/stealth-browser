import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from browser_utils import RefStore, take_snapshot
from human_takeover import HumanHandoff, HumanTakeoverManager
from mcp_server import BrowserState
import mcp_server


def fake_page():
    page = Mock()
    page.goto = AsyncMock()
    page.close = AsyncMock()
    page.bring_to_front = AsyncMock()
    page.url = "about:blank"
    return page


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.state = BrowserState()
        self.page = fake_page()
        self.context = SimpleNamespace(
            pages=[self.page], close=AsyncMock(), new_page=AsyncMock(return_value=self.page)
        )
        self.profile = tempfile.TemporaryDirectory()
        self.addCleanup(self.profile.cleanup)
        self.env = patch.dict("os.environ", {"STEALTH_BROWSER_PROFILE": self.profile.name})
        self.env.start()
        self.addCleanup(self.env.stop)

    async def test_concurrent_open_launches_once(self):
        async def launch(*args, **kwargs):
            await asyncio.sleep(0)
            return self.context

        with patch("cloakbrowser.launch_persistent_context_async", side_effect=launch) as launcher:
            await asyncio.gather(self.state.open(), self.state.open())
        self.assertEqual(launcher.call_count, 1)
        self.assertEqual(len(self.state.sessions), 1)

    async def test_failed_initial_navigation_closes_context(self):
        self.page.goto.side_effect = RuntimeError("navigation failed")
        with patch("cloakbrowser.launch_persistent_context_async", return_value=self.context):
            with self.assertRaisesRegex(RuntimeError, "navigation failed"):
                await self.state.open()
        self.context.close.assert_awaited_once()
        self.assertFalse(self.state.is_open)
        self.assertFalse(self.state.sessions)

    async def test_cancelled_launch_stops_display(self):
        self.state._start_xvfb = AsyncMock(return_value=":99")
        self.state._stop_xvfb = AsyncMock()
        with patch("cloakbrowser.launch_persistent_context_async", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.state.open(headed=True, use_xvfb=True)
        self.state._stop_xvfb.assert_awaited_once()

    async def test_failed_tab_navigation_leaves_no_session(self):
        self.state.context = self.context
        self.page.goto.side_effect = RuntimeError("bad URL")
        with self.assertRaisesRegex(RuntimeError, "bad URL"):
            await self.state.open_session("bad URL")
        self.assertFalse(self.state.sessions)
        self.page.close.assert_awaited_once()

    async def test_page_events_remove_closed_tabs_and_clear_navigation_refs(self):
        self.state.context = self.context
        sid = self.state._register(self.page)
        self.state._default = sid
        other_sid = self.state._register(fake_page())
        refs = self.state.sessions[sid]["refs"]
        refs.add("/html/button")
        callbacks = dict(call.args for call in self.page.on.call_args_list)
        callbacks["framenavigated"](object())
        self.assertEqual(refs.count, 1)
        callbacks["framenavigated"](self.page.main_frame)
        self.assertEqual(refs.count, 0)
        callbacks["close"]()
        self.assertNotIn(sid, self.state.sessions)
        self.assertEqual(self.state._default, other_sid)

    async def test_new_tab_becomes_default_when_no_tabs_remain(self):
        self.state.context = self.context
        sid = await self.state.open_session()
        self.assertEqual(self.state.resolve()[2], sid)

    async def test_popup_adoption_does_not_duplicate_registered_page(self):
        self.state.context = self.context
        sid = self.state._adopt_orphans()[0]
        self.assertEqual(self.state._register(self.page), sid)
        self.assertEqual(len(self.state.sessions), 1)

    async def test_failed_close_keeps_session_available(self):
        sid = self.state._register(self.page)
        self.page.close.side_effect = RuntimeError("close failed")
        with self.assertRaisesRegex(RuntimeError, "close failed"):
            await self.state.close_session(sid)
        self.assertIn(sid, self.state.sessions)

    async def test_lifespan_cleans_up_browser_even_if_takeover_shutdown_fails(self):
        with patch.object(mcp_server._takeover, "shutdown", side_effect=RuntimeError("failed")):
            with patch.object(mcp_server._state, "close", new_callable=AsyncMock) as close:
                with self.assertRaisesRegex(RuntimeError, "failed"):
                    async with mcp_server._server_lifespan(None):
                        pass
                close.assert_awaited_once()

    async def test_close_browser_is_blocked_during_takeover(self):
        with patch.object(mcp_server._takeover, "assert_agent_control", side_effect=RuntimeError("paused")):
            with patch.object(mcp_server._state, "close", new_callable=AsyncMock) as close:
                with self.assertRaisesRegex(RuntimeError, "paused"):
                    await mcp_server.close_browser()
                close.assert_not_awaited()


class SnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def snapshot(self, root, nodes):
        cdp = SimpleNamespace(
            send=AsyncMock(side_effect=[{"root": root}, {"nodes": nodes}]),
            detach=AsyncMock(),
        )
        page = SimpleNamespace(context=SimpleNamespace(new_cdp_session=AsyncMock(return_value=cdp)))
        refs = RefStore()
        return await take_snapshot(page, refs), refs

    async def test_checkbox_false_strings_are_not_reported_as_checked(self):
        root = {"children": [{"localName": "input", "backendNodeId": 1}]}
        node = {"role": {"value": "checkbox"}, "backendDOMNodeId": 1,
                "properties": [{"name": "checked", "value": {"value": "false"}}]}
        text, refs = await self.snapshot(root, [node])
        self.assertNotIn("checked", text)
        self.assertEqual(refs.count, 1)
        node["properties"][0]["value"]["value"] = "true"
        text, _ = await self.snapshot(root, [node])
        self.assertIn("checked", text)

    async def test_sibling_paths_and_deep_dom(self):
        root = {"children": [{"localName": "button", "backendNodeId": 1},
                             {"localName": "button", "backendNodeId": 2}]}
        for _ in range(1100):
            root = {"localName": "div", "children": [root]}
        nodes = [{"role": {"value": "button"}, "backendDOMNodeId": n} for n in (1, 2)]
        _, refs = await self.snapshot(root, nodes)
        self.assertTrue(refs.resolve("@e1").endswith("/button[1]"))
        self.assertTrue(refs.resolve("@e2").endswith("/button[2]"))

    async def test_detach_failure_does_not_hide_snapshot_error(self):
        cdp = SimpleNamespace(send=AsyncMock(side_effect=ValueError("original")),
                              detach=AsyncMock(side_effect=RuntimeError("closed")))
        page = SimpleNamespace(context=SimpleNamespace(new_cdp_session=AsyncMock(return_value=cdp)))
        with self.assertRaisesRegex(ValueError, "original"):
            await take_snapshot(page, RefStore())


class TakeoverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.state = SimpleNamespace(sessions={}, _adopt_orphans=Mock(),
                                     resolve=Mock(return_value=(fake_page(), RefStore(), "s1")))
        self.manager = HumanTakeoverManager(self.state)
        self.manager._handoff = HumanHandoff(
            id="handoff", session="s1", token_hash=self.manager._token_hash("secret"),
            vnc_password="password", created_at=time.time(), expires_at=time.time() + 600,
            status="waiting",
        )
        self.assets = tempfile.TemporaryDirectory()
        self.addCleanup(self.assets.cleanup)
        self.app = self.manager._build_app(Path(self.assets.name))

    async def test_invalid_token_types_are_rejected_without_server_errors(self):
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="https://test") as client:
            for token in (None, 42, True, ["secret"], {"secret": 1}, "wrong", "\ud800"):
                response = await client.post(
                    "/handoff/handoff/claim", content=json.dumps({"token": token}),
                    headers={"content-type": "application/json"},
                )
                self.assertEqual(response.status_code, 403)
            response = await client.post("/handoff/handoff/claim", json={"token": "secret"})
            self.assertEqual(response.status_code, 200)

    async def test_expired_and_completed_tokens_are_revoked(self):
        self.assertTrue(self.manager._authorized("secret", "handoff"))
        self.manager._handoff.expires_at = time.time() - 1
        self.assertFalse(self.manager._authorized("secret", "handoff"))
        self.manager._handoff.expires_at = time.time() + 600
        self.manager._handoff.status = "completed"
        self.assertFalse(self.manager._authorized("secret", "handoff"))

    async def test_starting_takeover_blocks_agent_controls(self):
        self.manager._handoff.status = "starting"
        with self.assertRaisesRegex(RuntimeError, "paused"):
            self.manager.assert_agent_control()

    async def test_cancelled_start_tears_down_runtime(self):
        self.manager._handoff = None
        with patch.object(self.manager, "_check_requirements", return_value=Path(self.assets.name)):
            with patch.object(self.manager, "_start_x11vnc", side_effect=asyncio.CancelledError):
                with patch.object(self.manager, "_teardown_runtime", new_callable=AsyncMock) as teardown:
                    with self.assertRaises(asyncio.CancelledError):
                        await self.manager.start("s1")
                    teardown.assert_awaited_once()
        self.assertEqual(self.manager._handoff.status, "failed")

    async def test_completed_handoff_clears_refs_for_all_tabs(self):
        for sid in ("s1", "s2"):
            refs = RefStore()
            refs.add("/button")
            self.state.sessions[sid] = {"refs": refs}
        with patch.object(self.manager, "_teardown_runtime", new_callable=AsyncMock):
            await self.manager.complete("handoff")
        self.assertTrue(all(s["refs"].count == 0 for s in self.state.sessions.values()))

    async def test_only_one_viewer_can_connect_during_accept(self):
        endpoint = next(route.endpoint for route in self.app.routes
                        if getattr(route, "path", "").endswith("/ws"))
        accepted = asyncio.Event()
        hold = asyncio.Event()

        async def accept(**kwargs):
            accepted.set()
            await hold.wait()

        def socket():
            return SimpleNamespace(path_params={"handoff_id": "handoff"},
                                   cookies={"stealth_handoff": "secret"}, scope={},
                                   accept=AsyncMock(side_effect=accept), close=AsyncMock())

        self.manager._vnc_port = 12345
        first, second = socket(), socket()
        task = asyncio.create_task(endpoint(first))
        try:
            await asyncio.wait_for(accepted.wait(), timeout=1)
            await endpoint(second)
            second.close.assert_awaited_once_with(code=4409)
            second.accept.assert_not_awaited()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.manager._handoff.viewer_connections, 0)

    async def test_websocket_disconnect_cancels_pending_vnc_reader(self):
        endpoint = next(route.endpoint for route in self.app.routes
                        if getattr(route, "path", "").endswith("/ws"))
        self.manager._vnc_port = 12345
        cancelled = asyncio.Event()
        reading = asyncio.Event()

        async def read(*args):
            reading.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def receive():
            await reading.wait()
            return {"type": "websocket.disconnect"}

        reader = SimpleNamespace(read=read)
        writer = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())
        socket = SimpleNamespace(path_params={"handoff_id": "handoff"},
                                 cookies={"stealth_handoff": "secret"}, scope={},
                                 accept=AsyncMock(), close=AsyncMock(), receive=receive)
        with patch("human_takeover.asyncio.open_connection", return_value=(reader, writer)):
            await asyncio.wait_for(endpoint(socket), timeout=1)
        self.assertTrue(cancelled.is_set())
        writer.close.assert_called_once()
        self.assertEqual(self.manager._handoff.viewer_connections, 0)


class ToolValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_limits_are_rejected_before_browser_access(self):
        for operation in (
            mcp_server.get_links(limit=0),
            mcp_server.get_page_content(max_length=-1),
            mcp_server.scroll("sideways"),
            mcp_server.scroll("up", percent=-1),
            mcp_server.wait(-1),
        ):
            with self.assertRaises(ValueError):
                await operation

    async def test_unknown_keyboard_method_does_not_type(self):
        page = SimpleNamespace(keyboard=SimpleNamespace(type=AsyncMock(), press=AsyncMock()))
        with patch.object(mcp_server._state, "resolve", return_value=(page, RefStore(), "s1")):
            with self.assertRaises(ValueError):
                await mcp_server.keys("typo", "secret")
        page.keyboard.type.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
