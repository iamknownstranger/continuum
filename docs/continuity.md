# How continuity works

The design note behind "start a task on your laptop, continue it on your phone."

## The choice that shapes everything

There are three ways to build this, and picking the wrong one costs you the
project.

**Migrate the compute.** Checkpoint the sandbox — filesystem *and* process
memory — and restore it on the new device. Genuinely impressive, and the wrong
default: it is fragile across heterogeneous infrastructure, it breaks on open
sockets and GPU state, and it makes "look at this on my phone" require moving a
4 GiB memory image to a phone.

**Replay from scratch.** Keep only an event log; any device re-materialises the
environment from the spec and replays. Maximally portable, and it loses all
in-flight state and re-runs side effects unless every tool is idempotent, which
no real toolchain is.

**Remote-authoritative attach.** The agent keeps running where it was
provisioned. Devices are thin clients that attach and detach. A handoff
transfers a *lease*, not compute.

Continuum picks the third, and this is the load-bearing decision. It works
behind NAT, it needs no snapshot machinery for the common case, it degrades
gracefully on a bad connection, and it makes the phone a genuinely equal client
rather than a limited one. Snapshotting then becomes an *optimisation* for
moving an environment between infrastructures — tier 2 — rather than the
mechanism continuity depends on.

## Tier 1: the journal is the design

Every observable thing in a session is an event appended to a per-session,
append-only log with a monotonic, gap-free sequence number: model calls, tool
calls, human input, lease changes, lifecycle transitions.

Attaching is:

```
client ──► HELLO {session_id, last_seq, device_id}
server ──► replay events (last_seq, head]
server ──► stream live events
```

Three different-looking features are the same code path:

| You want | You send |
|---|---|
| Pick a session up on a new device | `last_seq = 0` |
| Reconnect after a dropped connection | `last_seq = <last you saw>` |
| Watch along while someone else drives | any `last_seq`, don't take the lease |

There is no separate "handoff" implementation to keep in sync, which is the
main reason to build it this way rather than the obvious way.

### Three invariants

**1. Journal before publish.** `SessionRunner._record` appends, then publishes.
Never the reverse, never one without the other. Sequence numbers come from the
append, so a client's `last_seq=412` and the server's 412 are the same event. An
event published out of band would have a meaningless sequence, and a resuming
client would skip it — a bug that only appears on flaky connections, weeks
later.

**2. Subscribe before replaying.** The natural order is replay-then-subscribe.
It has a race: anything appended between the last replayed event and the
subscription is lost silently. So the attach handler subscribes first (the bus
starts buffering), replays second, then drains the subscription discarding
sequences the replay already covered. Deduplicating is safe; a gap is not.
`tests/test_attach_ws.py::test_no_event_is_lost_between_replay_and_live` submits
input *during* the handshake and asserts the delivered sequences are gapless and
unique.

**3. Replay never re-executes.** `tool.requested` records that the agent asked
for a tool. It is not an instruction to run one. When a phone replays five
hundred events, none may cause a `git push` to happen again. `EFFECTFUL` in
`continuum.core.events` names the kinds that describe already-happened side
effects, `Journal.replay` takes a `consumer_mode` that only accepts `"observe"`,
and a test asserts the set is complete so a new effectful kind cannot be added
without a deliberate decision.

### Slow clients are dropped, not buffered

A phone on a bad train connection must not grow an unbounded queue in the
control plane. When a subscriber's queue fills it is marked lagging and closed
after draining what it did receive — so its reported `last_seq` is the last
sequence it *actually* got. The client then reconnects from there. The recovery
path is the ordinary attach path.

### The driver lease

One driver, many observers. Without this, a laptop and a phone attached to the
same session would both be typing at the agent, interleaving instructions into
one conversation.

