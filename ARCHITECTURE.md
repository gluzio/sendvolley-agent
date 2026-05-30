# SendVolley agent — architecture (v0.3)

**This document is binding.** Any code in this repo must conform to it. If a proposed change conflicts with this document, the document wins. Update the document first, then change the code. Do not silently drift.

**v0.2 supersedes the v1 document (May 14, 2026)**, which targeted a WhatsApp interface via Twilio. v0.1 was a milestone build that exercised the agent loop end-to-end through WhatsApp. v0.2 pivots the client interface to a web chat hosted on the per-client VPS. The agent loop, tool catalog, Worker, and most of the data model are unchanged. What changes is the front door and the operating model. **v0.3 supersedes v0.2's commercial and ownership model:** monthly subscription replaces the £997 one-time install, and SendVolley owns/manages the VPS fleet rather than the client owning their box.

Last updated: May 30, 2026.

---

## 1. What this is

A custom Python agent that runs **one instance per SendVolley client**, on a dedicated Hetzner CX23 VPS provisioned by SendVolley's onboarding flow. The agent:

- Receives the client's messages through a web chat UI hosted on a SendVolley-owned VPS dedicated to that client (single-tenant). The client logs in at `https://<client-id>.sendvolley.com` and chats with the agent in the browser.
- Reasons about what the client is asking using Claude (Anthropic API).
- Calls a small set of tools to do real work: generate cold-email copy (via the SendVolley MCP Worker), search prospects (Apollo), verify email addresses (Bouncer), schedule sends and pull stats (Instantly), and read/write per-client memory (local SQLite).
- Streams progress events and the final reply back into the chat UI as the tools execute.
- Wakes itself on a schedule (systemd timers) to do proactive work: weekly stats summaries, draft prompt-improvement proposals for human review. Proactive output is written into the same chat history the client will see on next login.

It is **not** a general-purpose agent, **not** a Hermes-style framework, **not** multi-channel. It does one job: be a SendVolley client's AI agent for cold outreach operations.

---

## 2. Architecture diagram

```
┌──────────────────────┐                  ┌──────────────────────────┐
│       Client         │                  │    Browser at            │
│  Browser on phone /  │ ───HTTPS────►    │  <client-id>.sendvolley   │
│      laptop          │ ◄──────────      │  .com                    │
└──────────────────────┘                  └────────────┬─────────────┘
                                                       │
                                              HTTPS    │
                                                       ▼
   ┌────────────────────────────────────────────────────────────────┐
   │  SendVolley-owned VPS (single-tenant, sendvolley-client-<id>)  │
   │                                                                 │
   │     ┌───────────────────────────────────────────────────┐       │
   │     │ Caddy (TLS termination, Let's Encrypt auto-cert)  │       │
   │     └───────────────────────┬───────────────────────────┘       │
   │                             │                                   │
   │                             ▼                                   │
   │     ┌───────────────────────────────────────────────────┐       │
   │     │ FastAPI                                           │       │
   │     │  /login, /logout, /chat (HTMX-served pages)       │       │
   │     │  POST /chat/message  (new client turn)            │       │
   │     │  GET  /chat/stream   (SSE progress + reply)       │       │
   │     │  /settings (API key entry)                        │       │
   │     │  Cookie-session auth (per §4.6)                   │       │
   │     └───────────────────────┬───────────────────────────┘       │
   │                             │                                   │
   │  ┌──────────────┐           ▼            ┌──────────┐           │
   │  │  systemd     │   ┌────────────────┐   │  SQLite  │           │
   │  │  timers      │──►│  Agent loop    │◄─►│  state   │           │
   │  │              │   │  Claude SDK    │   │          │           │
   │  └──────────────┘   │  Tool routing  │   └──────────┘           │
   │                     └───────┬────────┘                           │
   │                             │                                   │
   └─────────────────────────────┼───────────────────────────────────┘
                                 │ HTTPS (REST + MCP)
            ┌────────────────────┼─────────────────────────┐
            ▼                    ▼                         ▼
    ┌──────────────┐    ┌──────────────┐         ┌─────────────────┐
    │  Anthropic   │    │  SendVolley  │         │  Apollo +       │
    │  Claude API  │    │  MCP Worker  │         │  Bouncer +      │
    │  Sonnet 4.6  │    │  (THE IP)    │         │  Instantly APIs │
    └──────────────┘    └──────────────┘         └─────────────────┘
```

**Role legend:**
- On-VPS code = "your code per client" (Caddy, FastAPI, chat UI, agent loop, SQLite, systemd). VPS is SendVolley-owned, single-tenant, dedicated to that client.
- SendVolley MCP Worker = THE MOAT. Lives separately on Cloudflare, hosts the copy-generation prompt. Never deployed per-client.
- External APIs = Anthropic, Apollo, Bouncer, Instantly. Third-party services we call.
- Twilio is gone from v1 entirely. WhatsApp/Telegram/SMS are not v1 surfaces.

---

## 3. The data flow (canonical message round-trip)

