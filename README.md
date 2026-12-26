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

## Tests

Run the regression tests with the project's installed dependencies:

```bash
uv run python -m unittest discover -s tests -v
```
