# mcp-midi-router

Headless Python MCP server that routes MIDI between hardware synths over
CoreMIDI. Driven from an Obvious chat through natural-language commands — the
MCP tools are the interface, YAML on disk is the memory, and a Cloudflare
Tunnel with bearer-token auth is the door.

## Setup

Requires Python 3.13 (CoreMIDI needs macOS; on Linux the same code runs over
ALSA).

```sh
python3.13 -m venv .venv
.venv/bin/pip install -e ".[dev]"
export MCP_MIDI_TOKEN="$(openssl rand -hex 32)"   # the single bearer token
```

## Run

```sh
.venv/bin/midi-router
```

Serves MCP streamable HTTP (stateless, JSON responses) at
`http://127.0.0.1:8000/mcp`. Clients send `Authorization: Bearer <token>` on
every request; missing or invalid tokens get `401` with `WWW-Authenticate`.
`MCP_MIDI_PUBLIC_URL` overrides the advertised resource URL (default
`https://midi.neel.sh/mcp`).

On start the server loads `~/.midi-router/config.yaml` (creating the shipped
default on first run) and re-applies `defaults.config`.

## MCP tools

| Tool | Purpose |
|---|---|
| `list_devices` | live CoreMIDI input/output port enumeration right now |
| `get_status` | devices plus currently active routes (active/unresolved per route) |
| `apply_config(name \| routes)` | apply a named config or ad-hoc routes; replaces the active set atomically |
| `add_route(from, to, ...)` | add routes without disturbing existing ones |
| `save_config(name)` | persist the active route set to YAML |
| `delete_config(name)` | drop a named config |
| `list_configs` | saved named configurations |
| `restore_default` | apply the default config (Digitakt 2 clock/control fan-out) |

## Config

`~/.midi-router/config.yaml` — stable device names map to CoreMIDI port-name
substrings (case-insensitive), so "Digitakt 2" matches a device named
`Digitakt 2 MIDI 1`. Unresolved names mark a route inactive with a warning;
adding or removing hardware requires zero code changes.

```yaml
version: 1
defaults:
  config: digitakt-clock
devices:
  iac:       { kind: virtual,  port_name: "IAC Driver Bus 1" }
  digitakt:  { kind: hardware, port_name: "Digitakt 2" }
  syntakt:   { kind: hardware, port_name: "Syntakt" }
  minifreak: { kind: hardware, port_name: "MiniFreak" }
  zoia:      { kind: hardware, port_name: "ZOIA Euroburo" }
configs:
  digitakt-clock:
    routes:
      - { from: digitakt, to: [syntakt, minifreak, zoia], types: [clock, transport, channel] }
      - { from: iac, to: [digitakt], types: [channel] }
```

Route fields: `from` (one device), `to` (list; the origin is auto-excluded —
no echo-back, enforced at validation and again at dispatch), `types` ⊆
`{clock, transport, channel, sysex}`, optional `channels` filter, optional
`channel_map` remap (1-based), `merge`: `union|first`.

## Cloudflare Tunnel

The deployed tunnel (`midi-router`, hostname `midi.neel.sh`) is **remotely
managed**: its ingress config lives in Cloudflare (set through the API or
dashboard), not in a local YAML file, and the connector authenticates with a
tunnel token rather than `cert.pem`.

Setup, done once through the API with a token granting `Tunnel Edit` on the
account plus `DNS Edit` / `Zone Read` on the zone:

1. Create the tunnel: `POST /accounts/<account_id>/cfd_tunnel` with
   `{"name": "midi-router", "config_src": "cloudflare"}`.
2. Set ingress with `PUT /accounts/<account_id>/cfd_tunnel/<id>/configurations`:
   `[ {"hostname": "midi.neel.sh", "service": "http://localhost:8000"},
   {"service": "http_status:404"} ]`.
3. Point DNS at it: proxied `CNAME midi.neel.sh → <tunnel-id>.cfargotunnel.com`.
4. Fetch the connector token (`GET .../cfd_tunnel/<id>/token`) and store it at
   `~/.cloudflared/midi-router-token.txt` (mode 600).
5. Run the connector:
   `cloudflared tunnel run --token=$(cat ~/.cloudflared/midi-router-token.txt)`.

Notes:

- The server's DNS-rebinding guard only accepts localhost `Host` headers by
default. `main()` passes `TransportSecuritySettings` so `midi.neel.sh` is
allowed too; any new public hostname must be added to that allowlist.
- The connector and the server are foreground processes today — neither
auto-starts at login or reboot (launchd services are planned, see Packaging).
- Verify from outside the LAN:
  `curl -s -o /dev/null -w '%{http_code}\n' https://midi.neel.sh/mcp` → expect `401`.
- The bearer token lives only in the server's `MCP_MIDI_TOKEN` environment
variable. Rotate it by restarting the server with a new value; every client
updates its token to match.

Point the MCP client at `https://midi.neel.sh/mcp` with the bearer token.

## Packaging (planned)

Distribution goal: a self-contained install for other Macs — an installer
script (uv-managed Python, config and token bootstrap, launchd services so
the server — and optionally the tunnel connector — start at login) rather
than a frozen `.app`. Localhost-first by default; the Cloudflare Tunnel is an
opt-in remote-access step because it requires each user's own Cloudflare
account and zone. Not yet designed or implemented.

## Development

```sh
make lint    # ruff check .
make test    # pytest
```

The test suite runs without any MIDI hardware: routing logic is exercised
through an in-memory backend, and the auth tests run a real HTTP server on
localhost. Hardware verification (Digitakt starts/stops the others, ZOIA LFO
moves Syntakt params, MiniFreak keyboard plays Digitakt track 4, Syntakt ch
1+2 drive the MiniFreak) is a separate walk with the devices plugged in.
