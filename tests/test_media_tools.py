"""Chat's read tools for images and PDFs: who is offered them, and the look call.

Hermetic: the model is a fake backend that records its request, the browser page
is a fake, and `pdftoppm` / `tesseract` are small scripts on a temp PATH.
The PDF text and image metadata tests are in `test_media_files.py`.
"""

from __future__ import annotations

import base64
import json
import struct
import sys
import tempfile
import zlib
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from luxe.agents import prompts
from luxe.cancel import CancelToken, ChatCancelled
from luxe.chat import modelcaps, repl
from luxe.chat import slots as slots_mod
from luxe.chat import turn as turn_mod
from luxe.chat.session import ChatSession
from luxe.config import PipelineConfig, RoleConfig
from luxe.media import tools as media
from luxe.memory import session as session_store
from luxe.tools import fs
from luxe.tools.base import dispatch_tool
from luxe.web import page as page_mod
from luxe.web import tools as web_tools_mod

LOCAL = "http://127.0.0.1:8000"
LOOKS = {"view_image", "view_pdf_page"}
TEXTS = {"read_pdf", "ocr_image", "ocr_pdf_page", "image_info"}


def png(width=4, height=3) -> bytes:
    """A small valid PNG, made without Pillow."""
    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data)))
    rows = b"".join(b"\0" + b"\x80\x40\x20" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    """Own caches, own temp directory, a repo root, the default read budget."""
    modelcaps.reset_cache()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(fs, "_REPO_ROOT", repo.resolve())
    monkeypatch.setattr(fs, "_READ_BUDGET", None)
    yield
    modelcaps.reset_cache()


@pytest.fixture()
def repo(tmp_path):
    return tmp_path / "repo"


def leftovers(tmp_path) -> list[str]:
    return [p.name for p in (tmp_path / "scratch").iterdir()
            if p.name.startswith("luxe-media-")]


class FakeBackend:
    """Records chat calls; serves a `/v1/models` catalog."""

    records: list = []

    def __init__(self, base_url=LOCAL, model="Champ", **_kw):
        self.base_url, self.model = base_url, model
        self.calls: list[dict] = []
        self.catalog_calls = 0
        self.reply = "A red square."
        self.finish_reason = "stop"
        self.error: BaseException | None = None

    def unload_all_loaded(self, *, except_for=None):
        return {}

    def thermal_guard(self, *a, **k):
        return True

    def list_models_full(self, timeout_s=None):
        self.catalog_calls += 1
        self.catalog_timeout = timeout_s
        if isinstance(self.records, Exception):
            raise self.records
        return self.records

    def chat(self, messages, **kw):
        self.calls.append({"messages": messages, **kw})
        if self.error is not None:
            raise self.error
        if kw.get("on_token"):
            kw["on_token"]("A")
        return SimpleNamespace(text=self.reply, finish_reason=self.finish_reason)


# --- vision capability -------------------------------------------------------

@pytest.mark.parametrize("record,state", [
    ({"id": "M", "model_type": "vlm"}, modelcaps.SUPPORTED),
    ({"id": "M", "model_type": "llm"}, modelcaps.UNSUPPORTED),
    ({"id": "M"}, modelcaps.UNKNOWN),
    ({"id": "other", "model_type": "vlm"}, modelcaps.UNKNOWN),
])
def test_vision_comes_from_the_catalog_record(record, state):
    backend = FakeBackend(model="M")
    backend.records = [record]
    cap = modelcaps.vision_for_model(backend, "M", engine="omlx")
    assert cap.state == state
    assert cap.usable is (state == modelcaps.SUPPORTED)


@pytest.mark.parametrize("engine,url", [
    ("openrouter", "https://example.com/api"),
    ("openrouter", LOCAL),
    ("something-new", LOCAL),
    ("", LOCAL),
    ("omlx", "http://100.64.0.5:8000"),
    ("omlx", "http://bighost:8000"),
])
def test_an_endpoint_off_this_machine_never_gets_an_image(engine, url):
    backend = FakeBackend(base_url=url, model="M")
    backend.records = [{"id": "M", "model_type": "vlm"}]
    modelcaps.note_catalog(url, backend.records)
    cap = modelcaps.vision_for_model(backend, "M", engine=engine)
    assert not cap.usable and cap.reason
    assert backend.catalog_calls == 0


def test_vision_is_asked_once_and_bounded():
    backend = FakeBackend(model="M")
    backend.records = [{"id": "M", "model_type": "vlm"}]
    for _ in range(3):
        assert modelcaps.vision_for_model(backend, "M", engine="omlx").usable
    assert backend.catalog_calls == 1
    assert backend.catalog_timeout and backend.catalog_timeout <= 10


def test_a_failed_probe_is_unknown_and_tried_again_later(monkeypatch):
    backend = FakeBackend(model="M")
    backend.records = OSError("down")
    now = [1000.0]
    monkeypatch.setattr(modelcaps.time, "monotonic", lambda: now[0])
    assert not modelcaps.vision_for_model(backend, "M", engine="omlx").usable
    assert not modelcaps.vision_for_model(backend, "M", engine="omlx").usable
    assert backend.catalog_calls == 1        # not once per turn
    backend.records = [{"id": "M", "model_type": "vlm"}]
    now[0] += modelcaps.VISION_RETRY_S + 1
    assert modelcaps.vision_for_model(backend, "M", engine="omlx").usable


def test_vision_says_nothing_about_tools():
    modelcaps.note_catalog(LOCAL, [{"id": "M", "model_type": "vlm"}])
    assert (LOCAL, "M") not in modelcaps._cache


# --- what a turn offers ------------------------------------------------------

@pytest.fixture()
def programs(monkeypatch):
    """Which external programs and libraries exist, without looking."""
    have = {"pdftoppm", "pdftotext", "tesseract"}
    libs = {"PIL", "pypdf"}
    monkeypatch.setattr(media, "_which",
                        lambda name: f"/opt/{name}" if name in have else None)
    monkeypatch.setattr(media, "_importable", lambda name: name in libs)
    return SimpleNamespace(have=have, libs=libs)


@pytest.fixture()
def surface(monkeypatch, tmp_path, programs):
    """`surface(model_type=…, engine=…)` -> (defs by name, fns) of one turn."""
    monkeypatch.setattr(slots_mod, "Backend", FakeBackend)
    from luxe.web import browser
    monkeypatch.setattr(browser, "availability",
                        lambda: browser.Availability(ok=True))
    seen: dict = {}
    monkeypatch.setattr(turn_mod, "run_single",
                        lambda *a, **k: seen.update(k))

    def build(*, model_type="vlm", engine="omlx", url=LOCAL, plan_mode=False,
              research=False, tools=None, **flags):
        modelcaps.reset_cache()
        rec = {"id": "Champ"}
        if model_type:
            rec["model_type"] = model_type
        monkeypatch.setattr(FakeBackend, "records", [rec])
        cfg = PipelineConfig(
            models={"monolith": "Champ"},
            roles={"monolith": RoleConfig(model_key="monolith", tools=tools)},
            backends={"here": {"base_url": url, "engine": engine,
                               "default": True}})
        session = ChatSession(repo_path=str(tmp_path / "repo"), **flags)
        session.session_id = session_store.new_session(
            repo_path=str(tmp_path / "repo"), project_hash="h",
            slot_models={}).session_id
        prep = repl.prepare_turn("hi", session, slots_mod.SlotManager(cfg), cfg,
                                 frozenset(), lambda m: "review",
                                 plan_mode=plan_mode, research=research)
        prep.call(lambda tc: None, None, None)
        return {d.name: d for d in seen["extra_tool_defs"]}, seen["extra_tool_fns"]
    return build


def test_a_vision_model_gets_every_tool_without_write(surface):
    defs, fns = surface()
    assert LOOKS | TEXTS <= set(defs)
    assert LOOKS | TEXTS <= set(fns)


@pytest.mark.parametrize("flags", [
    {"plan_mode": True}, {"research": True}, {"write_enabled": True}])
def test_they_are_read_tools_in_every_kind_of_turn(surface, flags):
    assert LOOKS | TEXTS <= set(surface(**flags)[0])


@pytest.mark.parametrize("flags", [
    {"model_type": "llm"}, {"model_type": ""},
    {"engine": "openrouter", "url": "https://example.com/api"},
    {"url": "http://100.64.0.5:8000"}])
def test_without_local_vision_only_the_text_tools_are_offered(surface, flags):
    defs, fns = surface(**flags)
    assert not LOOKS & set(defs) and not LOOKS & set(fns)
    assert TEXTS <= set(defs)


def test_mcp_only_has_none_of_them(surface):
    defs, fns = surface(mcp_only=True)
    assert not (LOOKS | TEXTS) & (set(defs) | set(fns))


def test_an_empty_tool_list_means_no_file_access_here_either(surface):
    defs, fns = surface(tools=[], web_enabled=True)
    assert not (LOOKS | TEXTS) & (set(defs) | set(fns))
    assert defs["web_page"].parameters == web_tools_mod._PAGE_PARAMS


def test_never_in_the_shared_tool_tables():
    from luxe.agents import single
    defs, fns = single._build_full_tool_surface(frozenset(), None)
    assert "read_file" in fns
    assert not (LOOKS | TEXTS) & ({d.name for d in defs} | set(fns)
                                  | set(fs.READ_ONLY_FNS) | set(fs.MUTATION_FNS))


@pytest.mark.parametrize("gone,missing", [
    ("tesseract", {"ocr_image", "ocr_pdf_page"}),
    ("pdftoppm", {"view_pdf_page", "ocr_pdf_page"}),
    ("PIL", {"image_info"}),
    ("pypdf", set()),                       # pdftotext reads the text instead
    ("pypdf pdftotext", {"read_pdf"}),
])
def test_a_missing_program_withholds_its_tools(surface, programs, gone, missing):
    for name in gone.split():
        programs.have.discard(name)
        programs.libs.discard(name)
    defs, fns = surface()
    assert (LOOKS | TEXTS) - set(defs) == missing
    assert (LOOKS | TEXTS) - set(fns) == missing


def test_look_is_an_action_of_web_page_only_with_web_and_vision(surface):
    assert "web_page" not in surface()[0]
    with_look = surface(web_enabled=True)[0]["web_page"]
    assert "look" in with_look.parameters["properties"]["action"]["enum"]
    assert "question" in with_look.parameters["properties"]
    plain = surface(web_enabled=True, model_type="llm")[0]["web_page"]
    assert plain.description == web_tools_mod._PAGE_DESC
    assert plain.parameters == web_tools_mod._PAGE_PARAMS
    assert "look" not in json.dumps(plain.to_openai())


def test_a_look_is_not_a_page_load_in_research(surface, monkeypatch):
    monkeypatch.setattr(page_mod, "_SESSION", page_mod.PageSession(
        launch=lambda: (_Closer(), _Closer(), _Page())))
    _defs, fns = surface(web_enabled=True, research=True)
    for _ in range(30):
        out, err = fns["web_page"]({"action": "look", "question": "?"})
        assert "budget" not in (err or "")
    page_mod.close_session()


# --- the look call -----------------------------------------------------------

@pytest.fixture()
def backend():
    return FakeBackend()


@pytest.fixture()
def fns(backend, programs):
    programs.libs.discard("PIL")
    return media.media_tools(look=media.make_look(backend))[1]


def test_the_look_request(repo, backend, fns):
    (repo / "a.png").write_bytes(png())
    out, err = fns["view_image"]({"path": "a.png", "question": "What colour?"})
    assert err is None
    (call,) = backend.calls
    assert call["temperature"] == 0 and not call.get("tools")
    assert 0 < call["max_tokens"] <= 4000
    system, user = call["messages"]
    assert system == {"role": "system", "content": prompts.LOOK_SYSTEM}
    text, image = user["content"]
    assert text == {"type": "text", "text": "What colour?"}
    assert image["type"] == "image_url"
    url = image["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == png()
    assert out == f"{prompts.IMAGE_TEXT_NOTE}\nA red square."


def test_the_question_defaults_to_a_description(repo, backend, fns):
    (repo / "a.png").write_bytes(png())
    fns["view_image"]({"path": "a.png"})
    text = backend.calls[0]["messages"][1]["content"][0]["text"]
    assert text == prompts.LOOK_DEFAULT_QUESTION and "text" in text


def test_a_failed_look_is_an_error_without_image_data(repo, backend, fns):
    (repo / "a.png").write_bytes(png())
    blob = base64.b64encode(png(50, 50) * 8).decode()
    backend.error = RuntimeError(f'HTTP 400: {{"input": "data:image/png;base64,{blob}"}}')
    out, err = fns["view_image"]({"path": "a.png"})
    assert out == "" and "HTTP 400" in err
    assert blob[:40] not in err and len(err) < 600


def test_an_empty_answer_is_an_error(repo, backend, fns):
    (repo / "a.png").write_bytes(png())
    backend.reply, backend.finish_reason = "", "length"
    out, err = fns["view_image"]({"path": "a.png"})
    assert out == "" and "no answer" in err


def test_leaked_reasoning_is_dropped_and_a_cut_answer_says_so(repo, backend, fns):
    (repo / "a.png").write_bytes(png())
    backend.reply, backend.finish_reason = "hmm</think>Blue.", "length"
    out, _ = fns["view_image"]({"path": "a.png"})
    assert "hmm" not in out and "Blue." in out and "cut off" in out


def test_a_cancelled_turn_stops_the_look(repo, backend, programs):
    programs.libs.discard("PIL")
    (repo / "a.png").write_bytes(png())
    cancel = CancelToken(requested=True)
    fn = media.media_tools(look=media.make_look(backend, cancel=cancel),
                           cancel=cancel)[1]["view_image"]
    with pytest.raises(ChatCancelled):
        fn({"path": "a.png"})


def test_without_pillow_only_small_png_and_jpeg(repo, backend, fns):
    (repo / "a.gif").write_bytes(b"GIF89a" + b"\0" * 20)
    assert "Pillow" in fns["view_image"]({"path": "a.gif"})[1]
    (repo / "big.png").write_bytes(png() + b"\0" * (5 * 1024 * 1024))
    assert "5 MB" in fns["view_image"]({"path": "big.png"})[1]
    (repo / "fake.png").write_text("not an image")
    assert "not a supported image" in fns["view_image"]({"path": "fake.png"})[1]
    assert backend.calls == []


def test_an_image_over_20_mb_is_refused_unread(repo, backend, fns):
    with open(repo / "huge.png", "wb") as f:
        f.write(png())
        f.truncate(20 * 1024 * 1024 + 1)
    assert "20 MB" in fns["view_image"]({"path": "huge.png"})[1]


# --- paths -------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["../outside.png", "/etc/hosts", "nope.png",
                                 ".", "sub", "link.png"])
