"""
Stealth browser MCP server — expose CloakBrowser tools over MCP.

Usage:
    uv run python mcp_server.py              # stdio (for Claude Desktop / agent integration)

Concurrency model — SESSIONS:
    All pages live in ONE persistent browser context (shared cookies/login). Each
    "tab" is a SESSION = its own page + its own element-ref store, addressed by a
    session id ("s1", "s2", ...). Every tool takes an optional `session` arg; pass a
    session id so concurrent agents each drive their OWN page and never clobber a
    shared active-tab pointer. Omit `session` to use the default session (single-agent
    use, unchanged behaviour).
"""

from __future__ import annotations

import argparse
import base64
import asyncio
import contextlib
import json
import inspect
import os
from typing import Any, Literal
from pathlib import Path

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP, Image
from mcp.types import CallToolResult, TextContent
from playwright.async_api import Error as PlaywrightError
from file_transfer import MAX_FILE_BYTES, decode_file, read_file, validate_filename, write_file

from browser_utils import RefStore, take_snapshot, wrap_page_content
from human_takeover import HumanTakeoverManager

load_dotenv()

_MAX_BROWSER_EVENTS = 1_000
_LOCAL_STDIO = False


class BrowserState:
    """One persistent browser context holding many independent SESSIONS.

    sessions: id -> {"page": Page, "refs": RefStore}. Per-session state is what makes
    concurrent multi-agent use safe — no shared active-tab pointer.
    """

    def __init__(self) -> None:
        self.context: Any | None = None
        self.sessions: dict[str, dict] = {}
        self._default: str | None = None
        self._counter: int = 0
        self._xvfb_proc: Any | None = None
        self._prev_display: str | None = None
        self._display: str | None = None
        self._headed: bool = False
        self._lifecycle_lock = asyncio.Lock()

    @property
    def is_open(self) -> bool:
        return self.context is not None

    @property
    def display(self) -> str | None:
        return self._display

    @property
    def headed(self) -> bool:
        return self._headed

    async def _start_xvfb(self) -> str:
        """Start an Xvfb virtual display, set $DISPLAY, and return the display id."""
        import shutil
        import subprocess

        if shutil.which("Xvfb") is None:
            raise RuntimeError(
                "Xvfb is not installed. Install it (e.g. `apt-get install -y xvfb`) "
                "or call open_browser without use_xvfb."
            )
        disp = next(
            (
                n
                for n in range(99, 110)
                if not os.path.exists(f"/tmp/.X{n}-lock")
                and not os.path.exists(f"/tmp/.X11-unix/X{n}")
            ),
            None,
        )
        if disp is None:
            raise RuntimeError("No free X display number available (:99–:109).")

        proc = subprocess.Popen(
            ["Xvfb", f":{disp}", "-screen", "0", "1280x720x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._xvfb_proc = proc
        self._prev_display = os.environ.get("DISPLAY")
        sock = f"/tmp/.X11-unix/X{disp}"
        for _ in range(100):  # wait up to ~10s for Xvfb to be ready
            if proc.poll() is not None:
                raise RuntimeError("Xvfb exited during startup.")
            if os.path.exists(sock):
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("Xvfb did not become ready in time.")

        os.environ["DISPLAY"] = f":{disp}"
        return f":{disp}"

    async def _stop_xvfb(self) -> None:
        """Terminate Xvfb (if running) and restore the prior $DISPLAY."""
        if self._xvfb_proc is None:
            return
        proc = self._xvfb_proc
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.to_thread(proc.wait, timeout=5)
        except Exception:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await asyncio.to_thread(proc.wait)
        self._xvfb_proc = None
        if self._prev_display is None:
            os.environ.pop("DISPLAY", None)
        else:
            os.environ["DISPLAY"] = self._prev_display
        self._prev_display = None

    def _register(self, page: Any) -> str:
        """Track a page as a new session; return its id."""
        for sid, session in self.sessions.items():
            if session["page"] is page:
                return sid
        self._counter += 1
        sid = f"s{self._counter}"
        session = {
            "page": page,
            "refs": RefStore(),
            "network_requests": [],
            "console_logs": [],
        }
        self.sessions[sid] = session
        page.on("close", lambda _page=None: self._forget_session(sid))

        def clear_navigation_refs(frame: Any) -> None:
            if frame == page.main_frame:
                session["refs"].clear()

        page.on("framenavigated", clear_navigation_refs)

        def record_request(request: Any) -> None:
            events = session["network_requests"]
            events.append(
                {
                    "method": request.method,
                    "url": request.url,
                    "resource_type": request.resource_type,
                    "is_navigation_request": request.is_navigation_request(),
                }
            )
            if len(events) > _MAX_BROWSER_EVENTS:
                del events[:-_MAX_BROWSER_EVENTS]

        def record_console(message: Any) -> None:
            events = session["console_logs"]
            location = message.location or {}
            events.append(
                {
                    "type": message.type,
                    "text": message.text,
                    "location": {
                        "url": location.get("url", ""),
                        "line_number": location.get("lineNumber", 0),
                        "column_number": location.get("columnNumber", 0),
                    },
                }
            )
            if len(events) > _MAX_BROWSER_EVENTS:
                del events[:-_MAX_BROWSER_EVENTS]

        page.on("request", record_request)
        page.on("console", record_console)
        return sid

    def _forget_session(self, sid: str) -> None:
        self.sessions.pop(sid, None)
        if self._default == sid:
            self._default = next(iter(self.sessions), None)

    def _adopt_orphans(self) -> list[str]:
        """Register any context pages not yet tracked (e.g. popups). Returns new ids."""
        if not self.context:
            return []
        known = {s["page"] for s in self.sessions.values()}
        new = []
        for p in self.context.pages:
            if p not in known:
                new.append(self._register(p))
        return new

    async def open(
        self,
        headed: bool = False,
        use_xvfb: bool = False,
        enable_human_takeover: bool = False,
    ) -> str:
        async with self._lifecycle_lock:
            return await self._open(headed, use_xvfb, enable_human_takeover)

    async def _open(
        self, headed: bool, use_xvfb: bool, enable_human_takeover: bool
    ) -> str:
        if self.is_open:
            return (f"Browser already open ({len(self.sessions)} session(s)). "
                    f"Use new_tab for an isolated session.")
        from cloakbrowser import (
            get_default_stealth_args,
            launch_persistent_context_async,
        )

        if enable_human_takeover:
            headed = True
            # Use an existing X display when one is available; otherwise create one.
            use_xvfb = use_xvfb or not bool(os.environ.get("DISPLAY"))

        profile_dir = os.environ.get(
            "STEALTH_BROWSER_PROFILE", os.path.expanduser("~/stealth-browser")
        )
        os.makedirs(profile_dir, exist_ok=True)

        xvfb_disp: str | None = None
        try:
            if headed and use_xvfb:
                xvfb_disp = await self._start_xvfb()

            # CloakBrowser currently bundles --no-sandbox with its fingerprint
            # flags. Keep the fingerprinting behavior, but let Playwright launch
            # Chromium with its sandbox enabled instead.
            stealth_args = [
                arg
                for arg in get_default_stealth_args()
                if arg.split("=", 1)[0] != "--no-sandbox"
            ]
            self.context = await launch_persistent_context_async(
                profile_dir,
                headless=not headed,
                viewport={"width": 1280, "height": 720},
                args=stealth_args,
                stealth_args=False,
                chromium_sandbox=True,
            )
            self._headed = headed
            self._display = xvfb_disp or (os.environ.get("DISPLAY") if headed else None)
            page = self.context.pages[0] if self.context.pages else await self.context.new_page()
            await page.goto("about:blank")
            self._default = self._register(page)
        except BaseException:
            with contextlib.suppress(Exception):
                await self._close()
            raise
        mode = "headed" if headed else "headless"
        extra = f", xvfb={xvfb_disp}" if xvfb_disp else ""
        return f"Browser opened ({mode}, profile={profile_dir}{extra}). Default session: {self._default}."

    async def open_session(self, url: str = "about:blank") -> str:
        if not self.is_open:
            raise RuntimeError("Browser is not open. Call open_browser first.")
        page = await self.context.new_page()
        sid = self._register(page)
        try:
            await page.goto(url or "about:blank", wait_until="domcontentloaded")
        except BaseException:
            self._forget_session(sid)
            with contextlib.suppress(Exception):
                await page.close()
            raise
        if self._default is None:
            self._default = sid
        return sid

    async def close_session(self, sid: str) -> str:
        s = self.sessions.get(sid)
        if not s:
            return f"No such session '{sid}'."
        await s["page"].close()
        self._forget_session(sid)
        return f"Closed session {sid}. Remaining: {', '.join(self.sessions) or '(none)'}."

    def resolve(self, session: str | None = None):
        """Return (page, refs, sid) for a session id, or the default session."""
        if not self.is_open:
            raise RuntimeError("Browser is not open. Call open_browser first.")
        sid = session or self._default
        s = self.sessions.get(sid)
        if not s:
            raise RuntimeError(
                f"No such session '{sid}'. Open one with new_tab; see list_tabs."
            )
        return s["page"], s["refs"], sid

    def list_sessions(self) -> list[dict]:
        return [
            {"session": sid, "url": s["page"].url, "default": sid == self._default}
            for sid, s in self.sessions.items()
        ]

    async def close(self) -> str:
        async with self._lifecycle_lock:
            return await self._close()

    async def _close(self) -> str:
        try:
            if self.context is not None:
                await self.context.close()
        finally:
            self.context = None
            self.sessions = {}
            self._default = None
            self._display = None
            self._headed = False
            await self._stop_xvfb()
        return "Browser closed."


_state = BrowserState()
_takeover = HumanTakeoverManager(_state)


@contextlib.asynccontextmanager
async def _server_lifespan(_server):
    try:
        yield
    finally:
        try:
            await _takeover.shutdown()
        finally:
            await _state.close()


def file_transport_options():
    # MCP 1.27 (the locked version) has no configurable body cap; newer
    # versions default to 4 MiB, below a 10 MB base64 file.
    options = {"json_response": True}
    if "max_request_body_size" in inspect.signature(FastMCP).parameters:
        options["max_request_body_size"] = 15_000_000
    return options


mcp = FastMCP(
    "stealth-browser",
    **file_transport_options(),
    host=os.environ.get("STEALTH_MCP_HOST", "127.0.0.1"),
    port=int(os.environ.get("STEALTH_MCP_PORT", "8000")),
)


# ---------------------------------------------------------------------------
# Browser lifecycle
# ---------------------------------------------------------------------------

@mcp.tool()
async def open_browser(
    headed: bool = False,
    use_xvfb: bool = False,
    enable_human_takeover: bool = False,
) -> str:
    """Launch the stealth browser (idempotent — the first caller opens it; others reuse it).
    Then call new_tab to get your OWN session id for concurrent-safe use.

    Set enable_human_takeover=true BEFORE navigating if a CAPTCHA handoff may be
    needed. It forces headed mode and automatically starts Xvfb when no DISPLAY exists.
    The host also needs x11vnc, noVNC assets, and cloudflared installed."""
    return await _state.open(
        headed=headed,
        use_xvfb=use_xvfb,
        enable_human_takeover=enable_human_takeover,
    )


@mcp.tool()
async def close_browser() -> str:
    """Close the browser and ALL sessions. Call when the whole swarm is done with the browser."""
    _takeover.assert_agent_control()
    try:
        await _takeover.shutdown()
    finally:
        result = await _state.close()
    return result


# ---------------------------------------------------------------------------
# Human takeover
# ---------------------------------------------------------------------------

@mcp.tool()
async def request_human_takeover(
    session: str | None = None, ttl_seconds: int = 600
) -> str:
    """Pause browser-changing agent tools and create a temporary authenticated noVNC
    viewer through a Cloudflare Quick Tunnel. Use when a human must solve a CAPTCHA or
    other challenge. The browser must have been opened with enable_human_takeover=true.
    Return viewer_url to the user; they should click Done when finished. The link expires
    after ttl_seconds (clamped to 60–3600 seconds). Quick Tunnels are for development."""
    _page, _refs, sid = _state.resolve(session)
    result = await _takeover.start(sid, ttl_seconds)
    return json.dumps(result, indent=2)


@mcp.tool()
async def human_takeover_status(handoff_id: str | None = None) -> str:
    """Get the current human takeover state: waiting, connected, completed, cancelled,
    expired, or failed. Omit handoff_id to inspect the current/latest takeover."""
    return json.dumps(_takeover.status(handoff_id), indent=2)


@mcp.tool()
async def complete_human_takeover(handoff_id: str) -> str:
    """Mark a human takeover complete and return browser control to the agent. Normally
    the user does this with the viewer's Done button; use this after they confirm manually."""
    return json.dumps(await _takeover.complete(handoff_id), indent=2)


@mcp.tool()
async def cancel_human_takeover(handoff_id: str | None = None) -> str:
    """Cancel the current human takeover, revoke its public URL, and resume agent control."""
    return json.dumps(await _takeover.cancel(handoff_id), indent=2)


# ---------------------------------------------------------------------------
# Tabs / sessions (concurrency)
# ---------------------------------------------------------------------------

@mcp.tool()
async def new_tab(url: str = "about:blank") -> str:
    """Open a NEW isolated tab/session and return its session id. Pass that id as the
    `session` arg to every other tool so concurrent agents never share a page. Each
    session has its own page + element refs; all sessions share one browser (cookies/login)."""
    _takeover.assert_agent_control()
    sid = await _state.open_session(url)
    page, _refs, _ = _state.resolve(sid)
    title = await page.title()
    return f'Opened session {sid}: {title or url}. Pass session="{sid}" to other tools.'


@mcp.tool()
async def list_tabs() -> str:
    """List open tabs/sessions (id, url, which is default). Also adopts any popups."""
    _state._adopt_orphans()
    return json.dumps(_state.list_sessions(), indent=2)


@mcp.tool()
async def close_tab(session: str) -> str:
    """Close a tab/session by its id (e.g. "s2")."""
    _takeover.assert_agent_control()
    return await _state.close_session(session)


@mcp.tool()
async def switch_tab(session: str) -> str:
    """Back-compat convenience: make `session` the DEFAULT, so later tool calls that omit
    `session` act on this tab. In a concurrent swarm prefer passing `session=` explicitly
    rather than relying on the default (which any agent can change)."""
    _takeover.assert_agent_control()
    page, refs, sid = _state.resolve(session)  # validates it exists
    _state._default = sid
    title = await page.title()
    return f"Default session is now {sid}: {title} ({page.url})"


@mcp.tool()
async def dump_cookies(path: str, domain: str = "") -> str:
    """Export the browser's current cookies (decrypted, from the live context) to a file in
    Netscape cookie-file format (local stdio only) — the format yt-dlp / curl / requests want. Use this after
    logging into a site so other tools can reuse the session. `domain` optionally filters to
    cookies whose domain contains that substring (e.g. "instagram"). Returns a summary."""
    if not _LOCAL_STDIO:
        raise ValueError("Cookie export writes sensitive credentials and is available only in local stdio mode.")
    if not _state.context:
        return "Browser not open. open_browser, log in, then dump_cookies."
    cookies = await _state.context.cookies()
    if domain:
        cookies = [c for c in cookies if domain.lower() in (c.get("domain", "").lower())]
    lines = ["# Netscape HTTP Cookie File",
             "# Generated by stealth-browser dump_cookies", ""]
    for c in cookies:
        dom = c.get("domain", "")
        include_sub = "TRUE" if dom.startswith(".") else "FALSE"
        cpath = c.get("path", "/") or "/"
        secure = "TRUE" if c.get("secure") else "FALSE"
        exp = c.get("expires", 0)
        exp = 0 if (exp is None or exp < 0) else int(exp)
        name = c.get("name", "")
        val = c.get("value", "")
        lines.append(f"{dom}\t{include_sub}\t{cpath}\t{secure}\t{exp}\t{name}\t{val}")
    path = os.path.expanduser(path)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    names = ", ".join(sorted({c.get("name", "") for c in cookies})[:12])
    return f"Wrote {len(cookies)} cookies to {path}" + (f" (domain~{domain})" if domain else "") + f". Names: {names}"


@mcp.tool()
async def get_links(session: str | None = None, contains: str = "", limit: int = 200) -> str:
    """Return all hyperlink hrefs (+ short visible text) on the current page as JSON — reads
    the actual <a href> values, which `snapshot` does NOT expose. Use to harvest reel/post URLs
    from a profile, hashtag, explore, search, or feed page where media show only as thumbnails.
    `contains` filters to hrefs containing a substring (e.g. "/reel/" or "/p/"). Results are
    deduped. Infinite-scroll pages load lazily — call `scroll` a few times, then get_links again
    and union the results to collect more."""
    if limit < 1:
        raise ValueError("limit must be at least 1")
    page, _refs, _sid = _state.resolve(session)
    links = await page.evaluate(
        "() => Array.from(document.querySelectorAll('a[href]'))"
        ".map(a => ({href: a.href, text: (a.innerText||a.getAttribute('aria-label')||'').trim().slice(0,80)}))"
    )
    if contains:
        links = [l for l in links if contains in (l.get("href") or "")]
    seen, out = set(), []
    for l in links:
        h = l.get("href")
        if not h or h in seen:
            continue
        seen.add(h)
        out.append(l)
        if len(out) >= limit:
            break
    return json.dumps({"count": len(out), "links": out}, indent=2)


@mcp.tool()
async def get_network_requests(
    session: str | None = None, clear: bool = False
) -> str:
    """Return network requests observed in this tab since it was opened as JSON.
    Each item includes method, URL, resource type, and whether it was a navigation.
    History is capped at the latest 1,000 requests. Set clear=true to return the
    current history and then clear it."""
    _page, _refs, sid = _state.resolve(session)
    events = _state.sessions[sid]["network_requests"]
    result = {"session": sid, "count": len(events), "requests": list(events)}
    if clear:
        events.clear()
    return json.dumps(result, indent=2)


@mcp.tool()
async def get_console_logs(session: str | None = None, clear: bool = False) -> str:
    """Return browser console messages observed in this tab since it was opened as JSON.
    Each item includes console type, text, and source location. History is capped at
    the latest 1,000 messages. Set clear=true to return the current history and then
    clear it."""
    _page, _refs, sid = _state.resolve(session)
    events = _state.sessions[sid]["console_logs"]
    result = {"session": sid, "count": len(events), "logs": list(events)}
    if clear:
        events.clear()
    return json.dumps(result, indent=2)


@mcp.tool()
async def run_javascript(script: str, session: str | None = None) -> str:
    """Run JavaScript in a tab and return its JSON result.

    Disabled by default. Set STEALTH_ALLOW_JAVASCRIPT=true in the MCP server's
    environment before starting it to enable this tool. The script may be an
    expression or a function accepted by Playwright's page.evaluate().
    """
    if os.environ.get("STEALTH_ALLOW_JAVASCRIPT", "").strip().lower() != "true":
        raise RuntimeError(
            "JavaScript execution is disabled. Restart the MCP server with "
            "STEALTH_ALLOW_JAVASCRIPT=true to enable it."
        )
    _takeover.assert_agent_control()
    page, _refs, sid = _state.resolve(session)
    result = await page.evaluate(script)
    return json.dumps({"session": sid, "result": result}, indent=2, default=str)


# ---------------------------------------------------------------------------
# Snapshot & content
# ---------------------------------------------------------------------------

@mcp.tool()
async def snapshot(session: str | None = None) -> str:
    """Compact accessibility snapshot with short refs (@e1, @e2...) for interactive
    elements — your PRIMARY tool for understanding a page (cheaper than a screenshot).
    Refs are scoped to this session and invalidated after the page changes; re-snapshot
    for fresh ones. Pass `session` to target your own tab."""
    page, refs, sid = _state.resolve(session)
    tree = await take_snapshot(page, refs)
    header = f"Session {sid} | Page: {page.url} | {refs.count} interactive refs"
    return f"{header}\n\n{wrap_page_content(tree)}"


@mcp.tool()
async def get_text(ref: str, session: str | None = None) -> str:
    """Get the text content of an element by ref (@e1) or CSS/XPath selector."""
    page, refs, _ = _state.resolve(session)
    selector = refs.resolve(ref)
    loc = page.locator(selector).first
    text = await loc.text_content(timeout=5000)
    return wrap_page_content((text or "").strip() or "(empty)")


@mcp.tool()
async def get_page_content(
    selector: str | None = None,
    max_length: int = 10000,
    session: str | None = None,
) -> str:
    """Extract readable text from the page or a section. Use for articles, posts, docs,
    search results, filings. Optionally scope to a CSS selector."""
    if max_length < 1:
        raise ValueError("max_length must be at least 1")
    page, refs, _ = _state.resolve(session)
    if selector:
        text = await page.locator(refs.resolve(selector)).first.inner_text(timeout=5000)
    else:
        text = await page.inner_text("body", timeout=5000)
    text = text.strip()
    if len(text) > max_length:
        text = text[:max_length] + "\n\n... (truncated)"
    return wrap_page_content(text or "(no text content)")


# ---------------------------------------------------------------------------
# DOM interaction (ref-based)
# ---------------------------------------------------------------------------

@mcp.tool()
async def click(ref: str, session: str | None = None) -> str:
    """Click an element by ref (@e1) or selector. Use snapshot first to get refs."""
    _takeover.assert_agent_control()
    page, refs, _ = _state.resolve(session)
    selector = refs.resolve(ref)
    await page.locator(selector).first.click(timeout=5000)
    await asyncio.sleep(0.3)
    popups = _state._adopt_orphans()
    msg = f"Clicked {ref}"
    if popups:
        msg += f" (popup opened as session {', '.join(popups)})"
    return msg


@mcp.tool()
async def fill(ref: str, value: str, session: str | None = None) -> str:
    """Clear an input and type new text. Use ref (@e3) or selector."""
    _takeover.assert_agent_control()
    page, refs, _ = _state.resolve(session)
    selector = refs.resolve(ref)
    await page.locator(selector).first.fill(value, timeout=5000)
    return f"Filled {ref} with: {value}"


@mcp.tool()
async def upload_file(ref: str, path: str | None = None, session: str | None = None,
                      filename: str | None = None, content_type: str | None = None,
                      data_base64: str | None = None) -> str:
    """Select a file input by ref or selector. In local stdio mode supply path.
    Across HTTP use the agent-side remote client (path is resolved there), or
    supply filename, content_type and data_base64 directly from a trusted client.
    The HTTP server never reads agent-supplied filesystem paths. Max 10 MB.
    """
    _takeover.assert_agent_control()
    if path is not None:
        if not _LOCAL_STDIO:
            raise ValueError("Use remote_client.py to upload a file from the agent's filesystem.")
        if any(value is not None for value in (filename, content_type, data_base64)):
            raise ValueError("Supply either path or file bytes, not both")
        payload = read_file(Path(path).expanduser())
        filename, content_type, data_base64 = (payload[key] for key in ("filename", "content_type", "data_base64"))
    if filename is None or content_type is None or data_base64 is None:
        raise ValueError("Supply filename, content_type and data_base64")
    validate_filename(filename)
    if not content_type or len(content_type) > 255 or any(ord(c) < 32 for c in content_type):
        raise ValueError("Invalid content type")
    data = decode_file(data_base64)
    page, refs, _ = _state.resolve(session)
    await page.locator(refs.resolve(ref)).first.set_input_files(
        {"name": filename, "mimeType": content_type, "buffer": data}, timeout=15000)
    return f"Selected {json.dumps(filename)} ({len(data)} bytes) for {ref}. Inspect the page to verify acceptance."


@mcp.tool(structured_output=False)
async def download_file(ref: str, session: str | None = None, path: str | None = None) -> CallToolResult:
    """Click one download control and capture its file (up to 10 MB).
    In local stdio, pass the destination path. HTTP clients receive bytes in
    result metadata; remote_client.py writes them to the agent's destination.
    Do not click the same control separately.
    """
    _takeover.assert_agent_control()
    if path is not None and not _LOCAL_STDIO:
        raise ValueError("Use remote_client.py to save the file on the agent's filesystem.")
    if path is None and _LOCAL_STDIO:
        raise ValueError("Provide a local destination path.")
    destination = Path(path).expanduser() if path is not None else None
    if destination is not None and (destination.exists() or not destination.parent.is_dir()):
        raise ValueError("Choose a new destination in an existing directory")
    page, refs, _ = _state.resolve(session)
    started = asyncio.get_running_loop().create_future()

    def capture(download):
        if not started.done():
            started.set_result(download)

    page.on("download", capture)
    finished = False
    try:
        async with asyncio.timeout(60):
            await page.locator(refs.resolve(ref)).first.click(timeout=15000)
            download = await asyncio.wait_for(asyncio.shield(started), timeout=15)
            artifact = await download.path()
            finished = True
            with artifact.open("rb") as source:
                data = source.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise ValueError("File exceeds the 10 MB limit")
        filename = validate_filename(download.suggested_filename)
        if destination is not None:
            write_file(destination, data)
            return CallToolResult(content=[TextContent(type="text", text=f"Saved {destination} ({len(data)} bytes).")])
        return CallToolResult(content=[TextContent(type="text", text=f"Captured {filename} ({len(data)} bytes).")],
                              _meta={"download": {"filename": filename, "data_base64": base64.b64encode(data).decode("ascii")}})
    except (OSError, PlaywrightError, TimeoutError, ValueError) as error:
        message = str(error) if isinstance(error, ValueError) else "Download failed or did not start; inspect the page before retrying."
        return CallToolResult(content=[TextContent(type="text", text=message)], isError=True)
    finally:
        page.remove_listener("download", capture)
        if not started.done():
            started.cancel()
        else:
            with contextlib.suppress(OSError, PlaywrightError, TimeoutError):
                async with asyncio.timeout(3):
                    download = started.result()
                    if not finished:
                        await download.cancel()
                    await download.delete()


@mcp.tool()
async def select(ref: str, value: str, session: str | None = None) -> str:
    """Select an option from a dropdown by ref or selector."""
    _takeover.assert_agent_control()
    page, refs, _ = _state.resolve(session)
    selector = refs.resolve(ref)
    loc = page.locator(selector).first
    try:
        await loc.select_option(value=value, timeout=5000)
    except Exception:
        await loc.select_option(label=value, timeout=5000)
    return f"Selected '{value}' in {ref}"


@mcp.tool()
async def check(ref: str, checked: bool = True, session: str | None = None) -> str:
    """Check or uncheck a checkbox/radio by ref or selector."""
    _takeover.assert_agent_control()
    page, refs, _ = _state.resolve(session)
    selector = refs.resolve(ref)
    loc = page.locator(selector).first
    await loc.set_checked(checked, timeout=5000)
    return f"{'Checked' if checked else 'Unchecked'} {ref}"


# ---------------------------------------------------------------------------
# Vision tools (coordinates — fallback)
# ---------------------------------------------------------------------------

@mcp.tool()
async def screenshot(session: str | None = None) -> Image:
    """Take a screenshot. Use ONLY when you need visual info — CAPTCHAs, canvas, bot
    challenges, visual layout. Prefer snapshot for normal pages."""
    page, refs, _ = _state.resolve(session)
    png_bytes = await page.screenshot(full_page=False)
    return Image(data=png_bytes, format="png")


@mcp.tool()
async def click_xy(x: int, y: int, description: str = "", session: str | None = None) -> Image:
    """Click at pixel coordinates. For CAPTCHAs, canvas, bot-protected elements. Take a
    screenshot first to find coordinates. Returns a follow-up screenshot."""
    _takeover.assert_agent_control()
    page, refs, _ = _state.resolve(session)
    await page.mouse.click(x, y)
    await asyncio.sleep(0.5)
    _state._adopt_orphans()
    png_bytes = await page.screenshot(full_page=False)
    return Image(data=png_bytes, format="png")


@mcp.tool()
async def type_xy(x: int, y: int, text: str, clear_first: bool = True, session: str | None = None) -> Image:
    """Click at coordinates then type. For non-standard inputs. Returns a follow-up screenshot."""
    _takeover.assert_agent_control()
    page, refs, _ = _state.resolve(session)
    await page.mouse.click(x, y)
    await asyncio.sleep(0.15)
    if clear_first:
        await page.keyboard.press("Control+a")
        await asyncio.sleep(0.05)
    await page.keyboard.type(text, delay=50)
    await asyncio.sleep(0.3)
    png_bytes = await page.screenshot(full_page=False)
    return Image(data=png_bytes, format="png")


# ---------------------------------------------------------------------------
# Navigation
# ---------------------------------------------------------------------------

@mcp.tool()
async def goto(url: str, session: str | None = None) -> str:
    """Navigate this session's tab to a URL."""
    _takeover.assert_agent_control()
    page, refs, sid = _state.resolve(session)
    await page.goto(url, wait_until="domcontentloaded")
    title = await page.title()
    return f"[{sid}] Navigated to {url} — {title}"


@mcp.tool()
async def navback(session: str | None = None) -> str:
    """Navigate back (browser back button)."""
    _takeover.assert_agent_control()
    page, refs, sid = _state.resolve(session)
    await page.go_back(wait_until="domcontentloaded")
    return f"[{sid}] Back — {page.url}"


# ---------------------------------------------------------------------------
# Keyboard / scroll / wait
# ---------------------------------------------------------------------------

@mcp.tool()
async def keys(method: Literal["press", "type"], value: str, session: str | None = None) -> str:
    """Keyboard input. method='press' for Enter, Tab, Escape, Backspace, ArrowDown,
    Control+a. method='type' to type text into the focused element."""
    _takeover.assert_agent_control()
    page, refs, _ = _state.resolve(session)
    if method == "press":
        await page.keyboard.press(value)
    elif method == "type":
        await page.keyboard.type(value, delay=80)
    else:
        raise ValueError("method must be 'press' or 'type'")
    return f"Key {method}: {value}"


@mcp.tool()
async def scroll(direction: Literal["up", "down"], percent: int = 80, session: str | None = None) -> str:
    """Scroll up or down by percentage of viewport."""
    if direction not in {"up", "down"} or percent < 0:
        raise ValueError("direction must be 'up' or 'down' and percent must be nonnegative")
    _takeover.assert_agent_control()
    page, refs, _ = _state.resolve(session)
    viewport = page.viewport_size or {"height": 720}
    delta = int(viewport["height"] * percent / 100)
    if direction == "up":
        delta = -delta
    await page.mouse.wheel(0, delta)
    await asyncio.sleep(0.3)
    return f"Scrolled {direction} {percent}%"


@mcp.tool()
async def wait(time_ms: int = 2000) -> str:
    """Wait milliseconds. Use after actions that trigger loading."""
    if time_ms < 0:
        raise ValueError("time_ms must be nonnegative")
    await asyncio.sleep(time_ms / 1000)
    return f"Waited {time_ms}ms"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def _run_server(transport: str) -> None:
    global _LOCAL_STDIO
    _LOCAL_STDIO = transport == "stdio"
    # FastMCP's own lifespan runs per client. The browser belongs to the process.
    async with _server_lifespan(mcp):
        run = {
            "stdio": mcp.run_stdio_async,
            "sse": mcp.run_sse_async,
            "streamable-http": mcp.run_streamable_http_async,
        }[transport]
        await run()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transport", choices=("stdio", "sse", "streamable-http"), default="stdio")
    asyncio.run(_run_server(parser.parse_args().transport))