1. Client opens their browser at `https://<client-id>.sendvolley.com` and logs in if their session cookie isn't already valid (per §4.6).
2. The browser renders `/chat`, a server-rendered HTMX page showing the conversation history loaded from SQLite's `conversations` table.
3. Client types a message into the chat input and submits. The browser POSTs to `/chat/message` with the message body, carrying the session cookie.
4. FastAPI's `/chat/message` handler validates the session (rejects with 401 if invalid, logs an `auth_failures` row).
5. The validated message is persisted to `conversations` with `role='user'` and `source='web'`. A new `turn_id` (UUID) is generated.
6. The handler enqueues the agent turn as a background task (`asyncio.create_task`, see §11.1) and returns 200 OK with the turn_id. The browser immediately opens an SSE connection to `/chat/stream?turn_id=<id>` to receive progress events.
7. The agent task runs the loop asynchronously:
   a. Loads the last N messages of conversation history from SQLite.
   b. Loads the client's durable memory facts from SQLite (`memory_facts` table).
   c. Builds a system prompt that includes the SendVolley agent's role plus the client's persistent facts.
   d. Calls Claude via the Anthropic SDK with the message, history, and the **bound tool catalog** (see §6).
   e. If Claude returns a tool-use block: emits an SSE event (`tool_started`), executes the tool, captures the result, emits a `tool_complete` event, re-calls Claude with the tool result appended. Loops until Claude returns text-only (max iterations: 30, hard cap).
   f. Every Claude API call is logged to `llm_calls`; every tool invocation is logged to `tool_calls`. Both tables share `turn_id`. SSE events emitted to the UI mirror this same `turn_id` so the UI's display matches the DB ledger.
8. The final text response is persisted to `conversations` with `role='assistant'` and `source='web'`, and emitted as an SSE event of type `assistant_message`.
9. The browser renders the assistant message into the chat. Variants embedded in the response are detected by the UI (parsed from the structured separator format the agent uses) and rendered as cards with copy-to-clipboard actions.

**Idempotency:** the SSE stream guarantees at-most-once delivery to the browser. If the client refreshes mid-turn, the next page load reloads conversation history from SQLite (the source of truth) and the SSE stream resumes from the current `turn_id` if the agent task is still running. If the user double-submits the same message before the first turn completes, both turns run concurrently (per the concurrency note below). The product UI prevents this via input-disabled-while-pending.

**Concurrency note.** Multiple agent turns may run concurrently for the same client (the user opens two tabs, submits in both). This is supported. Each task owns its own SQLite reads/writes; conflicts are handled by SQLite's locking. The agent loop is not synchronised across turns within a client.

**Target latency:** 3–15 seconds end-to-end depending on tool calls. >20s is a bug. Streaming progress events keep the UI feeling responsive even on the longer end.

**Systemd timer variant of the same flow:** same agent loop, no inbound HTTP request. A timer fires (e.g. Monday 9am UTC), passes a system-generated prompt to the agent loop ("summarise last week's Instantly campaign stats and post one actionable insight"), the loop runs, and the final reply is written to `conversations` with `role='assistant'` and `source='proactive'`. The client sees it next time they open the chat. No external messaging cost, no template approval, no platform gatekeeper. An optional v1.x enhancement may send an email nudge ("the agent has an update for you"), but the proactive payload itself lives in the chat.

---

## 4. Locked-in decisions

These are decided. **Do not relitigate without an explicit ARCHITECTURE.md edit.**

### 4.1 Client interface

**Web chat hosted on the per-client VPS.** Client logs in at `<client-id>.sendvolley.com`, sees a chat UI, sends and receives messages there. Streaming progress events via SSE keep the UI responsive while the agent works.

WhatsApp, Telegram, SMS, and email are explicitly not v1 interfaces. The reasons:

- No third-party platform gatekeeper (no Meta verification, no Twilio template approval).
- Client secrets (API keys) never leave the SendVolley-owned VPS dedicated to that client.
- Variants render as proper cards with copy actions, not plain text within a messaging app's 1600-char limit.
- Proactive messages cost nothing extra (no per-template fees).
- Onboarding a new client requires no external account provisioning.

A native mobile experience is a v2 candidate, most likely as a PWA, deliberately not as a WhatsApp/Telegram bridge. WhatsApp may return as an optional notification channel ("agent has a new message") in v2, but never as the primary interface.

### 4.2 DNS / web URL strategy

**Wildcard DNS:** `*.sendvolley.com` resolves to the appropriate per-client VPS IP in v1 (a Hetzner load balancer is a v2 optimisation). Each client gets `<client-id>.sendvolley.com`. **Caddy** runs on each VPS as a reverse proxy in front of FastAPI, handling automatic Let's Encrypt SSL provisioning and renewal. No manual cert management ever.

### 4.3 Anthropic API key strategy  (REVISED v0.3)

**v1: SendVolley uses its own single Anthropic API key** for all clients. Cost absorbed into the monthly subscription (per §4.7).

**Hardening (mandatory before any non-dogfood client onboards):**
- A hard monthly spend cap is set on the shared key at the Anthropic console, sized to expected fleet generation volume plus headroom. A leaked or abused key cannot run up an unbounded bill.
- The client has no root on the box (SendVolley owns the VPS, §4.7), so the shared key is not client-extractable. This is the primary mitigation; the spend cap is defence in depth.

**v2: client-supplied keys** (`ANTHROPIC_KEY_MODE="client"`) become available for larger clients wanting billing isolation, per the existing `config.py` / `clients.anthropic_api_key` mechanism. Migration cost unchanged (~20 lines).

The code must support this future migration cheaply. Specifically:
- `config.py` has `ANTHROPIC_KEY_MODE` env var, values: `"ours"` (v1) or `"client"` (v2).
- SQLite `clients` table has a nullable `anthropic_api_key` column.
- At agent-init time, if mode is `"ours"`, use the env var key; if `"client"`, look up `clients.anthropic_api_key` for the active client_id.
- About 20 lines of code total. Don't over-abstract this. No "LLM provider plugin system." Claude is the only model we support, ever.

### 4.4 Web app authentication

Authentication for `/chat`, `/chat/message`, `/chat/stream`, `/settings`, and any other protected route is via signed session cookies. Specifics in §4.6. Failed authentication attempts are logged to `auth_failures` with masked details (IP, timestamp, attempted path). No retry-friendly response on auth failure.