@pytest.mark.parametrize("tool", sorted(LOOKS | TEXTS))
def test_paths_are_refused_exactly_as_read_file_does(repo, tmp_path, backend,
                                                     programs, tool, bad):
    (tmp_path / "outside.png").write_bytes(png())
    (repo / "sub").mkdir()
    (repo / "link.png").symlink_to(tmp_path / "outside.png")
    fns = media.media_tools(look=media.make_look(backend))[1]
    want = dispatch_tool("read_file", {"path": bad}, {"read_file": fs._read_file})
    got = dispatch_tool(tool, {"path": bad, "page": 1}, fns)
    assert want.error and got.error == want.error
    with_fn = fns[tool]({"path": bad, "page": 1})      # and it does not raise
    assert with_fn == ("", want.error)


# --- programs: pdftoppm and tesseract ----------------------------------------

_SCRIPT = """#!{python}
import json, os, sys
with open({log!r}, "a") as f:
    f.write(json.dumps({{"argv": sys.argv, "token": os.environ.get("FAKE_TEST_TOKEN"),
                        "home": "HOME" in os.environ}}) + "\\n")
{body}
"""


@pytest.fixture()
def fake_bin(monkeypatch, tmp_path):
    """`fake_bin(name, body)` puts a script on PATH; returns its call log."""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.setenv("FAKE_TEST_TOKEN", "not-a-real-token")

    def make(name, body):
        log = tmp_path / f"{name}.log"
        exe = folder / name
        exe.write_text(_SCRIPT.format(python=sys.executable, log=str(log),
                                      body=body))
        exe.chmod(0o755)
        return lambda: ([json.loads(x) for x in log.read_text().splitlines()]
                        if log.exists() else [])
    return make


