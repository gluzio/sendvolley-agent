# sendvolley-agent

The per-client agent that runs on a dedicated Hetzner VPS for each SendVolley customer. The client logs in to a web chat at `https://<client-id>.sendvolley.com` (v0.2, in progress), reasons with Claude, calls SendVolley/Apollo/Bouncer/Instantly tools, and sees replies stream back into the browser. (v0.1 shipped on Twilio WhatsApp; v0.2 supersedes it — see Status below.)

Custom Python (FastAPI + Anthropic SDK). No agent framework. ~600–900 lines total.

**Read [ARCHITECTURE.md](./ARCHITECTURE.md) before writing or modifying any code.** It is the binding specification for v1. Anything not in ARCHITECTURE.md is out of scope until it's added there.

## Status

- v0.1 (in progress) — first build pass. Target: a single test client (`client_id=sendvolley`, dogfooding own outreach) can have a coherent WhatsApp conversation with the agent and get cold-email variants back from the SendVolley MCP Worker.

## Quick links

- **Companion repo (the IP):** `sendvolley-mcp` — Cloudflare Worker hosting the copy-generation prompt and exposing it as an MCP server. The agent in *this* repo calls that Worker as one of several tools.
- **Live Worker:** `https://sendvolley-mcp.gian-31d.workers.dev`
- **Test VPS:** `77.42.73.61` (Hetzner CX23, Helsinki, Ubuntu 24.04)

## Repo layout

```
sendvolley-agent/
├── README.md                       this file
├── ARCHITECTURE.md                 the binding spec — read first
├── pyproject.toml                  Python project + deps
├── schema.sql                      SQLite schema
├── install/                        provisioning scripts for fresh VPSs
│   ├── 01-bootstrap.sh
│   ├── 02-install-agent.sh
│   ├── 03-configure.sh
│   └── sendvolley-agent.service    systemd unit
└── sendvolley_agent/
    ├── main.py                     FastAPI app + lifespan
    ├── webhook.py                  Twilio signature + IP validation
    ├── agent.py                    the agent loop
    ├── twilio_client.py            outbound message sender
    ├── db.py                       SQLite connection + queries
    ├── config.py                   env vars (Pydantic Settings)
    ├── prompts/system.py           the agent's system prompt
    └── tools/
        ├── sendvolley.py           HTTP client for the Worker (MCP)
        ├── apollo.py               REST wrapper
        ├── instantly.py            REST wrapper
        └── memory.py               SQLite reads/writes
```

## Build order (binding for v1)

Files must be built in dependency order, one focused session each. **Do not start a later file until the earlier ones are working.**

1. `config.py`
2. `db.py` + `schema.sql`
3. `twilio_client.py`
4. `webhook.py` — *deploy to VPS, point Twilio sandbox at it, confirm inbound WhatsApp produces a logged event before moving on*
5. `agent.py` — the agent loop. **Most important file. Pair-write line by line.**
6. `tools/sendvolley.py` — first real tool. End-to-end test: WhatsApp → agent → Worker → reply.
7. `tools/memory.py`
8. `tools/instantly.py`
9. `tools/apollo.py`
10. `install/*` — provisioning scripts, only after everything above is working on the test VPS.

- **v0.1 — DELIVERED (May 15, 2026)** — §10 success criterion met end-to-end:
  Gianluzio DMs the agent on WhatsApp, receives Worker-generated cold email
  variants within ~15 seconds. Stack: per-client Hetzner VPS, FastAPI behind
  Caddy/Let's Encrypt, Twilio sandbox WhatsApp, SendVolley MCP Worker on
  Cloudflare. Eight Anthropic tools still stubbed; generate_copy is the only
  one wired in v0.1.
- **v0.2 — IN PROGRESS (May 26, 2026)** — pivot from WhatsApp/Twilio to a web
  chat hosted on the per-client VPS. See [ARCHITECTURE.md](./ARCHITECTURE.md)
  v0.2 (binding) for the full surface. Phase plan: A' web auth + login pages,
  B' chat UI + agent integration + SSE streaming + variant cards, C' settings
  page, D' vendor tools (Apollo, Bouncer, Instantly), E' memory + proposals.
  Phase A' done; **Phase B' delivered** — chat + streaming + variants. Phase
  C' is the current work. The v0.1 WhatsApp pipeline remains live on the
  production VPS until the web-chat stack is verified end-to-end on a fresh
  VPS; Twilio code stays in the repo until that cutover (§12).

## License

Private. Do not distribute.