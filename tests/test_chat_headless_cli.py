"""`luxe chat -p` / `luxe code -p` as a script sees them: real processes, real
pipes, against a fake model server on the loopback. An in-process runner cannot
prove that stdout is clean, because `luxe.chat.launch` moves file descriptor 1.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
ANSWER = "The answer is 42."
TIMEOUT_S = 60


@pytest.fixture
def server():
    """A model server that always answers ANSWER. `.requests` holds the chat
    request bodies, `.url` its address."""
    requests: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body: bytes, kind: str = "application/json", status: int = 200):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/v1/models":
                self._send(b'{"object": "list", "data": [{"id": "fake", "object": "model"}]}')
            else:
                self._send(b"{}", status=404)

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if self.path != "/v1/chat/completions":
                self._send(b"{}", status=404)
                return
            body = json.loads(raw)
            requests.append(body)
            usage = {"prompt_tokens": 10, "completion_tokens": 7, "total_tokens": 17}
            if not body.get("stream"):
                self._send(json.dumps({"model": "fake", "usage": usage, "choices": [
                    {"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": ANSWER}}]}).encode())
                return
            chunks = [{"choices": [{"index": 0, "delta": {"content": part},
                                    "finish_reason": None}]}
                      for part in (ANSWER[:6], ANSWER[6:])]
            chunks += [{"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                       {"choices": [], "usage": usage}]
            self._send(b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks)
                       + b"data: [DONE]\n\n", "text/event-stream")

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()
    yield SimpleNamespace(url=f"http://127.0.0.1:{httpd.server_address[1]}", requests=requests)
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def box(tmp_path, server):
    """A throwaway home, config, project and plain folder, and `run`."""
    home, project, plain = tmp_path / "home", tmp_path / "proj", tmp_path / "plain"
    for d in (home, project, plain):
        d.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    (project / "a.py").write_text("x = 1\n")
    config = tmp_path / "chat.yaml"
    config.write_text(f'omlx_base_url: "{server.url}"\n'
                      "models:\n  monolith: fake\n"
                      "roles:\n  monolith:\n    model_key: monolith\n    num_ctx: 32768\n")
    # Built from nothing, so no setting, key or home of the real user gets in.
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "PYTHONPATH": str(SRC),
           "LUXE_CONFIG": str(config), "LANG": "en_US.UTF-8"}

    def argv(command: str, *args: str, repo: Path | None = project) -> list[str]:
        return [sys.executable, "-m", "luxe.cli", command, "--repo", str(repo), *args]

    def run(command: str, *args: str, repo: Path = project, stdin=None, **extra_env):
        given = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
        return subprocess.run(argv(command, *args, repo=repo), env={**env, **extra_env},
                              cwd=plain, capture_output=True, text=True,
                              timeout=TIMEOUT_S, **given)

    return SimpleNamespace(run=run, argv=argv, env=env, home=home, project=project,
                           plain=plain)


def _only_result(stdout: str) -> dict:
    """`stdout` as the one `session.result` object it has to be."""
    lines = stdout.splitlines()
    assert len(lines) == 1, stdout
    result = json.loads(lines[0])
    assert result["type"] == "session.result"
    return result


# -- what reaches stdout -----------------------------------------------------

def test_stream_json_stdout_is_only_events(box):
    res = box.run("chat", "-p", "hi", "--output", "stream-json", LUXE_TOKEN_LOG_INTERVAL="1")
    assert res.returncode == 0, res.stderr
    events = [json.loads(line) for line in res.stdout.splitlines()]
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert events[0]["type"] == "session.started"
    assert events[-1]["type"] == "session.result"
    assert events[-1]["text"] == ANSWER
    assert "".join(e["text"] for e in events if e["type"] == "text.delta") == ANSWER
    # Both printers that used to own stdout are heard, on stderr.
    assert "[token-progress]" in res.stderr
    assert "indexed" in res.stderr


def test_json_stdout_is_one_object(box):
    res = box.run("code", "-p", "hi", "--output", "json", LUXE_TOKEN_LOG_INTERVAL="1")
    assert res.returncode == 0, res.stderr
    result = _only_result(res.stdout)
    assert (result["status"], result["exit_code"], result["text"]) == ("completed", 0, ANSWER)
    assert result["resumable"] is True


@pytest.mark.parametrize("output", [(), ("--output", "text")])
def test_text_stdout_is_the_answer(box, output):
    res = box.run("chat", "-p", "hi", *output, LUXE_TOKEN_LOG_INTERVAL="1")
    assert res.returncode == 0, res.stderr
    assert res.stdout == ANSWER + "\n"


def test_a_failed_turn_is_told_on_stderr_in_text_mode(box, server, tmp_path):
    config = tmp_path / "dead.yaml"
    config.write_text(Path(box.env["LUXE_CONFIG"]).read_text().replace(
        server.url, "http://127.0.0.1:9"))
    res = box.run("chat", "-p", "hi", "--config", str(config))
    assert res.returncode == 1, res.stderr
    assert res.stdout == ""
    assert "✗" in res.stderr


def test_a_child_does_not_hold_the_stream_open(box):
    """The private stdout is not inherited, so a leftover child process cannot
    keep a reader waiting for end-of-file."""
    code = ("import os, sys; from luxe.chat.launch import _claim_stdout; "
            "fd = _claim_stdout(); print('stray'); os.write(1, b'raw\\n'); "
            "os.system('echo child'); assert not os.get_inheritable(fd); "
            "os.write(fd, b'event')")
    res = subprocess.run([sys.executable, "-c", code], env=box.env, capture_output=True,
                         text=True, timeout=TIMEOUT_S)
    assert res.returncode == 0, res.stderr
    assert res.stdout == "event"
    assert sorted(res.stderr.split()) == ["child", "raw", "stray"]


# -- stdin -------------------------------------------------------------------

def test_an_open_stdin_does_not_hang(box):
    r, w = os.pipe()
    try:
        res = subprocess.run(box.argv("chat", "-p", "hi"), env=box.env, stdin=r,
                             capture_output=True, text=True, timeout=30)
    finally:
        os.close(r)
        os.close(w)
    assert (res.returncode, res.stdout) == (0, ANSWER + "\n"), res.stderr


def test_dash_reads_the_prompt_from_stdin(box, server):
    res = box.run("chat", "-p", "-", stdin="first line\nsecond née line\n")
    assert res.returncode == 0, res.stderr
    assert "first line\nsecond née line" in json.dumps(
        server.requests[-1]["messages"], ensure_ascii=False).replace("\\n", "\n")


def test_an_empty_prompt_is_a_usage_error(box, server):
    res = box.run("chat", "-p", "-", "--output", "json", stdin="\n")
    assert res.returncode == 2
    assert _only_result(res.stdout)["error"]["kind"] == "usage"
    assert not server.requests


def test_piping_without_p_is_still_the_line_repl(box, server):
    res = box.run("chat", "--keep-loaded", stdin="hi\n/quit\n")
    assert res.returncode == 0, res.stderr
    assert ANSWER in res.stdout
    assert "indexed" in res.stdout          # notices stay on stdout here
    assert server.requests


# -- refused before a turn ---------------------------------------------------

@pytest.mark.parametrize("prompt, flag", [
    ("/write", "--write"), ("/bash", "--bash"), ("/ctx 64K", "--ctx"),
    ("/plan a thing", "no flag")])
def test_slash_text_is_refused_and_names_the_flag(box, server, prompt, flag):
    res = box.run("chat", "-p", prompt, "--output", "json")
    assert res.returncode == 2
    assert flag in res.stderr
    result = _only_result(res.stdout)
    assert result["exit_code"] == 2 and flag in result["error"]["message"]
    assert not server.requests


def test_every_flag_named_for_a_slash_command_exists():
    from luxe.chat import commands
    from luxe.chat.launch import _FLAG_FOR
    from luxe.cli import main

    declared = {o for p in main.commands["chat"].params for o in p.opts}
    for name, text in _FLAG_FOR.items():
        assert name in commands._handlers()
        assert {w.strip(",") for w in text.split() if w.startswith("--")} <= declared


def test_ephemeral_resume_is_refused(box):
    res = box.run("chat", "-p", "hi", "--output", "json", "--ephemeral", "--resume", "abc")
    assert res.returncode == 2
    assert "--resume" in _only_result(res.stdout)["error"]["message"]


def test_ephemeral_leaves_no_session(box):
    res = box.run("chat", "-p", "hi", "--output", "json", "--ephemeral")
    assert res.returncode == 0, res.stderr
    assert _only_result(res.stdout)["resumable"] is False
    assert not (box.home / ".luxe" / "sessions").exists()


@pytest.mark.parametrize("output", ["json", "stream-json"])
def test_a_bad_resume_id(box, server, output):
    res = box.run("chat", "-p", "hi", "--output", output, "--resume", "no-such-session")
    assert res.returncode == 2, res.stderr
    result = json.loads(res.stdout.splitlines()[-1])
    assert result["type"] == "session.result"
    assert (result["exit_code"], result["error"]["kind"]) == (2, "bad_resume")
    assert not server.requests


def test_resume_chains_from_the_result(box, server):
    first = _only_result(box.run("chat", "-p", "remember teal", "--output", "json").stdout)
    res = box.run("chat", "-p", "again", "--output", "json", "--resume", first["session_id"])
    assert res.returncode == 0, res.stderr
    assert "remember teal" in json.dumps(server.requests[-1]["messages"])


def test_code_outside_a_project(box):
    res = box.run("code", "-p", "hi", "--output", "json", repo=box.plain)
    assert res.returncode == 2
    assert _only_result(res.stdout)["error"]["kind"] == "no_project"
    text = box.run("code", "-p", "hi", repo=box.plain)
    assert (text.returncode, text.stdout) == (2, "")
    assert "no project" in text.stderr


@pytest.mark.parametrize("args, said", [
    (("--config", "missing.yaml"), "missing.yaml"),
    (("--backend", "nowhere"), "nowhere"),
    (("--guard", "missing.json"), "--guard"),
    (("--mcp", "nowhere"), "nowhere")])
def test_bad_setup_ends_with_a_result(box, args, said):
    res = box.run("chat", "-p", "hi", "--output", "json", *args)
    assert res.returncode == 2, res.stderr
    result = _only_result(res.stdout)
    assert result["exit_code"] == 2 and said in result["error"]["message"]


@pytest.mark.parametrize("output", ["json", "stream-json"])
def test_a_busy_repo(box, server, monkeypatch, output):
    from luxe.locks import acquire_repo_lock, lock_dir

    monkeypatch.setenv("HOME", box.env["HOME"])
    assert lock_dir().is_relative_to(box.home)      # never the real ~/.luxe
    with acquire_repo_lock(box.project, "test-holder"):
        res = box.run("chat", "-p", "hi", "--output", output)
    assert res.returncode == 3, res.stderr
    result = _only_result(res.stdout)
    assert (result["exit_code"], result["error"]["kind"]) == (3, "locked")
    assert "test-holder" in result["error"]["message"]
    assert not server.requests


@pytest.mark.parametrize("args, said", [
    (("--output", "json"), "-p"), (("--bash",), "--write"),
    (("-p", "hi", "--bash"), "--write"),
    (("-p", "hi", "--write", "--mcp", "x", "--mcp-only"), "--mcp-only")])
def test_flags_that_do_not_go_together(box, args, said):
    res = box.run("chat", *args)
    assert (res.returncode, res.stdout) == (2, "")
    assert said in res.stderr


# -- --write and --bash ------------------------------------------------------

@pytest.mark.parametrize("flags, typed", [
    ((), ""), (("--write",), "/write\n"), (("--write", "--bash"), "/write\n/bash\n")])
def test_flags_offer_what_the_slash_commands_offer(box, server, flags, typed):
    res = box.run("chat", "-p", "hi", *flags)
    assert res.returncode == 0, res.stderr
    by_flag = server.requests[-1]["tools"]
    server.requests.clear()
    res = box.run("chat", "--keep-loaded", stdin=f"{typed}hi\n/quit\n")
    assert res.returncode == 0, res.stderr
    assert by_flag == server.requests[-1]["tools"]      # descriptions included
    assert ("write_file" in {t["function"]["name"] for t in by_flag}) is bool(flags)


def test_code_takes_bash_without_write(box, server):
    assert box.run("code", "-p", "hi", "--bash").returncode == 0
    by_code = server.requests[-1]["tools"]
    assert box.run("chat", "-p", "hi", "--write", "--bash").returncode == 0
    assert by_code == server.requests[-1]["tools"]