RENDERS = f"open(sys.argv[-1] + '.png', 'wb').write({png()!r})"
FAILS = "sys.stderr.write('Syntax Error: broken file\\n'); sys.exit(1)"


def _tools(backend):
    return media.media_tools(look=media.make_look(backend))[1]


def test_view_pdf_page(repo, tmp_path, backend, fake_bin):
    (repo / "d.pdf").write_bytes(b"%PDF-1.4\n")
    log = fake_bin("pdftoppm", RENDERS)
    out, err = _tools(backend)["view_pdf_page"](
        {"path": "d.pdf", "page": 3, "question": "Total?"})
    assert err is None and out.endswith("A red square.")
    (call,) = log()
    argv = call["argv"]
    assert argv[argv.index("-f") + 1] == "3" and argv[argv.index("-l") + 1] == "3"
    assert argv[-2] == str((repo / "d.pdf").resolve())
    assert Path(argv[-1]).parent.name.startswith("luxe-media-")
    assert call["token"] is None and call["home"]
    assert backend.calls[0]["messages"][1]["content"][0]["text"] == "Total?"
    assert leftovers(tmp_path) == []


def test_view_pdf_page_leaves_nothing_when_something_fails(
        repo, tmp_path, backend, fake_bin):
    (repo / "d.pdf").write_bytes(b"%PDF-1.4\n")
    fake_bin("pdftoppm", FAILS)
    out, err = _tools(backend)["view_pdf_page"]({"path": "d.pdf", "page": 1})
    assert out == "" and "broken file" in err and leftovers(tmp_path) == []
    fake_bin("pdftoppm", RENDERS)
    backend.error = RuntimeError("model went away")
    out, err = _tools(backend)["view_pdf_page"]({"path": "d.pdf", "page": 1})
    assert out == "" and "model went away" in err and leftovers(tmp_path) == []


