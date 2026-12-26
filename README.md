# Stealth Browser MCP

Stealth browser driven by an agent. Uses [CloakBrowser](https://github.com/CloakHQ/cloakbrowser) as the backend and renders to a Xvfb display. User can takeover through a cloudflare tunnel link that connects to noVNC.

## Docker (recommended)

Docker keeps the browser and its takeover display separate from the host desktop.
The image contains Xvfb, x11vnc, noVNC, and cloudflared; no browser/takeover
packages need to be installed on the host.

The container downloads its browser at build time and disables background browser
updates. Rebuild the image to update it.

## Browser diagnostics

`get_network_requests` and `get_console_logs` return the per-tab events observed
since that tab was opened. Both support `clear=true` and retain at most the latest
1,000 events.

`run_javascript` is disabled by default. To enable it, start the MCP server with
`STEALTH_ALLOW_JAVASCRIPT=true`. It evaluates arbitrary JavaScript in the selected
tab, so enable it only for clients you trust.

Build and start the streamable HTTP MCP server:

```bash
docker compose up -d
```

## Agent-local files with Docker or a remote browser

The browser and the agent do **not** share a filesystem. Use the local MCP
bridge on the machine running the agent. It transfers file bytes privately
over MCP, without copying base64 into the agent's conversation. It exposes
the usual browser tools unchanged, plus local-path uploads and downloads.

Start the browser with Docker Compose as above. If it is on another machine,
forward the browser's loopback port over an authorized SSH connection:

```bash
ssh -N -L 8000:127.0.0.1:8000 user@browser-host
```

On the agent machine, configure its MCP client to launch the stdio bridge:

```json
{
  "mcpServers": {
    "stealth-browser": {
      "command": "uv",
      "args": ["run", "--no-project", "--with", "mcp>=1.27.2,<2",
               "python", "/absolute/path/to/stealth-browser/remote_client.py",
               "--url", "http://127.0.0.1:8000/mcp",
               "--workspace", "/absolute/path/to/agent/workspace"]
    }
  }
}
```

Keep the MCP server private; the noVNC takeover link is not an MCP endpoint.
Use the bridge even if Docker runs on the same host. Both paths below are
relative to the configured workspace; absolute paths within it also work.

- `upload_file(ref="input[type=file]", path="report.pdf")` reads the
  local file and selects it on the remote website. Inspect the site afterwards.
- `download_file(ref="#download", path="downloads/report.pdf")` clicks the
  control once and saves its bytes locally. Create the parent directory first.
  Existing files are never overwritten. Both transfers are limited to 10 MB.
- Pass `session` to either tool to target a specific browser tab.

For custom HTTP MCP clients, send `filename`, `content_type` and
`data_base64` to `upload_file` (no path); `download_file` returns
the filename and bytes in result `_meta.download`. The trusted client must
handle these bytes itself. If running the browser directly via local stdio,
both transfer tools accept local paths without a bridge. Cookie export is
restricted to local browser stdio because cookies are credentials, not
ordinary downloadable files.

## Tests

Run the regression tests with the project's installed dependencies:

```bash
uv run python -m unittest discover -s tests -v
```