The previous v1 design used Twilio HMAC webhook signature verification. That mechanism is now dead and the corresponding code (`webhook.py`, the signature-checking logic in `twilio_client.py`, the `webhook_failures` table) is removed or repurposed during the v0.2 migration.

### 4.5 Secrets vs metadata split

**This is the canonical operational principle for the SendVolley fleet.** It is load-bearing for everything downstream (onboarding, observability, billing, support).

Two clear categories:

**Client secrets.** Anything that could be used to act on behalf of the client: Apollo API key, Instantly API key, Bouncer API key, the client's login password (bcrypt'd), the session cookie secret, any future OAuth tokens, the agent's own Anthropic key when we move to client-supplied (v2). These live **exclusively on the SendVolley-owned VPS dedicated to that client in `.env`** (or in SQLite for the password hash and session data). They never leave the VPS, never appear in centralised infrastructure, never sit in a SendVolley-controlled database. Note: although these secrets live on the box, the client has no root access (§4.7), so 'on the box' does not mean 'client-accessible'; it means contained to that single tenant's isolated instance and out of central infrastructure.

**Client metadata.** Non-secret operational facts about the client: `client_id`, display name, the VPS IP they live on, the subdomain assigned to them, the date they onboarded, account status (active / paused / churned), last contact date, notes for support. These live in a **central registry** managed by SendVolley.

For v1, the central registry is a Google Sheet or Notion page maintained by the operator (you). Cheap, fast, sufficient up to ~5 clients.

For v2, the central registry becomes a Cloudflare Worker with a D1 database at `admin.sendvolley.com`. The Worker exposes:
- A small admin UI for the operator (you) to view fleet state.
- An API the onboarding script calls when provisioning a new client (POST a row, get back the assigned subdomain).
- Read-only fleet dashboards (token spend per client, uptime, last agent turn).

**Critically:** the VPS does not need to know the central registry exists. The central registry knows which VPS each client lives on, but the agent on the VPS does its job entirely from local state. This split keeps the VPS small, the secrets contained, and the centralised surface area for breaches minimal.

### 4.6 Auth model

**Single user account per VPS in v1.** The client is the user. A future v1.5 may add multi-user (so a virtual assistant can drive the agent while the owner monitors), but only after 10+ clients have asked for it and the permissions model is clear from real usage. Buyers who need to share access in v1 share credentials. Crude, but fine for the target buyer profile.

Implementation:

- Single row in a `users` table per VPS. Columns: `id, username, password_hash (bcrypt), created_at, password_changed_at, must_change_password`.
- `username` is set at install time, typically the client's email address. Cosmetic; the system has only one user.
- Login form at `/login`. On success, set a signed session cookie (HttpOnly, Secure, SameSite=Lax). On failure, log to `auth_failures` and return a generic error message.
- Session cookies signed with `WEB_SESSION_SECRET` (a long random string set at install time). Sessions have a 30-day idle timeout and a 90-day absolute timeout.
- Logout clears the cookie and invalidates the server-side session row.
- Password reset in v1 is operator-only, via CLI on the VPS: `sudo -u sendvolley sendvolley-agent reset-password <new-password>`. The client does NOT have SSH/root access (SendVolley owns the box, per §4.7), so reset is not self-service: the client emails SendVolley support and the operator runs the reset. No email infrastructure required for v1.
- `INITIAL_ADMIN_PASSWORD` is set at install time and used for the first login. The user is forced to change it on first login (`must_change_password=1` until they do).

**Threat model bounds.** v1 assumes the client's VPS is not actively targeted. The `/login` endpoint has basic rate limiting (5 attempts per 15 minutes per IP, then exponential backoff). Brute-force resistance comes from bcrypt cost factor (12). Sophisticated targeted attacks against a specific client's VPS are out of scope for v1; if the threat model shifts, v1.x adds 2FA via TOTP.

### 4.7 Commercial model  (REVISED v0.3 — supersedes "£997 one-time install")

The £997 one-time install is withdrawn. SendVolley is a monthly subscription.

**Recurring fee.** The client pays monthly (working price £79/mo, annual prepay £790/yr pushed as the default; see pricing notes in BACKLOG). Optional one-time done-for-you setup fee (£297) covers domain/DNS/warmup configuration.

**Enforcement = the Worker token, not box access.** The recurring product is access to the SendVolley MCP Worker (`generate_copy`). Each client VPS holds a **per-client Worker token** (`sv_live_<client_id>_...`), NOT a global token. On non-payment, SendVolley revokes that client's token server-side. `generate_copy` then returns auth errors, the agent is useless for its core job, and no action on the client's box is required. This is the kill switch. (Implementation note: see §8 — `SENDVOLLEY_WORKER_TOKEN` is provisioned per client and recorded in the central registry; revocation is a registry + Worker operation.)

**VPS ownership and cost.** SendVolley owns the Hetzner account and every box. Single-tenant: one client per VPS, no shared compute, no shared data. The client has no root by default. Infra cost (~€5/mo per box) is absorbed into the subscription. Positioning: "your own private, isolated, exportable instance."

**Data protection.** The isolation is real (one tenant per box) but the client does **not** own the server. The customer-facing commitments that make this credible, and that must be honoured in the T&C / DPA:
- Per-tenant isolation: a client's data is never co-mingled with another's.
- No-data-use: SendVolley never uses client prospect data to train anything or for any purpose beyond running that client's service.
- Data export / takeout: the client can request a full export of their data (SQLite contents: conversations, memory_facts, campaign records) at any time, and on cancellation. Export format and SLA defined in T&C.
- SendVolley is a data processor; a DPA is in place before any paying client is onboarded. (Legal review required — see note below.)

Worker generation cost is usage-driven and trivial at fleet scale (~$0.01/call). Churned clients drop to zero on token revocation. Fair-use clause (working number 500 generations/month/client) unchanged.

