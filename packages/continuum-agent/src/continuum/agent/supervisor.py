#!/usr/bin/env python3
"""The Continuum supervisor -- the process that runs inside the sandbox.

Hard constraint: **standard library only, single file.**

This gets injected into whatever image the user named and run with whatever
``python3`` is already in there. It cannot assume pip, a virtualenv, or a
network. Every dependency added here is an image someone's environment stops
working on, so the constraint is enforced by the package having no
dependencies at all, and by this module importing nothing outside the stdlib.
For the same reason it stays compatible back to Python 3.8 rather than using
the newest syntax.

The protocol
------------
Newline-delimited JSON in both directions over stdin/stdout, because that is
the lowest common denominator every provider can supply -- subprocess pipes,
``docker exec -i``, a Kubernetes exec stream. The sandbox therefore needs no
inbound route, no listening port and no address.

Inbound (control plane -> supervisor)::

    {"t": "input",    "text": "...", "device": "dev_x"}
    {"t": "model",    "id": "...", "ok": true, "text": "..."}   # gateway reply
    {"t": "quiesce"}                                            # pause at a boundary
    {"t": "resume"}
    {"t": "shutdown"}

Outbound (supervisor -> control plane)::

    {"t": "ready",    "adapter": "echo"}
    {"t": "event",    "kind": "agent.message", "payload": {...}}
    {"t": "model",    "id": "...", "role": "planner", "messages": [...]}
    {"t": "quiesced"}
    {"t": "done",     "ok": true}

Note what the model call implies: the agent never talks to an LLM directly. It
asks the control plane, which owns the keys and does the routing. That is what
lets a sandbox run with ``--network none`` and still use a model, and it is the
same mechanism whether the model is Claude, a local vLLM, or something not
invented yet.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import traceback
import uuid

PROTOCOL_VERSION = 1


# --------------------------------------------------------------------------
# Wire
# --------------------------------------------------------------------------


class Wire:
    """Newline-delimited JSON over a pair of streams."""

    def __init__(self, stdin=None, stdout=None):
        self._in = stdin or sys.stdin
        self._out = stdout or sys.stdout
        self._write_lock = threading.Lock()

    def send(self, obj):
        line = json.dumps(obj, separators=(",", ":"), default=str)
        with self._write_lock:
            self._out.write(line + "\n")
            self._out.flush()

    def recv(self):
        line = self._in.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            return {}
        try:
            return json.loads(line)
        except ValueError:
            # A malformed frame must not kill the agent; report and carry on.
            return {"t": "malformed", "raw": line[:500]}


# --------------------------------------------------------------------------
# Adapter context
# --------------------------------------------------------------------------


class Cancelled(Exception):
    """Raised inside an adapter when the session is shutting down."""


class Context:
    """What an adapter is given: emit events, ask for input, call a model."""

    def __init__(self, supervisor):
        self._sup = supervisor

    # -- output ----------------------------------------------------------

    def say(self, text):
        """Emit agent output. Becomes an ``agent.message`` journal event."""
        self._sup.emit("agent.message", {"text": text})

    def think(self, text):
        self._sup.emit("agent.thinking", {"text": text})

    def log(self, message, **fields):
        payload = {"message": message}
        payload.update(fields)
        self._sup.emit("log", payload)

    def tool_result(self, tool, result):
        self._sup.emit("tool.result", {"tool": tool, "result": result})

    # -- input -----------------------------------------------------------

    def next_input(self, timeout=None):
        """Block until the driver sends input. ``None`` if none arrives."""
        return self._sup.next_input(timeout=timeout)

    # -- models ----------------------------------------------------------

    def model(self, role, messages, timeout=300):
        """Ask the control plane's gateway for a completion.

        The sandbox holds no API keys and may have no network at all; the
        gateway resolves ``role`` to a concrete backend per the spec.
        """
        return self._sup.model_call(role, messages, timeout=timeout)

    @property
    def workdir(self):
        return os.environ.get("CONTINUUM_WORKDIR", os.getcwd())

    @property
    def task(self):
        return self._sup.task


# --------------------------------------------------------------------------
# Adapters
# --------------------------------------------------------------------------


class Adapter:
    """Base class. Continuum wraps agent frameworks; it is not one itself."""

    name = "base"

    def __init__(self, options=None):
        self.options = options or {}

    def run(self, ctx):  # pragma: no cover - abstract
        raise NotImplementedError


class EchoAdapter(Adapter):
    """A deterministic agent that needs no model.

    Not a toy for its own sake: the continuity tests need an agent whose output
    is predictable so that "did this session resume correctly?" has an exact
    answer, and the demo needs one that works with no API key.
    """

    name = "echo"

    def run(self, ctx):
        if ctx.task:
            ctx.say(f"working on: {ctx.task}")
            for step in range(1, 4):
                ctx.think(f"step {step} of 3")
                ctx.say(f"step {step} done")
        ctx.say("ready for input")

        while True:
            message = ctx.next_input()
            if message is None:
                return
            text = message.get("text", "")
            if text.strip().lower() in ("exit", "quit", "done"):
                ctx.say("finishing up")
                return
            ctx.say(f"echo: {text}")


class LLMAdapter(Adapter):
    """A minimal conversational agent driven by the model gateway.

    Deliberately small. Anything more belongs in a real framework behind an
    adapter, which is the whole point of this seam.
    """

    name = "llm"

    def run(self, ctx):
        role = self.options.get("role", "planner")
        system = self.options.get(
            "system", "You are a helpful agent running inside a Continuum sandbox."
        )
        history = [{"role": "system", "content": system}]

        if ctx.task:
            history.append({"role": "user", "content": ctx.task})
            self._turn(ctx, role, history)

        while True:
            message = ctx.next_input()
            if message is None:
                return
            text = message.get("text", "")
            if text.strip().lower() in ("exit", "quit"):
                return
            history.append({"role": "user", "content": text})
            self._turn(ctx, role, history)

    def _turn(self, ctx, role, history):
        reply = ctx.model(role, history)
        if reply.get("ok"):
            text = reply.get("text", "")
            history.append({"role": "assistant", "content": text})
            ctx.say(text)
        else:
            ctx.log("model call failed", error=reply.get("error", "unknown"))
            ctx.say("(the model call failed: {})".format(reply.get("error", "unknown")))


ADAPTERS = {a.name: a for a in (EchoAdapter, LLMAdapter)}


def load_adapter(name, options=None):
    """Resolve an adapter by name, or ``module:Class`` for a third-party one."""
    if name in ADAPTERS:
        return ADAPTERS[name](options)
    if ":" in name:
        module_name, _, attr = name.partition(":")
        import importlib

        module = importlib.import_module(module_name)
        return getattr(module, attr)(options)
    raise ValueError(
        "unknown adapter {!r}; built in: {}".format(name, ", ".join(sorted(ADAPTERS)))
    )


# --------------------------------------------------------------------------
# Supervisor
# --------------------------------------------------------------------------


class Supervisor:
    """Runs one adapter, pumping messages between it and the control plane."""

    def __init__(self, adapter_name="echo", task="", options=None, wire=None):
        self.wire = wire or Wire()
        self.adapter_name = adapter_name
        self.task = task
        self.options = options or {}

        self._inputs = queue.Queue()
        self._model_waiters = {}
        self._model_lock = threading.Lock()
        self._stop = threading.Event()
        #: Set while quiesced. The adapter parks at its next boundary rather
        #: than being killed mid-thought, which is what makes a snapshot at
        #: this point restorable.
        self._resume = threading.Event()
        self._resume.set()
        self._failure = None

    # -- outbound --------------------------------------------------------

    def emit(self, kind, payload=None):
        """Send an event upstream. The control plane assigns its sequence."""
        self._await_resume()
        self.wire.send({"t": "event", "kind": kind, "payload": payload or {}})

    def model_call(self, role, messages, timeout=300):
        call_id = uuid.uuid4().hex
        box = queue.Queue(1)
        with self._model_lock:
            self._model_waiters[call_id] = box
        self.wire.send({"t": "model", "id": call_id, "role": role, "messages": messages})
        try:
            return box.get(timeout=timeout)
        except queue.Empty:
            return {"ok": False, "error": f"model call timed out after {timeout}s"}
        finally:
            with self._model_lock:
                self._model_waiters.pop(call_id, None)

    # -- inbound ---------------------------------------------------------

    def next_input(self, timeout=None):
        """Block for driver input, honouring quiesce and shutdown."""
        while True:
            self._await_resume()
            if self._stop.is_set():
                raise Cancelled()
            try:
                return self._inputs.get(timeout=0.25 if timeout is None else timeout)
            except queue.Empty:
                if timeout is not None:
                    return None
                continue

    def _await_resume(self):
        while not self._resume.wait(timeout=0.25):
            if self._stop.is_set():
                raise Cancelled()

    def _reader(self):
        """Pump inbound frames until the channel closes."""
        while not self._stop.is_set():
            message = self.wire.recv()
            if message is None:
                self._stop.set()
                self._resume.set()
                break
            kind = message.get("t")

            if kind == "input":
                self._inputs.put(message)
            elif kind == "model":
                with self._model_lock:
                    box = self._model_waiters.get(message.get("id"))
                if box is not None:
                    box.put(message)
            elif kind == "quiesce":
                self._resume.clear()
                # Reported only once the adapter has actually parked, so the
                # control plane knows a snapshot taken now is consistent.
                self.wire.send({"t": "quiesced"})
            elif kind == "resume":
                self._resume.set()
            elif kind == "shutdown":
                self._stop.set()
                self._resume.set()

    # -- main ------------------------------------------------------------

    def run(self):
        reader = threading.Thread(target=self._reader, name="continuum-reader", daemon=True)
        reader.start()

        self.wire.send(
            {
                "t": "ready",
                "adapter": self.adapter_name,
                "protocol": PROTOCOL_VERSION,
                "python": sys.version.split()[0],
            }
        )

        ok = True
        try:
            adapter = load_adapter(self.adapter_name, self.options)
            adapter.run(Context(self))
        except Cancelled:
            pass
        except Exception as exc:
            ok = False
            self._failure = str(exc)
            self.wire.send(
                {
                    "t": "event",
                    "kind": "session.failed",
                    "payload": {"error": str(exc), "traceback": traceback.format_exc()},
                }
            )
        finally:
            self._stop.set()
            self.wire.send({"t": "done", "ok": ok, "error": self._failure})
        return 0 if ok else 1


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    adapter = os.environ.get("CONTINUUM_ADAPTER", "echo")
    task = os.environ.get("CONTINUUM_TASK", "")
    raw_options = os.environ.get("CONTINUUM_OPTIONS", "")

    i = 0
    while i < len(argv):
        if argv[i] == "--adapter" and i + 1 < len(argv):
            adapter = argv[i + 1]
            i += 2
        elif argv[i] == "--task" and i + 1 < len(argv):
            task = argv[i + 1]
            i += 2
        elif argv[i] == "--options" and i + 1 < len(argv):
            raw_options = argv[i + 1]
            i += 2
        else:
            i += 1

    try:
        options = json.loads(raw_options) if raw_options else {}
    except ValueError:
        options = {}

    return Supervisor(adapter_name=adapter, task=task, options=options).run()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