def test_a_page_that_is_not_there(repo, backend, fake_bin):
    (repo / "d.pdf").write_bytes(b"%PDF-1.4\n")
    log = fake_bin("pdftoppm", "sys.stderr.write('Wrong page range given: the first "
                         "page (9) can not be after the last page (3).'); sys.exit(99)")
    tools = _tools(backend)
    assert "page (3)" in tools["view_pdf_page"]({"path": "d.pdf", "page": 9})[1]
    assert "1 or more" in tools["view_pdf_page"]({"path": "d.pdf", "page": 0})[1]
    assert len(log()) == 1


def test_a_password_protected_pdf_page(repo, backend, fake_bin):
    (repo / "d.pdf").write_bytes(b"%PDF-1.4\n")
    fake_bin("pdftoppm", "sys.stderr.write('Command Line Error: Incorrect password');"
                         " sys.exit(1)")
    assert "password-protected" in _tools(backend)["view_pdf_page"](
        {"path": "d.pdf", "page": 1})[1]


def test_ocr_image(repo, tmp_path, fake_bin):
    (repo / "a.png").write_bytes(png())
    log = fake_bin("tesseract", "print('Invoice 42')")
    out, err = media.media_tools()[1]["ocr_image"](
        {"path": "a.png", "lang": "eng+deu"})
    assert err is None and out == f"{prompts.IMAGE_TEXT_NOTE}\nInvoice 42"
    (call,) = log()
    assert call["argv"][1:] == [str((repo / "a.png").resolve()), "stdout",
                                "-l", "eng+deu"]
    assert call["token"] is None
    assert leftovers(tmp_path) == []