**Bespoke development at £200/hr** unchanged, but **FENCED: not offered at launch.** Reason: selling bespoke hours sells the operator's own time, which is the scarce resource the subscription model exists to protect. Revisit post-revenue.

---

## 5. Explicitly OUT of scope for v1

**These exist deliberately. Do not add any of them without a documented change to this file.** This list is the most important section of the document. It is the anti-scope-creep fence.

- ❌ **Autonomous prompt edits.** The agent CAN draft prompt-improvement proposals to `proposals/` for human review. The agent CANNOT edit the SendVolley Worker's `src/prompt.ts` directly. Ratification is always a human pushing a git commit.
- ❌ **Browser automation.** No headless Chrome, no Playwright, no "let the agent click around websites." Prompt-injection vector, memory hog, unnecessary for cold outreach.
- ❌ **WhatsApp / Telegram / SMS / email as primary interface.** Web chat is the interface. v2 may add a native PWA for mobile push. v2 may add WhatsApp as a *secondary notification* channel ("you have a new message from the agent"). WhatsApp/Telegram never return as primary interfaces.
- ❌ **Email infrastructure.** Password reset is via VPS CLI in v1. No transactional email sending. v1.x adds email via a managed provider when the use case crystallises.
- ❌ **File upload / image / voice input.** Text chat only. The agent doesn't process attachments. If a client tries to attach something, the UI explains it isn't supported yet.
- ❌ **Multiple LLM providers.** Claude is the only model. No OpenRouter, no fallback to GPT/Gemini, no "provider abstraction layer."
- ❌ **Task delegation / sub-agents.** No spawning child agents. The single agent loop handles everything sequentially.
- ❌ **Per-client prompt overrides on the Worker.** One global SendVolley copy-generation prompt for all clients in v1. Per-client variants when client #5 onboards. Per-call client context (memory_facts serialised to a markdown block) is in the backlog as the moat enhancement, but it's a Worker-input change rather than a per-client Worker.
- ❌ **Web search.** No `web_search` tool. The agent operates entirely on data from SQLite, Apollo, Bouncer, Instantly, and the SendVolley Worker.
- ❌ **Code execution tool.** Agent does not run shell commands or Python eval.
- ❌ **File operations tool.** Agent does not read or write files on the VPS filesystem outside SQLite and the `proposals/` directory.
- ❌ **Cron jobs that *the agent itself* creates.** Systemd timers are configured at install time only, by the human operator. The agent cannot create new scheduled jobs at runtime in v1.
- ❌ **Multi-user accounts per VPS.** Single user per VPS. Multi-user is v1.5+ if real demand appears.
- ❌ **2FA / TOTP.** Single password in v1. Add when threat model shifts.
- ❌ **Composio or similar third-party tool aggregator.** Considered and rejected during the v0.2 design. Reasoning logged in `BACKLOG.md`. Reconsider only if integrations expand beyond ~5 vendors or OAuth-based APIs appear in the mix.

---

## 6. The agent contract

### 6.1 The agent loop (sketch)

```python
def run_agent_turn(client_id: str, user_message: str, turn_id: str, emit) -> str:
    history = db.load_recent_turns(client_id, limit=N_HISTORY)
    facts = db.load_memory_facts(client_id)
    system_prompt = build_system_prompt(client_id, facts)

    messages = history + [{"role": "user", "content": user_message}]
    for iteration in range(MAX_ITERATIONS):
        response = anthropic.messages.create(
            model="claude-sonnet-4-6",
            system=system_prompt,
            messages=messages,
            tools=TOOL_CATALOG,
            max_tokens=2048,
        )
        if response.stop_reason == "tool_use":
            tool_results = []
            for block in response.content:
                if block.type == "tool_use":
                    emit("tool_started", {"tool": block.name, "input": block.input})
                    result = await execute_tool_safely(block, client_id, db)
                    emit("tool_complete", {"tool": block.name, "is_error": result["is_error"]})
                    tool_results.append(result)
            messages.append({"role": "assistant", "content": response.content})
            messages.append({"role": "user", "content": tool_results})
            continue
        else:
            text = extract_text(response.content)
            emit("assistant_message", {"content": text})
            return text
    raise AgentIterationLimitExceeded(...)
```

That is *the* shape. The whole product is wrapped around it. Do not outsource this loop to a library. About 100 lines including logging, error handling, and the SSE emit calls. The `emit` callback writes structured events to an asyncio queue consumed by the `/chat/stream` SSE endpoint.

### 6.2 Tool catalog (the full v1 list)

| Tool name | What it does | Where it lives |
|---|---|---|
| `generate_copy` | Call the SendVolley MCP Worker. Returns cold-email variants. | `tools/sendvolley.py` |
| `apollo_search_people` | Search Apollo for prospects matching criteria. | `tools/apollo.py` |
| `apollo_enrich_person` | Enrich a single Apollo contact. | `tools/apollo.py` |
| `bouncer_verify_email` | Verify deliverability of one or more email addresses. | `tools/bouncer.py` |
| `instantly_list_campaigns` | List active Instantly campaigns. | `tools/instantly.py` |
| `instantly_campaign_stats` | Fetch reply rate, open rate, deliverability for a campaign. | `tools/instantly.py` |
| `instantly_add_leads` | Add prospects (with copy) to a campaign. | `tools/instantly.py` |
| `remember_fact` | Save a durable fact to `memory_facts`. | `tools/memory.py` |
| `recall_facts` | Read all current facts for the client. | `tools/memory.py` |
| `propose_prompt_change` | Draft a markdown proposal to `proposals/` for human review. | `tools/proposals.py` |

**That is the entire tool catalog.** Ten tools. Adding an eleventh requires an ARCHITECTURE.md edit.

