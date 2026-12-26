"""Human browser takeover through noVNC and a Cloudflare Quick Tunnel.

Only the authenticated HTTP/WebSocket gateway is exposed. Raw VNC remains bound
to loopback. The capability secret is carried in the URL fragment, so it is not
included in the initial HTTP request, server logs, or Referer headers.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


TERMINAL_STATES = frozenset({"completed", "cancelled", "expired", "failed"})
ACTIVE_STATES = frozenset({"starting", "waiting", "connected"})
_TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


@dataclass
class HumanHandoff:
    id: str
    session: str
    token_hash: bytes
    vnc_password: str
    created_at: float
    expires_at: float
    status: str = "starting"
    public_url: str | None = None
    connected_at: float | None = None
    completed_at: float | None = None
    viewer_connections: int = 0
    error: str | None = None

    def public_dict(self) -> dict[str, Any]:
        return {
            "handoff_id": self.id,
            "session": self.session,
            "status": self.status,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "connected_at": self.connected_at,
            "completed_at": self.completed_at,
            "viewer_connected": self.viewer_connections > 0,
            "public_url": self.public_url,
            "error": self.error,
        }


class _EmbeddedUvicornServer:
    """Create an embedded server without taking over process signal handlers."""

    @staticmethod
    def create(app: Any, port: int):
        import uvicorn

        class Server(uvicorn.Server):
            @contextlib.contextmanager
            def capture_signals(self):
                yield

        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            access_log=False,
        )
        return Server(config)


class HumanTakeoverManager:
    """Own VNC, the viewer gateway, Cloudflare, and takeover state."""

    def __init__(self, browser_state: Any) -> None:
        self._browser_state = browser_state
        self._handoff: HumanHandoff | None = None
        self._vnc_port: int | None = None
        self._gateway_port: int | None = None
        self._x11vnc_proc: asyncio.subprocess.Process | None = None
        self._cloudflared_proc: asyncio.subprocess.Process | None = None
        self._x11vnc_log_task: asyncio.Task | None = None
        self._cloudflared_log_task: asyncio.Task | None = None
        self._gateway_server: Any | None = None
        self._gateway_task: asyncio.Task | None = None
        self._expiry_task: asyncio.Task | None = None
        self._teardown_task: asyncio.Task | None = None
        self._temp_dir: Path | None = None
        self._lock = asyncio.Lock()
        self._teardown_lock = asyncio.Lock()

    @property
    def active(self) -> bool:
        return bool(self._handoff and self._handoff.status in ACTIVE_STATES)

    def assert_agent_control(self) -> None:
        if self.active:
            assert self._handoff is not None
            raise RuntimeError(
                f"Human takeover {self._handoff.id} is {self._handoff.status}; "
                "browser-changing tools are paused until it is completed or cancelled."
            )

    def _find_novnc_dir(self) -> Path:
        configured = os.environ.get("STEALTH_NOVNC_DIR")
        candidates = [
            Path(configured).expanduser() if configured else None,
            Path("/usr/share/novnc"),
            Path("/usr/local/share/novnc"),
            Path("/opt/noVNC"),
        ]
        for candidate in candidates:
            if candidate and (candidate / "core" / "rfb.js").is_file():
                return candidate
        raise RuntimeError(
            "noVNC assets were not found. Install the 'novnc' OS package or set "
            "STEALTH_NOVNC_DIR to a noVNC checkout containing core/rfb.js."
        )

    def _check_requirements(self) -> Path:
        missing = [name for name in ("x11vnc", "cloudflared") if not shutil.which(name)]
        if missing:
            raise RuntimeError(
                f"Missing takeover executable(s): {', '.join(missing)}. "
                "Install Xvfb, x11vnc, noVNC, and cloudflared."
            )
        display = getattr(self._browser_state, "display", None)
        if not getattr(self._browser_state, "headed", False) or not display:
            raise RuntimeError(
                "This browser was not opened on a visible X display. Close it and call "
                "open_browser(enable_human_takeover=true) before navigating."
            )
        return self._find_novnc_dir()

    @staticmethod
    def _reserve_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    @staticmethod
    def _token_hash(token: str) -> bytes:
        return hashlib.sha256(token.encode()).digest()

    def _authorized(self, supplied: str | None, handoff_id: str) -> bool:
        handoff = self._handoff
        if (
            not handoff
            or handoff.id != handoff_id
            or handoff.status not in {"waiting", "connected"}
            or time.time() >= handoff.expires_at
            or not isinstance(supplied, str)
            or not supplied
            or not supplied.isascii()
        ):
            return False
        return hmac.compare_digest(self._token_hash(supplied), handoff.token_hash)

    async def start(self, session: str, ttl_seconds: int = 600) -> dict[str, Any]:
        async with self._lock:
            if self.active:
                assert self._handoff is not None
                raise RuntimeError(
                    f"Human takeover {self._handoff.id} is already active for "
                    f"session {self._handoff.session}."
                )
            if self._teardown_task and not self._teardown_task.done():
                await self._teardown_task

            novnc_dir = self._check_requirements()
            page, refs, sid = self._browser_state.resolve(session)
            await page.bring_to_front()
            refs.clear()

            ttl_seconds = max(60, min(int(ttl_seconds), 3600))
            handoff_id = secrets.token_urlsafe(18)
            access_token = secrets.token_urlsafe(32)
            # Classic VNC authentication only considers the first eight characters.
            vnc_password = secrets.token_urlsafe(8)[:8]
            now = time.time()
            self._handoff = HumanHandoff(
                id=handoff_id,
                session=sid,
                token_hash=self._token_hash(access_token),
                vnc_password=vnc_password,
                created_at=now,
                expires_at=now + ttl_seconds,
            )

            try:
                await self._start_x11vnc(vnc_password)
                await self._start_gateway(novnc_dir)
                public_url = await self._start_cloudflare()
            except BaseException as exc:
                self._handoff.status = "failed"
                self._handoff.error = str(exc)
                with contextlib.suppress(Exception):
                    await self._teardown_runtime()
                raise

            self._handoff.public_url = public_url
            self._handoff.status = "waiting"
            self._expiry_task = asyncio.create_task(
                self._expire_after(handoff_id, max(0, self._handoff.expires_at - time.time())),
                name=f"human-takeover-expiry-{handoff_id}",
            )
            result = self._handoff.public_dict()
            result["viewer_url"] = (
                f"{public_url}/handoff/{handoff_id}#token={access_token}"
            )
            result["message"] = (
                "Open viewer_url, solve the challenge, then click Done. Agent browser "
                "controls are paused during the takeover."
            )
            return result

    async def _start_x11vnc(self, password: str) -> None:
        display = self._browser_state.display
        self._vnc_port = self._reserve_port()
        self._temp_dir = Path(tempfile.mkdtemp(prefix="stealth-handoff-"))
        os.chmod(self._temp_dir, 0o700)
        password_file = self._temp_dir / "vnc-password"
        password_file.write_text(password + "\n", encoding="utf-8")
        os.chmod(password_file, 0o600)

        self._x11vnc_proc = await asyncio.create_subprocess_exec(
            "x11vnc",
            "-display",
            display,
            "-localhost",
            "-rfbport",
            str(self._vnc_port),
            "-forever",
            "-nevershared",
            "-passwdfile",
            str(password_file),
            "-quiet",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        await self._wait_for_port(self._vnc_port, self._x11vnc_proc, "x11vnc")
        self._x11vnc_log_task = asyncio.create_task(
            self._drain_output(self._x11vnc_proc), name="x11vnc-output"
        )

    async def _start_gateway(self, novnc_dir: Path) -> None:
        self._gateway_port = self._reserve_port()
        self._gateway_server = _EmbeddedUvicornServer.create(
            self._build_app(novnc_dir), self._gateway_port
        )
        self._gateway_task = asyncio.create_task(
            self._gateway_server.serve(), name="human-takeover-gateway"
        )
        for _ in range(100):
            if self._gateway_task.done():
                await self._gateway_task
            if self._gateway_server.started:
                return
            await asyncio.sleep(0.05)
        raise RuntimeError("Viewer gateway did not start within five seconds.")

    async def _start_cloudflare(self) -> str:
        assert self._gateway_port is not None
        self._cloudflared_proc = await asyncio.create_subprocess_exec(
            "cloudflared",
            "tunnel",
            "--config",
            "/dev/null",
            "--no-autoupdate",
            "--loglevel",
            "info",
            "--url",
            f"http://127.0.0.1:{self._gateway_port}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        assert self._cloudflared_proc.stdout is not None
        deadline = asyncio.get_running_loop().time() + 30
        recent: list[str] = []
        while asyncio.get_running_loop().time() < deadline:
            if self._cloudflared_proc.returncode is not None:
                break
            remaining = max(0.1, deadline - asyncio.get_running_loop().time())
            try:
                raw = await asyncio.wait_for(
                    self._cloudflared_proc.stdout.readline(), timeout=remaining
                )
            except TimeoutError:
                break
            if not raw:
                break
            line = raw.decode(errors="replace").strip()
            recent.append(line)
            recent = recent[-12:]
            match = _TUNNEL_URL_RE.search(line)
            if match:
                self._cloudflared_log_task = asyncio.create_task(
                    self._drain_output(self._cloudflared_proc),
                    name="cloudflared-output",
                )
                return match.group(0)
        details = "\n".join(recent[-5:]) or "no output"
        raise RuntimeError(f"Cloudflare Quick Tunnel did not start: {details}")

    async def _wait_for_port(
        self, port: int, proc: asyncio.subprocess.Process, name: str
    ) -> None:
        for _ in range(100):
            if proc.returncode is not None:
                output = await proc.stdout.read() if proc.stdout else b""
                raise RuntimeError(
                    f"{name} exited during startup: "
                    f"{output.decode(errors='replace')[-1000:]}"
                )
            try:
                _reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                await writer.wait_closed()
                return
            except OSError:
                await asyncio.sleep(0.05)
        raise RuntimeError(f"{name} did not listen on 127.0.0.1:{port} in time.")

    @staticmethod
    async def _drain_output(proc: asyncio.subprocess.Process) -> None:
        if not proc.stdout:
            return
        while await proc.stdout.readline():
            pass

    def _build_app(self, novnc_dir: Path):
        from starlette.applications import Starlette
        from starlette.requests import Request
        from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse
        from starlette.routing import Mount, Route, WebSocketRoute
        from starlette.staticfiles import StaticFiles
        from starlette.websockets import WebSocket

        async def viewer(request: Request):
            handoff_id = request.path_params["handoff_id"]
            handoff = self._handoff
            if not handoff or handoff.id != handoff_id:
                return PlainTextResponse("Unknown or expired handoff.", status_code=404)
            if handoff.status in TERMINAL_STATES or time.time() >= handoff.expires_at:
                return HTMLResponse(
                    self._finished_html(handoff.status if handoff.status in TERMINAL_STATES else "expired"),
                    headers=self._security_headers(),
                )
            cookie = request.cookies.get("stealth_handoff")
            if not self._authorized(cookie, handoff_id):
                return HTMLResponse(
                    self._claim_html(handoff_id), headers=self._security_headers()
                )
            if handoff.status not in ACTIVE_STATES:
                return HTMLResponse(
                    self._finished_html(handoff.status),
                    headers=self._security_headers(),
                )
            return HTMLResponse(
                self._viewer_html(handoff), headers=self._security_headers()
            )

        async def claim(request: Request):
            handoff_id = request.path_params["handoff_id"]
            try:
                payload = await request.json()
            except Exception:
                return JSONResponse({"error": "invalid request"}, status_code=400)
            token = payload.get("token") if isinstance(payload, dict) else None
            if not self._authorized(token, handoff_id):
                return JSONResponse({"error": "invalid or expired link"}, status_code=403)
            handoff = self._handoff
            assert handoff is not None
            max_age = max(1, int(handoff.expires_at - time.time()))
            response = JSONResponse({"ok": True})
            response.set_cookie(
                "stealth_handoff",
                token,
                max_age=max_age,
                secure=True,
                httponly=True,
                samesite="strict",
                path=f"/handoff/{handoff_id}",
            )
            response.headers.update(self._security_headers())
            return response

        async def complete(request: Request):
            handoff_id = request.path_params["handoff_id"]
            if not self._authorized(
                request.cookies.get("stealth_handoff"), handoff_id
            ):
                return JSONResponse({"error": "unauthorized"}, status_code=403)
            await self.complete(handoff_id, viewer_initiated=True)
            return JSONResponse({"ok": True, "status": "completed"})

        async def health(_request: Request):
            return PlainTextResponse("ok")

        async def vnc_socket(websocket: WebSocket):
            handoff_id = websocket.path_params["handoff_id"]
            if not self._authorized(
                websocket.cookies.get("stealth_handoff"), handoff_id
            ):
                await websocket.close(code=4403)
                return
            handoff = self._handoff
            if (
                not handoff
                or handoff.status not in ACTIVE_STATES
                or handoff.viewer_connections > 0
                or self._vnc_port is None
            ):
                await websocket.close(code=4409)
                return

            # Reserve the single viewer slot before the first await.
            handoff.viewer_connections += 1
            writer = None
            tasks: set[asyncio.Task] = set()

            async def browser_to_vnc() -> None:
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    data = message.get("bytes")
                    if data is None:
                        raise RuntimeError("Expected binary VNC WebSocket frames.")
                    writer.write(data)
                    await writer.drain()

            async def vnc_to_browser() -> None:
                while True:
                    data = await reader.read(65536)
                    if not data:
                        return
                    await websocket.send_bytes(data)

            try:
                offered_subprotocols = websocket.scope.get("subprotocols", [])
                subprotocol = "binary" if "binary" in offered_subprotocols else None
                await websocket.accept(subprotocol=subprotocol)
                reader, writer = await asyncio.open_connection(
                    "127.0.0.1", self._vnc_port
                )
                if not self._authorized(websocket.cookies.get("stealth_handoff"), handoff_id):
                    return
                handoff.connected_at = handoff.connected_at or time.time()
                handoff.status = "connected"
                tasks = {
                    asyncio.create_task(browser_to_vnc()),
                    asyncio.create_task(vnc_to_browser()),
                }
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            except OSError:
                with contextlib.suppress(Exception):
                    await websocket.close(code=1011)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if writer is not None:
                    writer.close()
                    with contextlib.suppress(Exception):
                        await writer.wait_closed()
                handoff.viewer_connections = max(0, handoff.viewer_connections - 1)
                if handoff.status == "connected":
                    handoff.status = "waiting"
                with contextlib.suppress(Exception):
                    await websocket.close()

        routes = [
            Route("/healthz", health),
            Route("/handoff/{handoff_id}", viewer, methods=["GET"]),
            Route("/handoff/{handoff_id}/claim", claim, methods=["POST"]),
            Route("/handoff/{handoff_id}/complete", complete, methods=["POST"]),
            WebSocketRoute("/handoff/{handoff_id}/ws", vnc_socket),
            Mount("/novnc", app=StaticFiles(directory=str(novnc_dir)), name="novnc"),
        ]
        return Starlette(routes=routes)

    @staticmethod
    def _security_headers() -> dict[str, str]:
        return {
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": (
                "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; connect-src 'self' wss:; "
                "img-src 'self' data:; font-src 'self'"
            ),
        }

    @staticmethod
    def _claim_html(handoff_id: str) -> str:
        hid = json.dumps(handoff_id)
        return f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Browser takeover</title><style>
body{{font:16px system-ui;background:#101318;color:#eef2f7;display:grid;place-items:center;height:100vh;margin:0}}
main{{max-width:34rem;padding:2rem;background:#1a2029;border-radius:12px}} .error{{color:#ff9b9b}}
</style></head><body><main><h1>Opening secure browser</h1><p id="status">Validating the handoff link…</p></main>
<script>
const id={hid}; const params=new URLSearchParams(location.hash.slice(1)); const token=params.get('token');
history.replaceState(null,'',location.pathname);
if(!token){{document.querySelector('#status').className='error';document.querySelector('#status').textContent='This link is missing its access token.';}}
else fetch(`/handoff/${{id}}/claim`,{{method:'POST',headers:{{'content-type':'application/json'}},body:JSON.stringify({{token}})}})
.then(async r=>{{if(!r.ok)throw new Error((await r.json()).error||'Access denied');location.reload();}})
.catch(e=>{{document.querySelector('#status').className='error';document.querySelector('#status').textContent=e.message;}});
</script></body></html>"""

    @staticmethod
    def _viewer_html(handoff: HumanHandoff) -> str:
        hid = json.dumps(handoff.id)
        password = json.dumps(handoff.vnc_password)
        return f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Human browser takeover</title><style>