@pytest.mark.parametrize("lang", ["ENG", "e", "eng;id", "--psm", "a/b", "x" * 41,
                                  "eng\n", "../eng"])
def test_a_bad_lang_never_reaches_the_program(repo, fake_bin, lang):
    (repo / "a.png").write_bytes(png())
    (repo / "d.pdf").write_bytes(b"%PDF-1.4\n")
    tess = fake_bin("tesseract", "print('x')")
    ppm = fake_bin("pdftoppm", RENDERS)
    fns = media.media_tools()[1]
    for tool in ("ocr_image", "ocr_pdf_page"):
        path = "a.png" if tool == "ocr_image" else "d.pdf"
        out, err = fns[tool]({"path": path, "page": 1, "lang": lang})
        assert out == "" and "`lang`" in err
    assert tess() == [] and ppm() == []


def test_ocr_refuses_a_file_that_is_not_an_image(repo, fake_bin):
    """tesseract reads a text file as a LIST of image files to open."""
    (repo / "list.png").write_text("/etc/hosts\n")
    log = fake_bin("tesseract", "print('x')")
    out, err = media.media_tools()[1]["ocr_image"]({"path": "list.png"})
    assert "not a supported image" in err and log() == []


def test_ocr_output_is_bounded_and_the_cut_is_said(repo, fake_bin):
    (repo / "a.png").write_bytes(png())
    fake_bin("tesseract", "print('word ' * 40000)")
    fs.set_read_budget(9000)            # set after the tools could be built
    out, err = media.media_tools()[1]["ocr_image"]({"path": "a.png"})
    assert err is None and len(out.encode()) <= 9000 and "cut" in out[-200:]