- `acquire` takes a free or expired lease.
- `request` asks the current driver to yield (the polite path behind "Continue
  on this device?").
- `steal` forces it, and **requires confirmation** — it can interrupt someone
  mid-sentence.
- Every grant carries a **fencing token** (the granting event's sequence, so
  monotonic for free). A driver revoked mid-keystroke is rejected on a stale
  token rather than silently acting on a session it no longer holds.

Lease state is not stored. It is a fold over the session's own `lease.*` events.
That falls out well: it survives a control-plane restart, and it travels with a
session that is snapshotted and restored elsewhere, because moving the journal
moves the lease.

## Tier 2: moving the environment

Tier 1 moves your attention. Tier 2 moves the environment — laptop to cluster,
Docker to a cloud provider.

```
quiesce at an event boundary
  → snapshot filesystem
  → bundle spec + lockfile + journal + filesystem
  → provision on the target
  → restore
  → resume
```

**Quiescing is what makes this work without capturing memory.** `runner.quiesce()`
asks the supervisor to park at its next event boundary and waits for it to
confirm. Parked there, the agent is between observable actions — so filesystem
state plus the journal *is* the whole session, and there is no in-flight process
state the journal cannot rebuild. This is exactly why tier 1 had to be built
first: without a journal there is no such boundary to park at.

A bundle contains:

| File | Why |
|---|---|
| `manifest.json` | session id, provider, `at_seq`, spec digest |
| `agentenv.yaml` | so restoring needs no original checkout |
| `continuum.lock` | so it rebuilds to the same digests |
| `journal.json` | the transcript, **sequence numbers preserved** |
| `filesystem.tar.gz` | the provider's artifact |

Sequences are imported unchanged rather than reassigned. A client holding
`last_seq=412` before the move still means 412 after it, so its next attach asks
for the right tail. Renumbering would silently skip or repeat history.

Bundles are treated as untrusted input — they may have come from another machine
or another person — so extraction refuses entries with `..` or symlinks.

### What tier 2 does not do

Snapshots here are filesystem-only. `docker commit` and a tarball do not capture
process memory, and this build deliberately does not reach for CRIU: given
quiescing, it is not needed for correctness, and it would be the single largest
source of platform-specific breakage. `SnapshotCapable` is shaped around an
artifact on disk precisely so a CRIU or Firecracker memory snapshot can slot in
behind the same two calls later.

## Why the sandbox has no address

The supervisor speaks newline-delimited JSON over stdin/stdout, and the
*provider* supplies that channel — subprocess pipes, `docker exec -i`, a
Kubernetes exec stream. The sandbox dials nothing and listens on nothing.

This is why the same design works for a container on your laptop and a pod
behind three firewalls, and it is why model calls route through the control
plane: a sandbox with `--network none` can still use Claude, because it asks the
control plane, which holds the credentials.

## Reaching a control plane behind NAT

Everything above assumes the device can open a socket to the control plane.
Usually it cannot: the laptop is behind a router, the phone is on cellular, and
no protocol design fixes that.

So neither end listens. Both dial out to a **relay**, which pastes the halves
together:

```
laptop ──outbound──► relay ◄──outbound── phone
```

The host connector (`RelayHost`) holds one long-lived socket to the relay and
re-issues everything it receives as loopback requests to its own control plane —
so the relay drives the real API rather than a reimplementation of it, and needs
no knowledge of Continuum's protocol. It forwards two things: opaque WebSocket
frames (multiplexed by channel id) and REST request/response pairs.

Pairing is a device-code flow, because the alternative is people pasting tokens
into the wrong window: the host asks the relay for a code, you read it to your
phone, the phone redeems it for a device token bound to that host's space. Codes
are single-use and expire in five minutes.

**The relay can read everything.** It is a forwarding proxy, not an encrypted
tunnel. Its operator sees session transcripts and driver input. Run your own.
Genuine end-to-end encryption between device and control plane would need key
exchange at pairing time and is not implemented — do not read the pairing flow
as implying it.

## Known limits

- **No authentication on the control plane itself.** The relay authenticates
  hosts and devices; a control plane exposed directly trusts whoever reaches it.
- **The relay is not end-to-end encrypted** (see above).
- **Lease TTLs are wall-clock**, so a suspended laptop can lose its lease to
  expiry. That is the intended behaviour — the phone should be able to take
  over — but it means a laptop that resumes must re-acquire.
