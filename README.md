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

Add an ingress rule for `midi.neel.sh` → `http://127.0.0.1:8000` to the
existing `~/.cloudflared/config.yml` **above** the final catch-all, then:

```sh
cloudflared tunnel --config ~/.cloudflared/config.yml ingress validate
cloudflared tunnel route dns <TUNNEL_NAME> midi.neel.sh   # one-time; needs cert.pem
# restart the tunnel, then verify from outside the LAN:
curl -s -o /dev/null -w '%{http_code}\n' https://midi.neel.sh/mcp   # expect 401
```

Point the MCP client at `https://midi.neel.sh/mcp` with the bearer token.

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