def test_ocr_that_finds_nothing_says_so(repo, fake_bin):
    (repo / "a.png").write_bytes(png())
    fake_bin("tesseract", "pass")
    out, err = media.media_tools()[1]["ocr_image"]({"path": "a.png"})
    assert err is None and "no text" in out.lower()


def test_ocr_pdf_page(repo, tmp_path, fake_bin):
    (repo / "d.pdf").write_bytes(b"%PDF-1.4\n")
    ppm = fake_bin("pdftoppm", RENDERS)
    tess = fake_bin("tesseract", "assert os.path.exists(sys.argv[1]); print('Page text')")
    fns = media.media_tools()[1]
    out, err = fns["ocr_pdf_page"]({"path": "d.pdf", "page": 2})
    assert err is None and out.endswith("Page text")
    assert ppm()[0]["token"] is None and tess()[0]["token"] is None
    assert leftovers(tmp_path) == []
    fake_bin("tesseract", FAILS)
    out, err = fns["ocr_pdf_page"]({"path": "d.pdf", "page": 2})
    assert out == "" and "broken file" in err and leftovers(tmp_path) == []


def test_a_program_past_its_time_limit_is_stopped(repo, tmp_path, fake_bin,
                                                  monkeypatch):
    (repo / "d.pdf").write_bytes(b"%PDF-1.4\n")
    fake_bin("pdftoppm", "import time; time.sleep(30)")
    fake_bin("tesseract", "pass")
    monkeypatch.setattr(media.pdf, "RENDER_TIMEOUT_S", 0.3)
    out, err = media.media_tools()[1]["ocr_pdf_page"]({"path": "d.pdf", "page": 1})
    assert "timed out" in err and leftovers(tmp_path) == []


# --- web_page look -----------------------------------------------------------

class _Closer:
    def close(self):
        pass
    stop = close


class _Page:
    url = "https://example.com/"

    def __init__(self, fail=None, moves_to=None):
        self.shots: list[dict] = []
        self.fail, self.moves_to = fail, moves_to

    def goto(self, url, **_kw):
        self.url = url

    def title(self):
        return "Example"

    def content(self):
        return "<p>hello</p>"

    def evaluate(self, _js):
        return []

    def screenshot(self, **kw):
        self.shots.append(kw)
        if self.fail:
            raise self.fail
        if self.moves_to:
            self.url = self.moves_to
        return png()


