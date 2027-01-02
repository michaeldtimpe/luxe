"""SIGINT and SIGTERM against a real `luxe chat -p` process, in each phase of a
run, with a fake model server that can go silent or answer slowly.

The grace period is the module constant `headless.CANCEL_GRACE_S`. `SHIM` sets
it in the child process, so the product has no knob for it, and says on stderr
when the handlers are on."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from luxe.chat import headless
from luxe.chat.headless import CancelSignals
from tests.test_chat_headless_cli import ANSWER, TIMEOUT_S, _only_result, box  # noqa: F401

SHIM = ("import sys; import luxe.chat.headless as h; "
        "h.CANCEL_GRACE_S = float(sys.argv.pop(1)); on = h.CancelSignals.install; "
        "h.CancelSignals.install = lambda s: (on(s), print('HANDLERS ON', "
        "file=sys.stderr, flush=True)); from luxe.cli import main; main()")
LONG = 60.0         # a grace no test waits for
PROMPT_S = 6.0      # "at once", with room for a loaded CI host
SIGNALS = [(signal.SIGINT, 130), (signal.SIGTERM, 143)]


@pytest.fixture
def server():
    """Overrides the one `box` uses. `.script` holds one behaviour per chat
    request ("silent", "slow" or ("bash", command)); past its end, and with no
    script, the answer is ANSWER. `.asked` is set by the first chat request,
    `.listed` by the first catalog request, which waits while `.slow_list`."""
    release = threading.Event()
    state = SimpleNamespace(script=[], asked=threading.Event(), listed=threading.Event(),
                            slow_list=False, requests=[])

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _start(self, kind: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.end_headers()
            self.wfile.flush()

        def _chunk(self, delta: dict, finish: str | None = None) -> None:
            body = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            self.wfile.write(b"data: " + json.dumps(body).encode() + b"\n\n")
            self.wfile.flush()

        def do_GET(self):
            state.listed.set()
            if state.slow_list:
                release.wait(TIMEOUT_S)
            try:
                self._start("application/json")
                self.wfile.write(b'{"object": "list", "data": [{"id": "fake", "object": "model"}]}')
            except OSError:
                pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            state.requests.append(json.loads(raw))
            act = state.script.pop(0) if state.script else "answer"
            try:
                self._start("text/event-stream")
                state.asked.set()
                if act == "silent":
                    release.wait(TIMEOUT_S)
                elif act == "slow":
                    for i in range(600):
                        self._chunk({"content": f"word{i} "})
                        if release.wait(0.1):
                            return
                elif act == "answer":
                    self._chunk({"content": ANSWER})
                    self._chunk({}, "stop")
                else:
                    self._chunk({"tool_calls": [{
                        "index": 0, "id": "c1", "type": "function", "function": {
                            "name": "bash", "arguments": json.dumps({"command": act[1]})}}]})
                    self._chunk({}, "tool_calls")
                self.wfile.write(b"data: [DONE]\n\n")
            except OSError:         # the client left
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()
    state.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield state
    release.set()
    httpd.shutdown()
    httpd.server_close()


def _processes() -> dict[int, tuple[int, str]]:
    """pid -> (parent, command), without zombies."""
    out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,stat=,args="],
                         capture_output=True, text=True, check=True).stdout
    rows = (line.split(None, 3) for line in out.splitlines())
    return {int(r[0]): (int(r[1]), r[3] if len(r) > 3 else "") for r in rows
            if not r[2].startswith("Z")}


def _descendants(pid: int) -> dict[int, str]:
    table, found, todo = _processes(), {}, [pid]
    while todo:
        parent = todo.pop()
        for p, (pp, cmd) in table.items():
            if pp == parent and p not in found:
                found[p] = cmd
                todo.append(p)
    return found


class Run:
    """A `-p` run whose stdout is read line by line as it comes."""

    def __init__(self, box, *args: str, grace: float = LONG, output: str = "stream-json",  # noqa: F811
                 prompt: str = "hi", stdin=subprocess.DEVNULL) -> None:
        argv = box.argv("chat", "-p", prompt, "--output", output, *args)
        assert argv[1:3] == ["-m", "luxe.cli"]
        self._stderr = box.plain.parent / "stderr.txt"
        with open(self._stderr, "w") as err:
            self.proc = subprocess.Popen(
                [argv[0], "-c", SHIM, str(grace), *argv[3:]], env=box.env, cwd=box.plain,
                stdin=stdin, stdout=subprocess.PIPE, stderr=err, text=True)
        self.lines: list[str] = []
        self.children: dict[int, str] = {}
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        for line in self.proc.stdout:
            self.lines.append(line)

    def said(self) -> str:
        return self._stderr.read_text()

    def wait_for(self, ready) -> None:
        deadline = time.monotonic() + 30
        while not ready():
            assert self.proc.poll() is None and time.monotonic() < deadline, self.said()
            time.sleep(0.02)

    def saw(self, kind: str):
        return lambda: any(f'"type": "{kind}"' in line for line in self.lines)

    def signal(self, signum: int) -> float:
        self.children.update(_descendants(self.proc.pid))
        self.proc.send_signal(signum)
        return time.monotonic()

    def finish(self) -> list[dict]:
        self.proc.wait(timeout=30)
        self._reader.join(10)
        alive = _processes()
        assert not {p: c for p, c in self.children.items() if p in alive}
        return [json.loads(line) for line in self.lines]


@pytest.fixture
def start(box):  # noqa: F811
    runs = []

    def _start(*args, **kw) -> Run:
        runs.append(Run(box, *args, **kw))
        return runs[-1]

    yield _start
    for run in runs:
        if run.proc.poll() is None:         # only after a failed assertion
            for pid in _descendants(run.proc.pid):
                os.kill(pid, signal.SIGKILL)
            run.proc.kill()
        run.proc.wait()


def _check_interrupted(run: Run, events: list[dict], code: int, *, turn: bool = True) -> dict:
    assert run.proc.returncode == code, run.said()
    result = events[-1]
    assert (result["type"], result["exit_code"], result["status"]) == (
        "session.result", code, "interrupted")
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    completed = [e["status"] for e in events if e["type"] == "turn.completed"]
    assert completed == (["interrupted"] if turn else [])
    return result


def _transcript(box) -> list[dict]:  # noqa: F811
    files = list((box.home / ".luxe" / "sessions").rglob("*.jsonl"))
    return [json.loads(line) for f in files for line in f.read_text().splitlines()]


# -- during a turn -----------------------------------------------------------

@pytest.mark.parametrize("signum, code", SIGNALS)
def test_during_a_token_stream(box, server, start, signum, code):  # noqa: F811
    server.script = ["slow"]
    run = start()
    run.wait_for(run.saw("text.delta"))
    sent = run.signal(signum)
    events = run.finish()
    assert time.monotonic() - sent < PROMPT_S       # the grace is LONG
    result = _check_interrupted(run, events, code)
    assert result["text"].startswith("word0") and result["resumable"] is True
    saved = [r for r in _transcript(box) if r.get("interrupted")]
    assert [r["kind"] for r in saved] == ["assistant"]
    assert saved[0]["text"].strip() == result["text"].strip()


@pytest.mark.parametrize("signum, code", SIGNALS)
def test_once_during_a_silent_prefill(box, server, start, signum, code):  # noqa: F811
    server.script = ["silent"]
    run = start(grace=1.0)
    run.wait_for(server.asked.is_set)
    sent = run.signal(signum)
    events = run.finish()
    assert 1.0 <= time.monotonic() - sent < 1.0 + PROMPT_S
    _check_interrupted(run, events, code)
    assert [r["kind"] for r in _transcript(box) if r.get("interrupted")] == ["assistant"]


@pytest.mark.parametrize("signum, code", SIGNALS)
def test_twice_during_a_silent_prefill(server, start, signum, code):
    server.script = ["silent"]
    run = start()
    run.wait_for(server.asked.is_set)
    sent = run.signal(signum)
    time.sleep(0.3)         # two pending signals of one kind would merge
    assert run.proc.poll() is None
    run.signal(signum)
    events = run.finish()
    assert time.monotonic() - sent < PROMPT_S
    _check_interrupted(run, events, code)


def test_the_first_signal_names_the_exit_code(server, start):
    server.script = ["silent"]
    run = start()
    run.wait_for(server.asked.is_set)
    run.signal(signal.SIGTERM)
    time.sleep(0.3)
    run.signal(signal.SIGINT)
    _check_interrupted(run, run.finish(), 143)


@pytest.mark.parametrize("signum, code, times", [
    (signal.SIGINT, 130, 1), (signal.SIGTERM, 143, 1), (signal.SIGINT, 130, 2)])
def test_during_a_bash_call(server, start, signum, code, times):
    """Twice: the second must not cut off the runner that kills the command."""
    server.script = [("bash", "sleep 30; echo done")]
    run = start("--write", "--bash", "--approve", "off")
    run.wait_for(lambda: any("sleep 30" in c for c in _descendants(run.proc.pid).values()))
    sent = run.signal(signum)
    if times == 2:
        time.sleep(0.02)
        run.proc.send_signal(signum)
    assert any("sleep 30" in c for c in run.children.values())
    events = run.finish()
    assert time.monotonic() - sent < PROMPT_S
    _check_interrupted(run, events, code)
    assert [e["ok"] for e in events if e["type"] == "tool.completed"] == [False]
    assert len(server.requests) == 1


def test_an_ephemeral_run_leaves_nothing(box, server, start):  # noqa: F811
    server.script = ["slow"]
    run = start("--ephemeral")
    run.wait_for(run.saw("text.delta"))
    run.signal(signal.SIGINT)
    assert _check_interrupted(run, run.finish(), 130)["resumable"] is False
    assert not (box.home / ".luxe" / "sessions").exists()


def test_json_mode_is_still_one_object(server, start):
    server.script = ["silent"]
    run = start(grace=0.3, output="json")
    run.wait_for(server.asked.is_set)
    run.signal(signal.SIGTERM)
    run.finish()
    assert run.proc.returncode == 143
    assert _only_result("".join(run.lines))["status"] == "interrupted"


# -- during startup ----------------------------------------------------------

@pytest.mark.parametrize("signum, code", SIGNALS)
def test_while_waiting_for_the_model_list(box, server, start, signum, code):  # noqa: F811
    """The repo is locked by now, and there is no turn yet. The unload asks the
    same silent server, so the grace has to end that wait as well."""
    server.slow_list = True
    run = start(grace=0.5)
    run.wait_for(server.listed.is_set)
    sent = run.signal(signum)
    events = run.finish()
    assert time.monotonic() - sent < PROMPT_S
    _check_interrupted(run, events, code, turn=False)
    server.slow_list = False
    again = box.run("chat", "-p", "hi", "--output", "json")
    assert again.returncode == 0, again.stderr


def test_while_reading_the_prompt_from_stdin(server, start):
    """Before config, index and lock: `_run_one_shot` itself ends the stream."""
    run = start(prompt="-", stdin=subprocess.PIPE)
    run.wait_for(lambda: "HANDLERS ON" in run.said())
    run.signal(signal.SIGINT)
    _check_interrupted(run, run.finish(), 130, turn=False)
    run.proc.stdin.close()
    assert not server.requests


def test_while_an_mcp_server_connects(box, server, start, tmp_path):  # noqa: F811
    """One that never answers: it is stopped, and the lock is released."""
    script, config = tmp_path / "mute.py", tmp_path / "mcp.yaml"
    script.write_text("import time\ntime.sleep(60)\n")
    config.write_text(json.dumps({"client": {"servers": [
        {"name": "mute", "command": sys.executable, "args": [str(script)]}]}}))
    run = start("--mcp", "mute", "--mcp-config", str(config))
    run.wait_for(lambda: any("mute.py" in c for c in _descendants(run.proc.pid).values()))
    sent = run.signal(signal.SIGTERM)
    events = run.finish()
    assert any("mute.py" in c for c in run.children.values())
    assert time.monotonic() - sent < PROMPT_S + 3
    _check_interrupted(run, events, 143, turn=False)
    assert box.run("chat", "-p", "hi").returncode == 0


# -- the phases, without a process -------------------------------------------

@pytest.fixture
def signals(monkeypatch):
    """Handlers called directly; `.armed` records the timer instead of setting it."""
    s = CancelSignals(grace_s=5.0)
    s.armed = []
    monkeypatch.setattr(s, "_arm", s.armed.append)
    return s


def test_nothing_is_raised_while_the_transcript_is_written(signals):
    token = headless.CancelToken()
    signals.begin_turn(token)
    signals._on_signal(signal.SIGINT, None)
    assert token.requested and signals.armed == [5.0]
    signals.enter(CancelSignals.SETTLING)
    assert signals.armed[-1] == 5.0                 # a fresh grace, not the rest
    signals._on_signal(signal.SIGINT, None)
    signals.hold()
    signals._on_signal(signal.SIGINT, None)
    signals._on_alarm(signal.SIGALRM, None)


def test_a_signal_during_held_startup_work_waits_for_its_end(signals):
    with pytest.raises(headless.ChatCancelled):
        with signals.held():
            signals._on_signal(signal.SIGTERM, None)
            done = True
    assert done and signals.exit_code == 143


def test_a_raise_waits_for_the_event_writer(signals):
    lock = threading.Lock()
    signals._writer = SimpleNamespace(_lock=lock)
    with lock:
        signals._on_signal(signal.SIGINT, None)
        assert signals.armed[-1] == headless._DEFER_S
    with pytest.raises(headless.ChatCancelled):
        signals._on_alarm(signal.SIGALRM, None)


def test_the_interactive_path_installs_no_handler(monkeypatch):
    from luxe.chat import launch

    before = [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGALRM)]
    monkeypatch.setattr(launch, "_run_session", lambda **kw: 0)
    launch._run_interactive()
    assert before == [signal.getsignal(s) for s in
                      (signal.SIGINT, signal.SIGTERM, signal.SIGALRM)]
