import ast
import io
import json
import subprocess
import sys
import sysconfig
import threading
from pathlib import Path

import pytest
from continuum.agent.supervisor import Supervisor, Wire, load_adapter

SUPERVISOR_PATH = Path(
    __import__("continuum.agent.supervisor", fromlist=["x"]).__file__
)


class FakeStdin:
    """Feeds pre-scripted lines, then blocks until the test releases it."""

    def __init__(self, lines):
        self._lines = list(lines)
        self._done = threading.Event()

    def readline(self):
        if self._lines:
            return self._lines.pop(0)
        self._done.wait(timeout=2)
        return ""  # EOF


def run_supervisor(inbound, adapter="echo", task=""):
    """Drive a supervisor with scripted input, return the frames it emitted."""
    out = io.StringIO()
    wire = Wire(stdin=FakeStdin(inbound), stdout=out)
    Supervisor(adapter_name=adapter, task=task, wire=wire).run()
    return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


def kinds(frames):
    return [f.get("kind") for f in frames if f.get("t") == "event"]


def texts(frames):
    return [
        f["payload"].get("text")
        for f in frames
        if f.get("t") == "event" and f.get("kind") == "agent.message"
    ]


# -- the stdlib-only constraint -----------------------------------------


def test_supervisor_imports_nothing_outside_the_standard_library():
    """The constraint that keeps it runnable in arbitrary user images.

    If this fails, the supervisor has grown a dependency and will break on the
    first image that lacks it. Move the code to continuum-server instead.
    """
    tree = ast.parse(SUPERVISOR_PATH.read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module.split(".")[0])

    stdlib = set(sys.stdlib_module_names)
    assert imported - stdlib - {"__future__"} == set()


def test_supervisor_is_a_single_self_contained_file():
    """It gets copied into a sandbox on its own, so it must not need siblings."""
    tree = ast.parse(SUPERVISOR_PATH.read_text())
    relative = [
        n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.level > 0
    ]
    assert relative == [], "supervisor.py must have no relative imports"


def test_supervisor_runs_as_a_standalone_script(tmp_path):
    """Copy the file somewhere with no continuum package and run it."""
    lone = tmp_path / "supervisor.py"
    lone.write_bytes(SUPERVISOR_PATH.read_bytes())
    proc = subprocess.run(
        [sys.executable, str(lone), "--adapter", "echo", "--task", "hello"],
        input='{"t":"input","text":"exit"}\n',
        capture_output=True,
        text=True,
        timeout=30,
        cwd=tmp_path,
        env={"PATH": sysconfig.get_path("scripts"), "HOME": str(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr
    frames = [json.loads(x) for x in proc.stdout.splitlines() if x.strip()]
    assert frames[0]["t"] == "ready"
    assert frames[-1] == {"t": "done", "ok": True, "error": None}


# -- protocol behaviour --------------------------------------------------


def test_ready_frame_comes_first():
    frames = run_supervisor(['{"t":"shutdown"}\n'])
    assert frames[0]["t"] == "ready"
    assert frames[0]["adapter"] == "echo"


def test_echo_adapter_reports_progress_on_its_task():
    frames = run_supervisor(['{"t":"input","text":"exit"}\n'], task="build the thing")
    said = texts(frames)
    assert said[0] == "working on: build the thing"
    assert "step 1 done" in said
    assert kinds(frames).count("agent.thinking") == 3


def test_input_is_echoed_back():
    frames = run_supervisor(
        ['{"t":"input","text":"hello there"}\n', '{"t":"input","text":"quit"}\n']
    )
    assert "echo: hello there" in texts(frames)


def test_done_frame_closes_the_session():
    frames = run_supervisor(['{"t":"input","text":"done"}\n'])
    assert frames[-1]["t"] == "done"
    assert frames[-1]["ok"] is True


def test_shutdown_stops_a_waiting_adapter():
    frames = run_supervisor(['{"t":"shutdown"}\n'])
    assert frames[-1]["t"] == "done"
    assert frames[-1]["ok"] is True


def test_malformed_frame_does_not_kill_the_session():
    """A garbled line on the wire must not take the agent down with it."""
    frames = run_supervisor(["not json at all\n", '{"t":"input","text":"exit"}\n'])
    assert frames[-1]["ok"] is True


def test_adapter_failure_is_reported_as_an_event_and_a_done_frame():
    class Boom:
        name = "boom"

        def __init__(self, options=None):
            pass

        def run(self, ctx):
            raise RuntimeError("kaboom")

    from continuum.agent import supervisor as mod

    mod.ADAPTERS["boom"] = Boom
    try:
        frames = run_supervisor(['{"t":"shutdown"}\n'], adapter="boom")
    finally:
        del mod.ADAPTERS["boom"]

    assert "session.failed" in kinds(frames)
    assert frames[-1] == {"t": "done", "ok": False, "error": "kaboom"}


def test_model_calls_go_out_to_the_gateway_not_to_a_provider():
    """The sandbox holds no keys: it asks the control plane instead.

    This is what lets an environment run with `--network none` and still
    use an LLM.
    """
    out = io.StringIO()
    captured = {}

    class Stdin:
        def __init__(self):
            self.stage = 0

        def readline(self):
            if self.stage == 0:
                self.stage = 1
                # Wait for the supervisor to emit its model request, then
                # answer it with the id it asked under.
                for _ in range(200):
                    for line in out.getvalue().splitlines():
                        frame = json.loads(line)
                        if frame.get("t") == "model" and "role" in frame:
                            captured.update(frame)
                            return (
                                json.dumps(
                                    {"t": "model", "id": frame["id"], "ok": True,
                                     "text": "a considered reply"}
                                )
                                + "\n"
                            )
                    threading.Event().wait(0.01)
            return ""

    wire = Wire(stdin=Stdin(), stdout=out)
    Supervisor(adapter_name="llm", task="say something", wire=wire).run()

    frames = [json.loads(x) for x in out.getvalue().splitlines() if x.strip()]
    assert captured.get("role") == "planner"
    assert captured["messages"][-1] == {"role": "user", "content": "say something"}
    assert "a considered reply" in texts(frames)


def test_model_failure_surfaces_to_the_user():
    out = io.StringIO()

    class Stdin:
        def __init__(self):
            self.stage = 0

        def readline(self):
            if self.stage == 0:
                self.stage = 1
                for _ in range(200):
                    for line in out.getvalue().splitlines():
                        frame = json.loads(line)
                        if frame.get("t") == "model" and "role" in frame:
                            return (
                                json.dumps(
                                    {"t": "model", "id": frame["id"], "ok": False,
                                     "error": "no credentials"}
                                )
                                + "\n"
                            )
                    threading.Event().wait(0.01)
            return ""

    Supervisor(adapter_name="llm", task="hi", wire=Wire(stdin=Stdin(), stdout=out)).run()
    frames = [json.loads(x) for x in out.getvalue().splitlines() if x.strip()]
    assert any("no credentials" in (t or "") for t in texts(frames))


# -- adapter loading -----------------------------------------------------


def test_builtin_adapters_load():
    assert load_adapter("echo").name == "echo"
    assert load_adapter("llm").name == "llm"


def test_unknown_adapter_says_what_is_available():
    with pytest.raises(ValueError, match="built in: echo, llm"):
        load_adapter("nope")


def test_third_party_adapter_loads_by_module_path():
    adapter = load_adapter("continuum.agent.supervisor:EchoAdapter")
    assert adapter.name == "echo"
