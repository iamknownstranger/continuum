# Continuum

**Portable, resumable environments for AI agents.**

Declare what an agent needs, run it on any infrastructure, and pick the session
up from any device — start a task on your work machine, continue it on your
phone.

Two halves, and both have to be real for the idea to be worth anything:

1. **Declarative environments.** Terraform's model — spec, plan, apply, state,
   lockfile, pluggable providers — applied to agent sandboxes instead of cloud
   resources.
2. **Continuity.** Apple Handoff for agent sessions. The agent keeps running
   where you provisioned it; your devices attach and detach.

> Status: an early working slice. The whole path — spec to sandbox to journaled
> session to a second device taking over — runs and is covered by tests. See
> [What is not built yet](#what-is-not-built-yet) before relying on it.

---

## Quick start

```bash
uv sync
uv run continuum init --name demo      # writes agentenv.yaml
uv run continuum plan                  # what would happen, and what your
                                       # provider cannot enforce
uv run continuum run "summarise this repo"
```

That runs an agent in the foreground on the `local` provider with the built-in
`echo` adapter, so it needs no API key and no container runtime.

### The actual point: hand a session to another device

A session lives inside a control plane process, so start one:

```bash
# Terminal 1 — on your work machine
uv run continuum serve --host 0.0.0.0 --port 8080

# Terminal 2 — start a task and leave it running
uv run continuum run "refactor the parser" --server http://127.0.0.1:8080 --detach
# -> session ses_01m0y1hcv3_dabzyy
```

Close the laptop. The agent keeps working. Then, from anywhere:

```bash
uv run continuum attach ses_01m0y1hcv3_dabzyy --server http://<host>:8080
```

…or open `http://<host>:8080/` on your phone, pick the session, and tap **Take
over**. You get the whole transcript replayed, then the live tail.

> `continuum serve` has **no authentication by default** -- the right thing for
> local dev. Set `--auth-token` / `CONTINUUM_AUTH_TOKEN` (or bind to localhost,
> or put a trusted proxy in front of it) before exposing it to a network you
> don't trust. With a token set, every `--server`/`-s` client needs the same
> value via `--token` / `CONTINUUM_TOKEN`.

### When your phone can't reach your laptop

Usually it can't: your work machine is behind a router and a firewall. So
neither side listens — both dial out to a relay in the middle.

```bash
# On a host both sides can reach (a VPS, say)
uv run continuum relay serve --host-token <shared-secret>

# On your work machine, alongside `continuum serve`
uv run continuum relay connect https://relay.example.com --host-token <shared-secret>
#
#   pairing code:  QWER-4821
#   valid for 5 minutes, single use
```

Open the relay's URL on your phone, type the code, and you are attached. Codes
are short, single-use and short-lived, which is what makes them safe to read
aloud.

> The relay is a **forwarding proxy, not an encrypted tunnel**. Its operator can
> read session transcripts and your input. Run your own, on a host you already
> trust. End-to-end encryption between device and control plane is not
> implemented.

---

## Running it on real infrastructure

`deploy/` has an image, a compose stack (control plane + relay + Caddy for
automatic TLS), and Terraform for a single AWS box sized to run for months on
$100 of credits — roughly **$18/month**, with a budget alarm wired in.

```bash
cd deploy/terraform && cp terraform.tfvars.example terraform.tfvars
terraform init && terraform apply
```

See **[docs/aws.md](docs/aws.md)** for the cost breakdown, the two topologies
(control plane on AWS vs. relay on AWS with the control plane on your laptop),
and an honest account of what is and isn't secured.

Set `CONTINUUM_AUTH_TOKEN` before anything faces a network you don't trust.

---

## How continuity actually works

Everything rests on one idea: **a session is an append-only journal, and
attaching is replaying it.**

```
client ──► HELLO {session, last_seq}
server ──► events (last_seq, head]      ← history
server ──► events, live, forever        ← the tail
```

That single primitive gives you resume-on-another-device, reconnect-after-a-
dropped-connection, and multi-device read-along. There is no separate "handoff"
feature: **a handoff is an attach with `last_seq = 0`.**

Three properties make it hold up:

- **Nothing reaches a client that was not journaled first.** Sequence numbers
  come from the append, so when a phone says "I have through 412", it and the
  server mean the same 412.
- **Subscribe before replaying.** The obvious order — replay, then subscribe —
  silently drops anything appended in between. Continuum subscribes first and
  discards the overlap.
- **Replay reconstructs observation; it never re-executes.** A `tool.requested`
  event records that the agent asked for a tool, not an instruction to run one.
  Replaying two hours of history must not `git push` a second time.

### One driver at a time

A session has one **driver** and any number of observers. Handing off transfers
a lease, not compute. Every grant carries a fencing token, so a driver that was
revoked mid-keystroke cannot land input on a session someone else now holds.

Lease state is not stored anywhere — it is folded from the session's own
journal. So it survives a control-plane restart, and it travels with a session
that gets moved to another host.

### Tier 2: moving the environment

Attaching moves your *attention*. Sometimes you want to move the *environment*:

```bash
uv run continuum session snapshot <session-id> -o work.continuum-bundle
uv run continuum session restore work.continuum-bundle --provider docker
```

The agent is first **quiesced at a journal event boundary** — parked between
observable actions. That is what makes filesystem state plus the journal a
complete session, and why this needs no process-memory checkpointing. The bundle
carries the spec, the lockfile, the journal (sequence numbers preserved) and the
filesystem, so a restored session keeps its identity and a client holding
`last_seq=412` still means 412.

---

## The spec

`agentenv.yaml` is committed to git. Machine-specific state is not.

```yaml
apiVersion: continuum.dev/v1alpha1
kind: Environment
metadata:
  name: repo-worker
spec:
  runtime:
    image: python:3.11-slim
    resources: {cpu: 2, memory: 4Gi, disk: 20Gi}

  network:
    egress: deny                 # default-deny

  secrets:                       # references, never values
    - {name: GH_TOKEN, from: 'env://GH_TOKEN'}

  models:                        # bind a role to a backend
    planner: {provider: anthropic, model: claude-opus-5}
    coder:   {provider: openai_compatible, model: qwen3-coder,
              base_url: 'http://ollama.lan:11434/v1'}

  agent:
    adapter: echo                # wraps an agent framework; is not one
```

Notice what is *not* in there: which provider runs it. That is a deployment
choice (`--provider docker`), which is what lets one spec run on your laptop and
in your cluster.

A literal secret in `from:` is a validation error, not a warning. The file is
committed; there is no safe way to allow it.

### `continuum.lock`

`apply` writes what it actually resolved — image digests, model ids, provider
versions. The spec says `python:3.11-slim`; the lock says which digest that
meant. Committing both is what makes an environment reproducible on another
machine. Rendering is canonical, so re-resolving an unchanged spec produces no
diff.

---

## Running on any LLM

Agents ask for a **role** (`planner`, `coder`). The spec binds that role to a
backend. Swapping Claude for a local vLLM is an edit to `agentenv.yaml`, not a
code change.

Built-in backends: `anthropic` (official SDK), `openai_compatible` (covers
Ollama, vLLM, llama.cpp, OpenAI and most vendor gateways), and `echo` for
offline tests.

The agent never calls a model directly. It asks the control plane over its stdio
channel, and the control plane holds the credentials. Two consequences worth
having:

- A sandbox created with `--network none` can still use a hosted model.
- Every model call is a journal event, so the transcript your phone replays
  includes what was asked and what came back.

---

## Running on any infrastructure

A provider turns a spec into something running and hands back a duplex line
channel to the supervisor inside it. Nothing above that layer knows whether it
is a subprocess, a container, a pod or a microVM.

Because the *provider* supplies the channel, a sandbox never needs an inbound
route or a reachable address — which is what makes the same design work for a
container on your laptop and a pod behind three firewalls.

| Provider | Isolation | Snapshot | Network policy |
|---|---|---|---|
| `local` | none — a process with your privileges | yes (filesystem) | not enforced |
| `docker` | container, shared host kernel | yes (filesystem) | `--network none` when egress is deny |

Providers **declare** what they can enforce, and `continuum plan` prints the
gaps:

```
warnings
  ! provider 'local' cannot enforce egress: deny -- the agent will have
    whatever network access this host has
```

A security control that quietly does nothing is worse than one you know you
don't have.

Providers are discovered by entry point, so a new substrate is an ordinary pip
package:

```toml
[project.entry-points."continuum.providers"]
firecracker = "my_package:FirecrackerProvider"
```

It has to pass `tests/conformance/` — one suite every provider runs.

---

## Architecture

```
packages/continuum-core/       spec, journal, lease, state, event bus
packages/continuum-providers/  provider contract + local/docker
packages/continuum-agent/      in-sandbox supervisor (stdlib only)
packages/continuum-server/     control plane, attach WebSocket, model gateway
packages/continuum-cli/        the continuum command
clients/web/                   the phone client
```

`continuum-agent` is **standard library only, single file, by design**. It gets
injected into whatever image you named and run with whatever `python3` is
already there. A test parses its imports to keep it that way.

Continuum is **not an agent framework**. `spec.agent.adapter` wraps an existing
one. The product is the environment and its portability.

---

## Development

```bash
uv sync
uv run pytest              # 139 tests
uv run ruff check .
```

The suites worth knowing about:

| Suite | What it protects |
|---|---|
| `tests/test_continuity.py` | The product claim: detach, replay on a new device, take over, drive |
| `tests/test_attach_ws.py` | The wire protocol, including the replay/live handshake race |
| `tests/test_migration.py` | Snapshot, restore on another host, keep identity and sequences |
| `tests/conformance/` | Every provider, one suite |

Docker tests are included automatically when a daemon is reachable and skipped
when not.

---

## What is not built yet

Being explicit, because the gap between the architecture and this build matters:

- **No authentication by default.** `continuum serve` trusts whoever reaches
  it unless `--auth-token` / `CONTINUUM_AUTH_TOKEN` is set, in which case every
  `/v1/*` request (REST and the attach WebSocket) needs a matching bearer
  token. The relay separately authenticates hosts (shared token) and devices
  (paired tokens); the two mechanisms are independent and a deployment can use
  either or both.
- **The relay is not end-to-end encrypted.** It can read everything it forwards.
- **Egress allowlists are not enforced** — they need a filtering proxy. `deny`
  with an empty allowlist *is* enforced on Docker. `plan` says which you get.
- **Snapshots are filesystem-only.** No process memory, so no CRIU or microVM
  memory snapshots yet. The `SnapshotCapable` interface is shaped to take them.
- **Kubernetes and Firecracker providers** are not written.
- **MCP servers are declared but not launched** — the spec models them and the
  lockfile records them; wiring them into the sandbox is not done.
- **`session snapshot`/`restore` via the CLI** require the session to be running
  in that same process. Use the HTTP API against `continuum serve` otherwise.

---

## License

MIT