html,body{{width:100%;height:100%;margin:0;background:#111;color:white;font:14px system-ui;overflow:hidden}}
#bar{{height:48px;display:flex;align-items:center;gap:12px;padding:0 14px;background:#1c222b;box-sizing:border-box}}
#screen{{height:calc(100% - 48px);width:100%}} #status{{flex:1}} button{{background:#28a66a;color:white;border:0;border-radius:7px;padding:9px 18px;font-weight:700;cursor:pointer}}
</style></head><body><div id="bar"><span id="status">Connecting to the browser…</span><button id="done">Done</button></div><div id="screen"></div>
<script type="module">
import RFB from '/novnc/core/rfb.js';
const id={hid}; const proto=location.protocol==='https:'?'wss':'ws';
const rfb=new RFB(document.querySelector('#screen'),`${{proto}}://${{location.host}}/handoff/${{id}}/ws`,{{credentials:{{password:{password}}}}});
rfb.scaleViewport=true; rfb.resizeSession=false; rfb.focusOnClick=true;
rfb.addEventListener('connect',()=>document.querySelector('#status').textContent='You have control. Solve the challenge, then click Done.');
rfb.addEventListener('disconnect',e=>document.querySelector('#status').textContent=e.detail.clean?'Disconnected.':'Connection lost. You may reload to reconnect.');
document.querySelector('#done').addEventListener('click',async()=>{{
 const button=document.querySelector('#done');button.disabled=true;document.querySelector('#status').textContent='Returning control to the agent…';
 try{{
  const response=await fetch(`/handoff/${{id}}/complete`,{{method:'POST'}});
  if(!response.ok)throw new Error('Could not complete the handoff');
  rfb.disconnect();document.querySelector('#status').textContent='Complete. You can close this window.';button.remove();
 }}catch(e){{button.disabled=false;document.querySelector('#status').textContent='Could not complete the handoff. Try again.';}}
}});
</script></body></html>"""

    @staticmethod
    def _finished_html(status: str) -> str:
        return f"""<!doctype html><html><head><meta charset="utf-8"><title>Browser takeover</title></head>
<body style="font:16px system-ui;padding:3rem"><h1>Handoff {status}</h1><p>This viewer is no longer active. You may close this window.</p></body></html>"""

    async def complete(
        self, handoff_id: str, *, viewer_initiated: bool = False
    ) -> dict[str, Any]:
        async with self._lock:
            handoff = self._require_handoff(handoff_id)
            if handoff.status in TERMINAL_STATES:
                return handoff.public_dict()
            handoff.status = "completed"
            handoff.completed_at = time.time()
            self._cancel_expiry()
            self._refresh_browser_state(handoff)
            if viewer_initiated:
                self._teardown_task = asyncio.create_task(
                    self._delayed_teardown(), name="human-takeover-teardown"
                )
            else:
                await self._teardown_runtime()
            return handoff.public_dict()

    async def cancel(self, handoff_id: str | None = None) -> dict[str, Any]:
        async with self._lock:
            handoff = self._require_handoff(handoff_id)
            if handoff.status not in TERMINAL_STATES:
                handoff.status = "cancelled"
                handoff.completed_at = time.time()
            self._cancel_expiry()
            self._refresh_browser_state(handoff)
            await self._teardown_runtime()
            return handoff.public_dict()

    def status(self, handoff_id: str | None = None) -> dict[str, Any]:
        return self._require_handoff(handoff_id).public_dict()

    def _require_handoff(self, handoff_id: str | None) -> HumanHandoff:
        handoff = self._handoff
        if not handoff or (handoff_id and handoff.id != handoff_id):
            raise RuntimeError(f"No such human takeover: {handoff_id or '(current)' }.")
        return handoff

    def _refresh_browser_state(self, handoff: HumanHandoff) -> None:
        self._browser_state._adopt_orphans()
        for session in self._browser_state.sessions.values():
            session["refs"].clear()

    async def _expire_after(self, handoff_id: str, ttl_seconds: float) -> None:
        try:
            await asyncio.sleep(ttl_seconds)
            async with self._lock:
                handoff = self._handoff
                if handoff and handoff.id == handoff_id and handoff.status in ACTIVE_STATES:
                    handoff.status = "expired"
                    handoff.completed_at = time.time()
                    self._refresh_browser_state(handoff)
                    await self._teardown_runtime()
        except asyncio.CancelledError:
            pass

    async def _delayed_teardown(self) -> None:
        await asyncio.sleep(0.5)
        await self._teardown_runtime()

    def _cancel_expiry(self) -> None:
        task = self._expiry_task
        if task and task is not asyncio.current_task() and not task.done():
            task.cancel()
        self._expiry_task = None

    async def shutdown(self) -> None:
        async with self._lock:
            if self._teardown_task:
                await self._teardown_task
                self._teardown_task = None
            if self._handoff and self._handoff.status in ACTIVE_STATES:
                self._handoff.status = "cancelled"
                self._handoff.completed_at = time.time()
            self._cancel_expiry()
            await self._teardown_runtime()

    async def _teardown_runtime(self) -> None:
        async with self._teardown_lock:
            await self._terminate_process(self._cloudflared_proc)
            self._cloudflared_proc = None
            if self._cloudflared_log_task:
                self._cloudflared_log_task.cancel()
                self._cloudflared_log_task = None

            if self._gateway_server:
                self._gateway_server.should_exit = True
            if self._gateway_task:
                try:
                    await asyncio.wait_for(self._gateway_task, timeout=5)
                except (Exception, asyncio.CancelledError):
                    self._gateway_task.cancel()
                    await asyncio.gather(self._gateway_task, return_exceptions=True)
                self._gateway_task = None
            self._gateway_server = None

            await self._terminate_process(self._x11vnc_proc)
            self._x11vnc_proc = None
            if self._x11vnc_log_task:
                self._x11vnc_log_task.cancel()
                self._x11vnc_log_task = None

            if self._temp_dir:
                shutil.rmtree(self._temp_dir, ignore_errors=True)
                self._temp_dir = None
            self._vnc_port = None
            self._gateway_port = None

    @staticmethod
    async def _terminate_process(proc: asyncio.subprocess.Process | None) -> None:
        if not proc or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