@pytest.fixture()
def web_page(monkeypatch, stub_public_dns, backend):
    def make(page):
        session = page_mod.PageSession(launch=lambda: (_Closer(), _Closer(), page))
        monkeypatch.setattr(page_mod, "_SESSION", session)
        _d, fn = web_tools_mod.make_web_page_tool(look=media.make_look(backend))
        assert fn({"action": "open", "url": "https://example.com/"})[1] is None
        return fn
    yield make
    page_mod.close_session()


def test_look_at_the_page(web_page, backend, tmp_path):
    page = _Page()
    out, err = web_page(page)({"action": "look", "question": "Is there a form?"})
    assert err is None
    assert out.startswith(prompts.IMAGE_TEXT_NOTE) and out.endswith("A red square.")
    (shot,) = page.shots
    assert not shot.get("full_page") and "path" not in shot
    content = backend.calls[0]["messages"][1]["content"]
    assert content[0]["text"] == "Is there a form?"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert list((tmp_path / "scratch").iterdir()) == []


@pytest.mark.parametrize("what", ["screenshot", "model"])
def test_a_failed_look_leaves_no_file(web_page, backend, tmp_path, what):
    page = _Page(fail=RuntimeError("no frame") if what == "screenshot" else None)
    backend.error = RuntimeError("model went away")
    out, err = web_page(page)({"action": "look"})
    assert out == ""
    assert ("no frame" if what == "screenshot" else "model went away") in err
    assert list((tmp_path / "scratch").iterdir()) == []


def test_a_page_that_moved_to_private_space_is_not_looked_at(web_page, backend):
    fn = web_page(_Page(moves_to="http://100.64.0.5/"))
    out, err = fn({"action": "look"})
    assert out == "" and err and backend.calls == []


def test_look_needs_an_open_page(monkeypatch, backend):
    monkeypatch.setattr(page_mod, "_SESSION", None)
    _d, fn = web_tools_mod.make_web_page_tool(look=media.make_look(backend))
    assert "action=open" in fn({"action": "look"})[1]
    page_mod.close_session()


def test_look_without_vision_is_an_unknown_action():
    _d, fn = web_tools_mod.make_web_page_tool()
    assert fn({"action": "look"}) == ("", "web_page: unknown action 'look'")


# --- /tools ------------------------------------------------------------------

def _slash_tools(tmp_path, monkeypatch, model_type, **flags) -> str:
    from rich.console import Console

    from luxe.chat import commands as cmd
    modelcaps.reset_cache()
    monkeypatch.setattr(slots_mod, "Backend", FakeBackend)
    monkeypatch.setattr(FakeBackend, "records",
                        [{"id": "Champ", "model_type": model_type}])
    cfg = PipelineConfig(models={"monolith": "Champ"},
                         roles={"monolith": RoleConfig(model_key="monolith")},
                         backends={"here": {"base_url": LOCAL, "default": True}})
    out = StringIO()
    ctx = cmd.CommandContext(console=Console(file=out, width=200),
                             session=ChatSession(repo_path=str(tmp_path), **flags),
                             slots=slots_mod.SlotManager(cfg))
    cmd.dispatch("/tools", ctx)
    return out.getvalue()


def test_slash_tools_lists_them_and_says_why_one_is_withheld(
        tmp_path, monkeypatch, programs):
    text = _slash_tools(tmp_path, monkeypatch, "vlm")
    for name in LOOKS | TEXTS:
        assert name in text
    assert "withheld" not in text.split("view_image")[1].splitlines()[0]
    programs.have.discard("tesseract")
    text = _slash_tools(tmp_path, monkeypatch, "llm")
    view = next(x for x in text.splitlines() if "view_image" in x)
    assert "withheld" in view and "image" in view
    ocr = next(x for x in text.splitlines() if "ocr_image" in x)
    assert "withheld" in ocr and "tesseract" in ocr