### 6.3 The system prompt (shape, not contents)

```
You are SendVolley, the AI agent for {client_name}. Your job is to help them run cold outreach campaigns.

Your tools:
{tool_descriptions_auto_generated_from_TOOL_CATALOG}

What you know about {client_name}:
{memory_facts_formatted}

Operating constraints:
- You're talking to the client through a web chat UI on their own VPS. Replies render as markdown, so feel free to use headings, lists, and code blocks where they aid comprehension.
- For copy generation: call generate_copy exactly once per turn. Three variants is the right default. Only call it again if the client explicitly asks for "more options" or "another batch."
- When you receive variants from generate_copy, render them with clear separators (━━━ Variant N (angle) ━━━) so the chat UI can parse them into cards.
- Narrate progress on multi-step tasks. The client sees your reasoning as it streams in. "Looking up the campaign..." then "Fetching the latest stats..." then "Drafting the summary..." reads as competent and reassuring.
- Never invent prospect data, campaign stats, or copy variants. Always use a tool to fetch real information.
- Never claim to have done something you haven't actually done via a tool call.
- For destructive actions (deleting campaigns, removing leads), always confirm with the client first.
```

The full system prompt lives in `sendvolley_agent/prompts/system.py` and is iterated based on real usage. Like the Worker's `src/prompt.ts`, this prompt is part of the IP. Keep it in the private repo, never commit to a public mirror.

The version in this section is illustrative; the canonical text lives in `_build_system_prompt` in `agent.py`. As we iterate the prompt during dogfooding, this section may drift from the code. The code wins.

---

## 7. State model (SQLite tables)

Defined fully in `schema.sql`. Summary:

- `clients` — one row per client this VPS serves (v1: always exactly one row).
- `users` — login accounts for this VPS. Columns: `id, username, password_hash, created_at, password_changed_at, must_change_password`. v1 always has exactly one row.
- `sessions` — active web sessions. Columns: `id (random token), user_id, created_at, last_seen_at, expires_at, ip_address, user_agent`. Sessions are server-side; the cookie carries only the random `id`.
- `conversations` — every inbound and outbound message. Columns: `id, client_id, turn_id, role ('user' | 'assistant' | 'system'), content, source ('web' | 'proactive'), created_at`. The `source` column future-proofs for any optional notification channels in v2.
- `llm_calls` — every Claude API call. Columns: `id, client_id, turn_id, model, input_tokens, output_tokens, stop_reason, latency_ms, error, created_at`. `turn_id` is a UUID generated when the agent loop starts; it groups all Claude calls and tool executions within one agent turn.
- `tool_calls` — every individual tool invocation by Claude. Columns: `id, client_id, turn_id, tool_name, tool_input (JSON), tool_result (JSON or text), is_error (bool), latency_ms, created_at`. Shares `turn_id` with `llm_calls`.
- `memory_facts` — durable facts about the client (their voice, preferences, ICP, what's worked before). Schema per §11.6.
- `proposals` — agent-drafted prompt improvements awaiting human review.
- `auth_failures` — rejected login attempts. Columns: `id, attempted_username, ip_address, reason ('bad_password' | 'no_such_user' | 'rate_limited'), created_at`. The `attempted_username` is stored as-typed (we don't want to leak whether a user exists by treating known vs unknown usernames differently). Used to feed rate-limiting decisions and to spot brute-force attempts in logs.

Schema is multi-tenant in shape (`client_id` column on every table) even though v1 always has one client per VPS. Cheap to write now, expensive to refactor later.

The previous v1 design had a `webhook_failures` table. That table is dropped in the v0.2 migration. Its conceptual role (rejected hostile traffic) is taken over by `auth_failures` for the web auth surface.

---

## 8. Configuration (environment variables)

All config via env vars, read once at startup through Pydantic Settings (`sendvolley_agent/config.py`). The full list:

```
# Required
CLIENT_ID                     # e.g. "sendvolley"
CLIENT_NAME                   # e.g. "SendVolley (internal)"
ANTHROPIC_API_KEY             # SendVolley's key in v1
ANTHROPIC_KEY_MODE=ours       # "ours" or "client" (v2)

SENDVOLLEY_WORKER_URL         # https://sendvolley-mcp.gian-31d.workers.dev
SENDVOLLEY_WORKER_TOKEN       # sv_live_<client_id>_... per-client bearer token; provisioned at install, recorded in the central registry, revocable centrally (kill switch, see §4.7)

WEB_BASE_URL                  # https://<client-id>.sendvolley.com
WEB_SESSION_SECRET            # 64+ char random string, set at install
INITIAL_ADMIN_USERNAME        # typically the client's email address
INITIAL_ADMIN_PASSWORD        # used for first login only; rotated on first login

# Vendor API keys (entered by the client via /settings, written back to .env)
APOLLO_API_KEY
BOUNCER_API_KEY
INSTANTLY_API_KEY

# Optional / with defaults
ANTHROPIC_MODEL=claude-sonnet-4-6
AGENT_MAX_ITERATIONS=30
N_HISTORY_TURNS=20
DB_PATH=/var/lib/sendvolley/state.db
LOG_LEVEL=INFO
SESSION_IDLE_TIMEOUT_DAYS=30
SESSION_ABSOLUTE_TIMEOUT_DAYS=90
LOGIN_RATE_LIMIT_ATTEMPTS=5
LOGIN_RATE_LIMIT_WINDOW_MINUTES=15
```

The Worker token is unique per client. Revoking it centrally disables `generate_copy` for that client only, which is the non-payment kill switch defined in §4.7.

Twilio environment variables (`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_WHATSAPP_NUMBER`, `TWILIO_WEBHOOK_URL`) are removed from v0.2 entirely. The migration step on existing VPSes deletes these lines from `.env` and the related code paths.

The vendor API keys (Apollo, Bouncer, Instantly) are entered by the client at the `/settings` page after first login, and written by the settings handler to the `.env` file followed by a `systemctl restart sendvolley-agent` signal. The boot-time validator in `config.py` treats empty values for these as a non-fatal soft fail: the agent starts, but tools depending on missing keys return a Claude-readable error explaining which key is missing. This lets a fresh install boot before the client has entered any keys.

Secrets never logged. `LOG_LEVEL=DEBUG` must still redact keys.

---

## 9. Coding conventions

- **Python 3.12.** Type hints everywhere. `from __future__ import annotations` at the top of every module.
- **Async where it matters:** FastAPI handlers, Anthropic SDK calls, outbound HTTPS to vendors and the Worker, SSE stream emission. Synchronous SQLite is fine (it's local, fast, single-writer in v1).
- **No magic.** No metaclasses, no `__getattr__` tricks, no decorators that hide control flow. The whole codebase should be readable top-to-bottom by someone debugging at 11pm.
- **No silent failures.** Every exception either: logs structured + re-raises, or logs + returns a documented error response. Never swallow.
- **Tests come later.** v1 is shipped on the strength of careful hand-review and dogfooding. Pytest scaffolding is welcomed but not required for v1.
- **One responsibility per file.** If a file does two things, it should be two files.
- **Templates over SPAs.** The web UI is server-rendered HTML with HTMX for partial updates. No React, Vue, Svelte, build chain, or JS framework. The chat UI's progressive updates use SSE plus minimal vanilla JS (a few dozen lines) for DOM updates. Keep the runtime dependency surface tiny.

---

## 10. What success looks like for v1

A single sentence: **A client logs into `<client-id>.sendvolley.com`, types a campaign brief into the chat, watches the agent narrate its work as it generates three cold email variants via the SendVolley Worker, and sees the variants land as copy-ready cards in the chat within 15 seconds.**

Once that works end-to-end on a clean install of a freshly provisioned VPS, v1 is functionally complete. Everything after that is incremental capability (Apollo, Bouncer, Instantly, memory, proactive timers, onboarding script for client #2) on the same skeleton.

---

## 11. Resolved ambiguities

This section records the answers to questions raised during build review. Each entry is a normative requirement, not commentary. If the implementation diverges from any of these, the document was not updated. Update it first, then change the code.

### 11.1 Chat message → agent task model

The `/chat/message` handler is non-blocking. Sequence:

1. Validate session cookie. Reject with 401 on failure, log to `auth_failures`.
2. Persist inbound message to `conversations` with a freshly generated `turn_id`.
3. Schedule the agent turn: `task = asyncio.create_task(run_agent_turn(...))`.
4. Add the task to a module-level set `_pending_tasks: set[asyncio.Task]` and register `task.add_done_callback(_pending_tasks.discard)` to prevent garbage collection mid-flight.
5. Return 200 OK with JSON body `{"turn_id": "<uuid>"}`.

The browser then opens `/chat/stream?turn_id=<uuid>` as an SSE connection. The stream subscribes to a per-turn asyncio queue that the agent loop writes events to via the `emit` callback. When the agent task completes (or errors), the stream is closed.

Do not use FastAPI's `BackgroundTasks` for the agent task. It blocks the worker until completion. Use `asyncio.create_task` directly.

### 11.2 Tool error propagation

Every tool invocation is wrapped. Exceptions raised by a tool are caught, logged, and converted to a `tool_result` content block with `is_error: True` and a Claude-readable message in the form `Tool {name} failed: {ExceptionType}: {message[:200]}`. The agent loop continues; Claude decides how to handle the failure (retry, switch tools, explain to user).

If the wrapper itself raises (i.e. a bug in `execute_tool_safely`, not in a tool), that bubbles to the outer agent-loop try/except and is logged as a `wrapper_failed` event.

The wrapper signature:

```python
async def execute_tool_safely(block, client_id: str, db) -> dict:
    # returns {"type": "tool_result", "tool_use_id": ..., "content": ..., "is_error": bool}
```

### 11.3 Outbound HTTP retry policy

For all outbound HTTPS calls (SendVolley Worker, Apollo, Bouncer, Instantly):

- Attempts: 3 maximum.
- Backoff: exponential, 0.5s → 1s → 2s between attempts.
- Retry on: HTTP 5xx, connection errors, read timeouts.
- Do not retry on: HTTP 4xx (client errors are our bug), TLS errors.
- Logging: every attempt logged with attempt number, latency, outcome.

Implementation: use `httpx.AsyncClient` with a custom `httpx.AsyncHTTPTransport(retries=...)` OR `tenacity` decorators on the call functions. Pick one and use it consistently across all outbound modules. Do not mix.

No retry compounding: retries only happen at the HTTP transport layer. If Claude chooses to call the same tool again after a failure, that's a fresh tool call, not a retry, and it gets its own 3-attempt budget. The agent loop does not implement automatic "try again" logic on top of transport retries.

### 11.4 History window definition

`N_HISTORY_TURNS` counts individual messages (rows in `conversations`), not user/assistant pairs. The query:

```sql
SELECT role, content, created_at
FROM conversations
WHERE client_id = ?
ORDER BY created_at DESC, id DESC
LIMIT ?
```

The `id DESC` secondary sort is the deterministic tiebreaker for rows inserted in the same millisecond (`created_at` is integer-ms resolution; back-to-back inserts during a single agent turn collide on it). Without the tiebreaker, SQLite's ordering within ties is unspecified and history can come back with user/assistant interleaved out of order.

Results are reversed before being passed to the agent loop (chronological order for Claude).

Default value: 20. Tuneable via env var. May need to drop to 10 if observed token bloat from tool-result-heavy turns becomes a problem.

### 11.5 (REMOVED) Twilio IP allowlist refresh

Superseded by the v0.2 pivot. Twilio is no longer in the inbound path. No IP allowlist, no signature verification, no Twilio-related auth.

### 11.6 memory_facts schema shape

Lightly categorised free-form prose. Schema:

```sql
CREATE TABLE memory_facts (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  client_id     TEXT NOT NULL REFERENCES clients(id),
  category      TEXT NOT NULL,
  fact          TEXT NOT NULL,
  created_at    INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL,
  superseded_by INTEGER REFERENCES memory_facts(id)
);
CREATE INDEX idx_memory_facts_client_category
  ON memory_facts(client_id, category)
  WHERE superseded_by IS NULL;
```

`category` is free-form text chosen by Claude when calling `remember_fact` (suggested values in the tool description: `voice`, `icp`, `preferences`, `campaign_history`, `other`). No enum constraint. If categories proliferate weirdly in practice, constrain later.

Facts are never hard-deleted. Replacement uses `superseded_by` to link the old fact to the new one. The partial index excludes superseded facts from active reads.

`recall_facts` returns only active (non-superseded) facts for the client.

Data export note: §4.7 commits to client data takeout. The client-facing export MUST return only active (non-superseded) facts, i.e. the same set `recall_facts` returns (superseded_by IS NULL). Do NOT include the full supersession history in a client export; exposing the supersededBy chain leaks the edit history of what the agent learned and corrected about the client. Internal/operator exports may include the full history; client takeout must not.

### 11.7 Iteration-limit handling

When `AgentIterationLimitExceeded` is raised in the agent loop:

1. Log structured error event `iteration_limit_exceeded` with `client_id`, `turn_id`, last 3 tool calls.
2. Insert a synthetic row in `llm_calls` with `stop_reason='iteration_limit'`, `latency_ms=0`, `input_tokens=NULL`, `output_tokens=NULL`, and `error='iteration_limit_exceeded'`. No actual Claude call is made at this point; the row records the moment we stopped calling Claude.
3. Emit an `assistant_message` SSE event with content `"I'm getting stuck on this. Could you give me more detail or break it into smaller steps?"` and persist that message to `conversations`.

Do not write to `auth_failures`. That table is reserved for rejected auth attempts, not normal-conversation anomalies.

### 11.8 Parallel tool execution

Sequential in v1. When Claude returns multiple `tool_use` blocks in a single assistant turn, execute them in order, collect results, then re-call Claude with all results.

Rationale: simpler error story, simpler logging, tools are not independent (later tools often depend on earlier results within the same turn).

Parallel execution via `asyncio.gather` is a v1.x addition if and when we observe specific cases where it'd help. ~5 lines of code; not pre-built.

### 11.9 tools/proposals.py

The `propose_prompt_change` tool lives in its own file `tools/proposals.py`, not in `tools/memory.py`. Cosmetic; reflects that proposals are a distinct concept from durable memory facts. Implementation is a small append to a markdown file in `proposals/` plus a row in the `proposals` SQLite table.

### 11.10 config.py conventions (Pydantic Settings v2)

The settings module must follow these conventions:

- Use the standalone `pydantic-settings` package (not `pydantic.BaseSettings` from Pydantic v1, which is deprecated).
- Class-level config: `model_config = SettingsConfigDict(env_file=".env", extra="forbid", case_sensitive=True)`. Unknown env vars are a hard error at boot.
- All secret-bearing fields use `repr=False` (Pydantic v2 syntax). `print(settings)` never leaks keys.

Field typing:

- URL fields (`SENDVOLLEY_WORKER_URL`, `WEB_BASE_URL`) are typed as plain `str`, not `pydantic.HttpUrl`. `HttpUrl` returns a `Url` object which creates surprise behaviour at downstream use sites; validation is enforced explicitly instead.
- `DB_PATH` is typed as `pathlib.Path` so the boot-time writeable check and downstream consumers can call `.parent` / `.exists()` etc. directly.

Validators baked in for every field that has a structural constraint:

- `CLIENT_ID` matches `^[a-z0-9-]+$` (lowercase, digits, hyphens only).
- `SENDVOLLEY_WORKER_URL` and `WEB_BASE_URL`: parsed via `urllib.parse.urlparse`. Scheme must be `https`, netloc must be present, any trailing `/` is stripped at validation time for predictable string concatenation downstream.
- `ANTHROPIC_API_KEY` starts with `sk-ant-` (catches paste-the-wrong-thing mistakes).
- `SENDVOLLEY_WORKER_TOKEN` starts with `sv_live_` and is unique per client (not a fleet-wide shared token).
- `WEB_SESSION_SECRET` is at least 64 characters.
- `INITIAL_ADMIN_PASSWORD` is at least 12 characters.
- `INITIAL_ADMIN_USERNAME` is a non-empty string containing an `@` (we use email-as-username convention).
- `ANTHROPIC_KEY_MODE` is one of `{"ours", "client"}`.
- `LOG_LEVEL` is one of `{"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}`.
- `AGENT_MAX_ITERATIONS` is a positive int, 1 ≤ value ≤ 100.
- `N_HISTORY_TURNS` is a positive int, 1 ≤ value ≤ 100.
- `SESSION_IDLE_TIMEOUT_DAYS` is a positive int, 1 ≤ value ≤ 365.
- `SESSION_ABSOLUTE_TIMEOUT_DAYS` is a positive int, must be ≥ `SESSION_IDLE_TIMEOUT_DAYS`.

Vendor API keys (`APOLLO_API_KEY`, `BOUNCER_API_KEY`, `INSTANTLY_API_KEY`) are validated as non-empty strings if present, but empty values are tolerated (soft-fail per §8) so a fresh install can boot.

Boot-time filesystem check on `DB_PATH`:

- Parent directory must exist.
- Parent directory must be writeable by the current user.
- If not, raise a clear `ConfigurationError` at startup. This verifies the install script created `/var/lib/sendvolley/` and chowned to `sendvolley`.

Custom exceptions live in `sendvolley_agent/errors.py`, not in `config.py`. `ConfigurationError`, `AgentIterationLimitExceeded`, `ToolExecutionError`, and `WebAuthenticationError` are declared there so other modules can catch them without triggering the settings-singleton load at config import time. `config.py` imports `ConfigurationError` from `errors`.

Settings instance is a module-level singleton (`settings = Settings()` at the bottom of `config.py`). Other modules `from sendvolley_agent.config import settings`.

### 11.11 SSE stream format

The `/chat/stream?turn_id=<uuid>` endpoint emits events in standard SSE format. Each event has a `type` field and a `data` field. Event types:

- `tool_started` — `data: {"tool": "<name>", "input": <json>}`.
- `tool_complete` — `data: {"tool": "<name>", "is_error": <bool>, "latency_ms": <int>}`.
- `assistant_message` — `data: {"content": "<full final text>"}`. Emitted once when the agent loop completes.
- `error` — `data: {"message": "<human-readable>", "code": "<machine-readable>"}`. Emitted on iteration-limit or wrapper-failure.

The browser's chat UI listens for these and updates the DOM. Final `assistant_message` events are persisted to `conversations` *before* being emitted, so a refresh during the stream-close window still surfaces the message via history reload.

### 11.12 Settings page write-to-env semantics

The `/settings` page lets the client paste vendor API keys (Apollo, Bouncer, Instantly). On submit, the handler:

1. Validates each key against its vendor-specific shape (e.g. Apollo keys are alphanumeric of a known length).
2. Reads the existing `.env` file from disk.
3. Atomically writes a new `.env` (write to temp file, fsync, rename) with the updated keys.
4. Triggers `systemctl restart sendvolley-agent` via a `sudo` invocation that's restricted (by sudoers config) to exactly that one command for the `sendvolley` user.
5. Returns 200 OK with a "Settings saved, agent restarting" message. The browser polls `/healthz` and shows "Agent ready" when it comes back up.

The agent restarts cleanly because in-flight agent turns are not durable across restarts in v1 (per the concurrency model in §3). If a turn was mid-flight when the restart fired, the client sees a generic "the agent restarted, please try again" message in the chat next time they refresh. This is acceptable for v1; durable agent turns are a v1.x addition.

---

## 12. Migration from v0.1

The current deployed v0.1 instance (Hetzner CX23 at `sendvolley.sendvolley.com`) is being migrated to v0.2 in place. The migration is a sequence of small commits to the repo plus a single rsync + restart. Specifically:

1. Add `users`, `sessions`, `auth_failures` tables to `schema.sql`; drop `webhook_failures`.
2. Add the `source` column to `conversations` (default `'web'`, backfilled to `'whatsapp'` for existing rows from the v0.1 build).
3. Add `WEB_BASE_URL`, `WEB_SESSION_SECRET`, `INITIAL_ADMIN_USERNAME`, `INITIAL_ADMIN_PASSWORD`, `BOUNCER_API_KEY`, `SESSION_*`, `LOGIN_RATE_LIMIT_*` env vars.
4. Remove `TWILIO_*` env vars and the corresponding fields from `config.py`.
5. Build phase A' through E' from the v0.2 phase plan: auth, login pages, chat UI, message round-trip, SSE streaming, settings page, vendor tools, memory, variant card rendering, onboarding script.
6. Delete `webhook.py` and the WhatsApp-specific code in `twilio_client.py` once auth and chat replace it.

The v0.1 WhatsApp pipeline remains operational during the migration until the web chat is verified working end-to-end. Then Twilio is unwired in a single cleanup commit.

---

### 13. Fleet observability  (NEW v0.3 — normative)

Pattern: push, not pull. Central never reaches into a box. Each box pushes a heartbeat to the central receiver (Cloudflare Worker + KV/D1, the existing stack) every 60–120s. Each box authenticates with its own per-box token. Heartbeat carries metadata only, never secrets.

Heartbeat payload (minimum):
- last_agent_loop_at, last_cron_run_at
- integration status booleans: apollo / instantly / bouncer connected
- resource pressure: mem %, disk %, swap %
- campaign signal: sends_today, bounce_rate, reply_rate, any_campaign_paused
- error_count since last beat
- agent git commit (so stale-code boxes are visible immediately)

Alerting is the load-bearing part, not the dashboard. Central pushes an alert to the operator (reuse the Telegram/WhatsApp gateway, pointed at the operator) when: a box goes silent, bounce rate spikes, disk > 85%, or an integration drops. Dashboard is a glance-only nicety: one row per client, R/A/G, last seen, today's numbers.

Guardrails:
- Full logs stay local on each box (rolling, capped). Only error counts and summaries ship to central. Never ship raw logs.
- No Prometheus / Grafana / ELK at v1. Heartbeat → Worker → KV → thin dashboard → push alerts is the correct weight for tens-to-low-hundreds of single-tenant, I/O-bound boxes.
- Operational consequence of SendVolley owning the fleet: box uptime is now SendVolley's responsibility, not the client's. Build the heartbeat emitter and push alerting BEFORE onboarding client #2. This is the line between "owns the fleet" and "babysits the fleet."

Build order: heartbeat emitter in the agent, then receiver + roster + alert rules on the Worker. Alerting before dashboard.

---

*End of document. Length is a feature; this is the contract.*
