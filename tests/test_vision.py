import base64
import http.server
import json
import os
import socketserver
import stat
import struct
import subprocess
import sys
import threading
import zlib
from pathlib import Path

import httpx
import pytest

from hearth import config, vision
from hearth.llm import LocalLLMError, OllamaClient

# A minimal well-formed JPEG (SOI, JFIF APP0, start of scan, "pixels", EOI): what sips makes.
JPEG = (b"\xff\xd8" + b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
        + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00" + b"fake-scan-data" + b"\xff\xd9")
REPLY = "A tabby cat asleep on a grey sofa next to a window."


def local(vision_model="gemma3:4b"):
    return config.LocalLLM(url="http://127.0.0.1:11434/", vision_model=vision_model)


class FakeSips:
    """Stands in for /usr/bin/sips: answers `-g` probes and writes a fake JPEG on convert."""

    def __init__(self, size=(2000, 1500), probe_stdout=None, probe_rc=0, convert_rc=0,
                 write=True, exc=None, convert_exc=None, jpeg=JPEG, turn_rc=0):
        self.size = size
        self.probe_stdout = probe_stdout
        self.probe_rc = probe_rc
        self.convert_rc = convert_rc
        self.write = write
        self.exc = exc
        self.convert_exc = convert_exc      # raised by the convert call only
        self.jpeg = jpeg
        self.turn_rc = turn_rc              # exit code of the rotate/flip calls
        self.calls = []
        self.out: Path | None = None
        self.tmp_mode = None

    def __call__(self, args, **kw):
        self.calls.append((args, kw))
        if self.exc:
            raise self.exc
        if args[1] == "-g":
            w, h = self.size
            stdout = self.probe_stdout
            if stdout is None:
                stdout = f"{args[-1]}\n  pixelWidth: {w}\n  pixelHeight: {h}\n"
            return subprocess.CompletedProcess(args, self.probe_rc, stdout, "")
        if "--out" not in args:                     # turning the copy upright, in place
            return subprocess.CompletedProcess(args, self.turn_rc, "", "")
        if self.convert_exc:
            raise self.convert_exc
        self.out = Path(args[args.index("--out") + 1])
        self.tmp_mode = stat.S_IMODE(self.out.parent.stat().st_mode)
        if self.write:
            self.out.write_bytes(self.jpeg)
        return subprocess.CompletedProcess(args, self.convert_rc, "", "")

    @property
    def converts(self):
        return [a for a, _ in self.calls if "--out" in a]


def chat_ok(content=REPLY):
    return httpx.Response(200, json={"message": {"role": "assistant", "content": content}})


class FakeOllama:
    def __init__(self, tags=("qwen3:4b", "gemma3:4b"), caps=("completion", "vision"),
                 chat=None, show_status=200):
        self.tags = tags
        self.caps = caps
        self.show_status = show_status
        self.chat = list(chat) if chat is not None else [chat_ok()]
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict] = []
        self.on_chat = None

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": n} for n in self.tags]})
        if req.url.path == "/api/show":
            if self.show_status != 200:
                return httpx.Response(self.show_status, json={"error": "nope"})
            data = {"details": {}}
            if self.caps is not None:
                data["capabilities"] = list(self.caps)
            return httpx.Response(200, json=data)
        assert req.url.path == "/api/chat"
        self.bodies.append(json.loads(req.content))
        if self.on_chat:
            self.on_chat(req)
        response = self.chat.pop(0) if len(self.chat) > 1 else self.chat[0]
        if isinstance(response, Exception):
            raise response
        return response

    @property
    def chats(self):
        return [r for r in self.requests if r.url.path == "/api/chat"]


def describer(ollama=None, sips=None, vision_model="gemma3:4b", **kw):
    ollama = ollama or FakeOllama()
    sips = sips or FakeSips()
    http = httpx.Client(transport=httpx.MockTransport(ollama))
    d = vision.VisionDescriber(local(vision_model), http, runner=sips, **kw)
    return d, ollama, sips


@pytest.fixture
def image(tmp_path):
    p = tmp_path / "shot.png"
    p.write_bytes(b"\x89PNG not really decoded by the fake sips")
    return p


@pytest.fixture
def sips_exists(tmp_path, monkeypatch):
    """available() insists on /usr/bin/sips; make that hold on any OS."""
    fake = tmp_path / "sips"
    fake.write_bytes(b"")
    monkeypatch.setattr(vision, "SIPS", str(fake))


@pytest.fixture
def temp_dirs(monkeypatch):
    """Record every temp dir the describer makes, to check each one is gone afterwards."""
    made = []
    real = vision.tempfile.mkdtemp

    def mkdtemp(*a, **kw):
        made.append(Path(real(*a, **kw)))
        return str(made[-1])

    monkeypatch.setattr(vision.tempfile, "mkdtemp", mkdtemp)
    return made


# --- available() ----------------------------------------------------------------------------

def test_available_when_pulled_and_reads_images(sips_exists):
    d, ollama, _ = describer()
    ok, reason = d.available()
    assert ok and "gemma3:4b" in reason
    assert [r.url.path for r in ollama.requests] == ["/api/tags", "/api/show"]
    assert json.loads(ollama.requests[1].content) == {"model": "gemma3:4b"}


def test_available_off_when_no_model_configured(sips_exists):
    for name in ("", "   "):
        d, ollama, _ = describer(vision_model=name)
        ok, reason = d.available()
        assert not ok and "vision_model" in reason
        assert ollama.requests == []


@pytest.mark.parametrize("wanted, tags, ok", [
    ("llava", ["llava:latest"], True),            # bare name means :latest
    ("llava:latest", ["llava:latest"], True),
    ("moondream:latest", ["moondream"], True),
    ("gemma3", ["gemma3:4b"], False),             # gemma3 is gemma3:latest, not the 4b tag
    ("Gemma3:4B", ["gemma3:4b"], True),           # Ollama ignores case, so must we
    ("GEMMA3", ["gemma3:latest"], True),
    ("gemma3:12b", ["gemma3:4b"], False),
])
def test_available_matches_latest_tag(sips_exists, wanted, tags, ok):
    d, _, _ = describer(FakeOllama(tags=tags), vision_model=wanted)
    assert d.available()[0] is ok


def test_available_not_pulled_suggests_pull(sips_exists):
    d, ollama, _ = describer(FakeOllama(tags=["qwen3:4b"]))
    ok, reason = d.available()
    assert not ok and "`ollama pull gemma3:4b`" in reason
    assert [r.url.path for r in ollama.requests] == ["/api/tags"]


@pytest.mark.parametrize("response", [
    httpx.ConnectError("refused"),
    httpx.ReadTimeout("slow"),
    httpx.Response(500, text="boom"),
    httpx.Response(200, text="not json"),
    httpx.Response(200, json=["a", "list"]),
    httpx.Response(200, json={"models": None}),
    httpx.Response(200, json={"models": ["no-dicts"]}),
])
def test_available_never_raises_when_ollama_is_broken(sips_exists, response):
    def handler(req):
        if isinstance(response, Exception):
            raise response
        return response

    d = vision.VisionDescriber(local(), httpx.Client(transport=httpx.MockTransport(handler)))
    ok, reason = d.available()
    assert not ok and "not reachable" in reason


def test_available_rejects_text_only_model(sips_exists):
    d, _, _ = describer(FakeOllama(tags=["qwen3:4b"], caps=["completion", "tools", "thinking"]),
                        vision_model="qwen3:4b")
    ok, reason = d.available()
    assert not ok and "can't read images" in reason


@pytest.mark.parametrize("ollama", [
    FakeOllama(caps=None),                # older Ollama: no capabilities field
    FakeOllama(caps=[]),
    FakeOllama(show_status=404),
    FakeOllama(show_status=500),
])
def test_available_assumes_vision_when_capabilities_unknown(sips_exists, ollama):
    d, _, _ = describer(ollama)
    assert d.available()[0]


def test_available_needs_sips(monkeypatch, tmp_path):
    monkeypatch.setattr(vision, "SIPS", str(tmp_path / "missing" / "sips"))
    d, ollama, _ = describer()
    ok, reason = d.available()
    assert not ok and "macOS" in reason
    assert ollama.requests == []


def test_default_http_client_is_created():
    d = vision.VisionDescriber(local())
    assert isinstance(d.http, httpx.Client)
    assert d.max_side == 768 and d.runner is subprocess.run


# --- describe(): request and happy path -----------------------------------------------------

def test_describe_request_shape(image):
    d, ollama, sips = describer()
    assert d.describe(image) == REPLY
    assert d.last_error is None
    [req] = ollama.requests                              # describe never probes /api/tags
    assert str(req.url) == "http://127.0.0.1:11434/api/chat"
    body = ollama.bodies[0]
    assert body["model"] == "gemma3:4b"
    assert body["stream"] is False and body["think"] is False
    assert body["keep_alive"] == vision.KEEP_ALIVE
    assert body["options"]["num_ctx"] == vision.NUM_CTX
    assert body["options"]["num_predict"] == vision.NUM_PREDICT
    assert "format" not in body
    system, user = body["messages"]
    assert system == {"role": "system", "content": vision.SYSTEM}
    assert user["role"] == "user" and user["content"] == vision.PROMPT
    assert user["images"] == [base64.b64encode(JPEG).decode("ascii")]


def test_prompt_asks_for_short_plain_factual_text():
    both = (vision.SYSTEM + " " + vision.PROMPT).lower()
    for phrase in ("1 to 3 plain sentences", "receipt", "ticket", "message", "amounts",
                   "never invent", "no markdown", "private notes"):
        assert phrase in both


def test_sips_calls_are_argument_lists(image):
    d, _, sips = describer()
    d.describe(image)
    (probe, probe_kw), (convert, convert_kw) = sips.calls
    assert probe == ["/usr/bin/sips", "-g", "pixelWidth", "-g", "pixelHeight", str(image)]
    out = convert[convert.index("--out") + 1]
    assert convert == ["/usr/bin/sips", "-Z", "768", "-s", "format", "jpeg", str(image),
                       "--out", out]
    for kw in (probe_kw, convert_kw):
        assert "shell" not in kw
        assert kw["timeout"] == vision.SIPS_TIMEOUT and kw["check"] is False
        assert kw["capture_output"] is True
    assert all(isinstance(a, str) for a in probe + convert)


@pytest.mark.parametrize("size, max_side, side", [
    ((3000, 2000), 768, "768"),
    ((1000, 4000), 768, "768"),
    ((400, 300), 768, "400"),           # never enlarge a small image
    ((768, 500), 768, "768"),
    ((3000, 2000), 512, "512"),
])
def test_shrinks_to_max_side_but_never_enlarges(image, size, max_side, side):
    d, _, sips = describer(sips=FakeSips(size=size), max_side=max_side)
    assert d.describe(image) == REPLY
    [convert] = sips.converts
    assert convert[convert.index("-Z") + 1] == side


def test_relative_and_dash_paths_reach_sips_as_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("-Z").write_bytes(b"img")
    d, _, sips = describer()
    assert d.describe(Path("-Z")) == REPLY
    (probe, _), (convert, _) = sips.calls
    target = str(Path(os.getcwd()) / "-Z")
    assert probe[-1] == target
    assert convert[convert.index("--out") - 1] == target
    assert probe.count("-Z") == 0 and convert.count("-Z") == 1       # only the real option


def test_probe_ignores_lookalike_text_in_the_file_name(tmp_path):
    img = tmp_path / "x\n  pixelWidth: 10\n  pixelHeight: 10\n.png"
    img.write_bytes(b"img")
    d, _, sips = describer(sips=FakeSips(size=(4000, 3000)))
    assert d.describe(img) == REPLY           # a 10x10 reading would have been rejected
    [convert] = sips.converts
    assert convert[convert.index("-Z") + 1] == "768"


# --- describe(): the temp copy --------------------------------------------------------------

def test_temp_copy_is_private_and_gone_before_the_model_is_asked(image, temp_dirs):
    d, ollama, sips = describer()
    ollama.on_chat = lambda req: seen.append(sips.out.exists() or sips.out.parent.exists())
    seen = []
    assert d.describe(image) == REPLY
    assert sips.tmp_mode == 0o700
    assert seen == [False]
    assert len(temp_dirs) == 1 and not temp_dirs[0].exists()
    assert sips.out.parent == temp_dirs[0]
    assert image.read_bytes().startswith(b"\x89PNG")          # the original is untouched


@pytest.mark.parametrize("sips", [
    FakeSips(convert_rc=1),
    FakeSips(write=False),
])
def test_temp_dir_removed_when_sips_fails(image, temp_dirs, sips):
    d, ollama, _ = describer(sips=sips)
    assert d.describe(image) is None
    assert ollama.requests == []
    assert temp_dirs and not any(t.exists() for t in temp_dirs)


def test_temp_dir_removed_when_ollama_is_down(image, temp_dirs):
    d, _, _ = describer(FakeOllama(chat=[httpx.ConnectError("refused")]))
    with pytest.raises(LocalLLMError):
        d.describe(image)
    assert temp_dirs and not any(t.exists() for t in temp_dirs)


def test_oversized_conversion_is_refused(image, monkeypatch, temp_dirs):
    monkeypatch.setattr(vision, "MAX_JPEG_BYTES", 4)
    d, ollama, _ = describer()
    assert d.describe(image) is None and ollama.requests == []
    assert not any(t.exists() for t in temp_dirs)


# --- describe(): files it refuses before sips ------------------------------------------------

def test_refuses_files_over_the_size_cap_without_running_sips(image, monkeypatch):
    monkeypatch.setattr(vision, "MAX_BYTES", 10)
    d, ollama, sips = describer()
    assert d.describe(image) is None
    assert d.last_error == "file too large"
    assert sips.calls == [] and ollama.requests == []


def test_size_cap_is_sane():
    assert 20 * 1024 * 1024 <= vision.MAX_BYTES <= 200 * 1024 * 1024


@pytest.mark.parametrize("make", ["missing", "empty", "dir", "fifo"])
def test_refuses_non_images_without_running_sips(tmp_path, make):
    p = tmp_path / "thing.png"
    if make == "empty":
        p.write_bytes(b"")
    elif make == "dir":
        p.mkdir()
    elif make == "fifo":
        os.mkfifo(p)
    d, ollama, sips = describer()
    assert d.describe(p) is None and d.last_error
    assert sips.calls == [] and ollama.requests == []


@pytest.mark.parametrize("sips, error", [
    (FakeSips(probe_stdout="/x.png\n  pixelWidth: <nil>\n  pixelHeight: <nil>\n"),
     "not a readable image"),
    (FakeSips(probe_rc=13), "not a readable image"),
    (FakeSips(probe_stdout=""), "not a readable image"),
    (FakeSips(size=(20_000, 20_000)), "too many pixels"),
    (FakeSips(size=(16, 16)), "image too small"),
    (FakeSips(size=(2000, 20)), "image too small"),
    (FakeSips(exc=subprocess.TimeoutExpired("sips", 60)), "sips timed out"),
    (FakeSips(exc=FileNotFoundError(2, "No such file")), "sips failed (FileNotFoundError)"),
    (FakeSips(exc=PermissionError(13, "denied")), "sips failed (PermissionError)"),
])
def test_unreadable_images_give_none_and_never_reach_ollama(image, sips, error):
    d, ollama, _ = describer(sips=sips)
    assert d.describe(image) is None
    assert d.last_error == error
    assert sips.converts == [] and ollama.requests == []


def test_convert_failures(image):
    d, _, _ = describer(sips=FakeSips(convert_rc=13))
    assert d.describe(image) is None and d.last_error == "sips could not convert it (exit 13)"
    d, _, _ = describer(sips=FakeSips(write=False))            # sips exits 0 but skipped it
    assert d.describe(image) is None and d.last_error == "sips produced no image"


def test_no_model_configured_does_nothing(image):
    d, ollama, sips = describer(vision_model="")
    assert d.describe(image) is None
    assert sips.calls == [] and ollama.requests == []


# --- describe(): Ollama errors ----------------------------------------------------------------

def test_missing_model_is_remembered(image, sips_exists):
    d, ollama, sips = describer(FakeOllama(chat=[httpx.Response(
        404, json={"error": "model 'gemma3:4b' not found"})]))
    assert d.describe(image) is None
    assert d.last_error == "vision model not pulled"
    calls, requests = len(sips.calls), len(ollama.requests)
    assert d.describe(image) is None                              # no more sips, no more HTTP
    assert (len(sips.calls), len(ollama.requests)) == (calls, requests)
    ok, reason = d.available()
    assert not ok and "`ollama pull gemma3:4b`" in reason
    assert len(ollama.requests) == requests                     # answered from memory


def test_text_only_model_is_remembered(image, sips_exists):
    err = ('{"error":{"code":400,"message":"Multimodal data provided, but model does not '
           'support multimodal requests.","type":"invalid_request_error"}}')
    d, ollama, _ = describer(FakeOllama(chat=[httpx.Response(400, json={"error": err})]),
                             vision_model="qwen3:4b")
    assert d.describe(image) is None
    assert d.describe(image) is None
    assert len(ollama.chats) == 1
    ok, reason = d.available()
    assert not ok and "can't read images" in reason


def test_think_flag_dropped_if_ollama_rejects_it(image):
    ollama = FakeOllama(chat=[
        httpx.Response(400, json={"error": '"gemma3:4b" does not support thinking'}),
        chat_ok(), chat_ok()])
    d, _, _ = describer(ollama)
    assert d.describe(image) == REPLY
    assert d.describe(image) == REPLY
    assert [("think" in b) for b in ollama.bodies] == [True, False, False]


@pytest.mark.parametrize("response", [
    httpx.Response(400, json={"error": "failed to process image"}),
    httpx.Response(400, text="bad request"),                 # an error body that isn't JSON
])
def test_other_http_errors_give_none_but_are_not_remembered(image, response):
    d, ollama, _ = describer(FakeOllama(chat=[response, chat_ok()]))
    assert d.describe(image) is None
    assert d.last_error.startswith("Ollama returned HTTP")
    assert d.describe(image) == REPLY
    assert len(ollama.chats) == 2


@pytest.mark.parametrize("response", [
    httpx.Response(500, json={"error": "model requires more system memory (5.1 GiB) than is "
                                       "available (3.2 GiB)"}),
    httpx.Response(500, json={"error": "llama runner process has terminated"}),
    httpx.Response(503, text="busy"),
])
def test_server_errors_stop_the_run(image, response):
    """A 5xx is Ollama's trouble, not the image's: stop (the images wait for the next run)
    rather than pass them over for good. The message carries only the status."""
    d, ollama, _ = describer(FakeOllama(chat=[response]))
    with pytest.raises(LocalLLMError) as e:
        d.describe(image)
    assert str(e.value) == f"Ollama returned HTTP {response.status_code}"
    assert d.unusable is None


@pytest.mark.parametrize("exc", [
    httpx.ConnectError("refused"),
    httpx.ReadTimeout("model load took forever"),
    httpx.RemoteProtocolError("dropped"),
])
def test_unreachable_ollama_raises(image, exc):
    d, _, _ = describer(FakeOllama(chat=[exc]))
    with pytest.raises(LocalLLMError, match="Ollama unreachable") as e:
        d.describe(image)
    assert type(exc).__name__ in str(e.value)


@pytest.mark.parametrize("response", [
    httpx.Response(200, text="not json"),
    httpx.Response(200, json={"done": True}),
    httpx.Response(200, json={"message": None}),
    httpx.Response(200, json={"message": {"content": None}}),
    httpx.Response(200, json={"message": {"content": ["a", "list"]}}),
    httpx.Response(200, json=["a", "list"]),
])
def test_malformed_replies_give_none(image, response):
    d, _, _ = describer(FakeOllama(chat=[response]))
    assert d.describe(image) is None
    assert d.last_error == "unexpected Ollama response"


@pytest.mark.parametrize("content", ["", "   ", "Cat.", "I'm sorry, I can't help with that."])
def test_unusable_replies_give_none(image, content):
    d, _, _ = describer(FakeOllama(chat=[chat_ok(content)]))
    assert d.describe(image) is None and d.last_error == "reply unusable"


def test_reply_is_cleaned(image):
    d, _, _ = describer(FakeOllama(chat=[chat_ok(
        "**Receipt**\n\n- Store: Corner Cafe\n- Total: $12.40\n- Date: 3 May 2025")]))
    assert d.describe(image) == "Receipt. Store: Corner Cafe. Total: $12.40. Date: 3 May 2025"


def test_errors_never_mention_the_file(tmp_path):
    img = tmp_path / "passport-scan.png"
    img.write_bytes(b"img")
    cases = [
        (FakeSips(probe_rc=1), FakeOllama()),
        (FakeSips(convert_rc=1), FakeOllama()),
        (FakeSips(write=False), FakeOllama()),
        (FakeSips(exc=subprocess.TimeoutExpired(["sips", str(img)], 60)), FakeOllama()),
        (FakeSips(exc=OSError(5, "I/O error", str(img))), FakeOllama()),
        (FakeSips(), FakeOllama(chat=[httpx.Response(400, json={"error": str(img)})])),
        (FakeSips(), FakeOllama(chat=[chat_ok("")])),
    ]
    for sips, ollama in cases:
        d, _, _ = describer(ollama, sips)
        assert d.describe(img) is None
        assert "passport" not in d.last_error
    for failure in (httpx.ConnectError(f"refused {img}"),
                    httpx.Response(500, json={"error": str(img)})):
        d, _, _ = describer(FakeOllama(chat=[failure]))
        with pytest.raises(LocalLLMError) as e:
            d.describe(img)
        assert "passport" not in str(e.value)


def test_convert_step_failure_cleans_up(image, temp_dirs):
    """The probe works but the conversion times out: None, and the temp dir is gone."""
    sips = FakeSips(convert_exc=subprocess.TimeoutExpired(["sips"], 60))
    d, ollama, _ = describer(sips=sips)
    assert d.describe(image) is None and d.last_error == "sips timed out"
    assert temp_dirs and not any(t.exists() for t in temp_dirs)
    assert ollama.chats == []


def test_show_endpoint_failing_means_assume_vision(sips_exists):
    class ShowDown(FakeOllama):
        def __call__(self, req):
            if req.url.path == "/api/show":
                raise httpx.ConnectError("refused")
            return super().__call__(req)
    d, _, _ = describer(ShowDown())
    assert d.available() == (True, "gemma3:4b ready")


def test_malformed_url_never_raises_from_available_and_is_model_down_for_describe(image, sips_exists):
    cfg = config.LocalLLM(url="http://[::1", vision_model="gemma3:4b")
    d = vision.VisionDescriber(cfg, runner=FakeSips())
    ok, why = d.available()
    assert not ok and "not reachable" in why
    with pytest.raises(LocalLLMError):
        d.describe(image)
    with pytest.raises(LocalLLMError):
        OllamaClient(cfg).chat_json("system", "user", {})


@pytest.mark.parametrize("size, ok", [((7000, 7000), True), ((8000, 7000), False)])
def test_pixel_cap_keeps_sips_memory_bounded(image, size, ok):
    d, ollama, sips = describer(sips=FakeSips(size=size))
    assert (d.describe(image) is not None) is ok
    if not ok:
        assert d.last_error == "too many pixels" and sips.converts == [] and ollama.chats == []


def test_icloud_only_images_are_never_opened(image, monkeypatch):
    """A real (harmless) user flag stands in for SF_DATALESS, which only iCloud can set."""
    monkeypatch.setattr(vision, "SF_DATALESS", stat.UF_NODUMP)
    os.chflags(image, stat.UF_NODUMP)
    d, ollama, sips = describer()
    assert d.describe(image) is None and d.last_error == "only in iCloud"
    assert sips.calls == [] and ollama.chats == []


# --- proxies ------------------------------------------------------------------------------

class _LocalOllama(http.server.BaseHTTPRequestHandler):
    def _reply(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._reply({"models": [{"name": "gemma3:4b"}]})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self._reply({"capabilities": ["vision"]} if self.path == "/api/show"
                    else {"message": {"role": "assistant", "content": "{}"}})

    def log_message(self, *args):
        pass


@pytest.fixture
def local_ollama():
    # A plain TCP server: HTTPServer looks up the host's full name first, which can hang.
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _LocalOllama)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_default_clients_never_go_through_a_proxy(local_ollama, monkeypatch, sips_exists):
    """httpx follows proxy variables (and macOS proxy settings) even for localhost; the
    images and raw text sent to Ollama must never pass through one."""
    for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY",
                "all_proxy"):
        monkeypatch.setenv(var, "http://127.0.0.1:9")            # nothing listens there
    for var in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)
    cfg = config.LocalLLM(url=local_ollama, vision_model="gemma3:4b")
    assert vision.VisionDescriber(cfg).available() == (True, "gemma3:4b ready")
    assert OllamaClient(cfg).chat_json("system", "user", {}) == "{}"


# --- orientation and metadata -------------------------------------------------------------

def exif(orientation: int, big_endian: bool = False, gps: bool = False) -> bytes:
    """An APP1 EXIF segment holding an Orientation tag (and a stand-in GPS pointer)."""
    o = ">" if big_endian else "<"
    entries = [(0x0112, 3, 1, struct.pack(o + "HH", orientation, 0))]
    if gps:
        entries.append((0x8825, 4, 1, struct.pack(o + "I", 0)))
    tiff = (b"MM\x00*" if big_endian else b"II*\x00") + struct.pack(o + "I", 8)
    tiff += struct.pack(o + "H", len(entries))
    tiff += b"".join(struct.pack(o + "HHI", tag, kind, n) + value
                     for tag, kind, n, value in entries)
    tiff += struct.pack(o + "I", 0)
    body = b"Exif\x00\x00" + tiff
    return b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body


def with_segment(jpeg: bytes, segment: bytes) -> bytes:
    return jpeg[:2] + segment + jpeg[2:]


@pytest.mark.parametrize("big_endian", [False, True])
@pytest.mark.parametrize("orientation", range(1, 9))
def test_orientation_is_read_from_exif(orientation, big_endian):
    data = with_segment(JPEG, exif(orientation, big_endian))
    assert vision.jpeg_orientation(data) == orientation


@pytest.mark.parametrize("data", [
    JPEG, b"", b"not a jpeg", JPEG[:5], with_segment(JPEG, b"\xff\xe1\x00\x08Exif\x00\x00"),
    with_segment(JPEG, b"\xff\xe1\x00\x10Exif\x00\x00MM\x00*\xff\xff\xff\xff"),
])
def test_missing_or_broken_orientation_means_upright(data):
    assert vision.jpeg_orientation(data) == 1


def test_metadata_is_stripped_and_the_image_kept():
    comment = b"\xff\xfe\x00\x0bsecret\x00\x00\x00"
    iptc = b"\xff\xed\x00\x0aPhoto\x00\x00\x00"
    icc = b"\xff\xe2\x00\x08ICC\x00\x00\x00"
    data = with_segment(with_segment(with_segment(with_segment(JPEG, icc), iptc), comment),
                        exif(6, gps=True))
    bare = vision.strip_metadata(data)
    assert b"Exif" not in bare and b"secret" not in bare and b"Photo" not in bare
    assert bare == b"\xff\xd8" + icc + JPEG[2:]            # ICC profile, JFIF and the image stay
    assert vision.strip_metadata(b"\xff\xd8\xff\xe1\xff\xff") is None


def test_sent_image_has_no_metadata(image):
    d, ollama, _ = describer(sips=FakeSips(jpeg=with_segment(JPEG, exif(1, gps=True))))
    assert d.describe(image) == REPLY
    assert sent_image(ollama) == JPEG


def test_sideways_copy_is_turned_upright_with_sips(image, temp_dirs):
    d, ollama, sips = describer(sips=FakeSips(jpeg=with_segment(JPEG, exif(7))))
    assert d.describe(image) == REPLY
    turns = [a[1:-1] for a, _ in sips.calls if "--out" not in a and a[1] != "-g"]
    assert turns == [["-f", "horizontal"], ["-r", "90"]]
    assert all(a[-1] == str(sips.out) for a, _ in sips.calls if a[1] in ("-f", "-r"))


def test_a_failed_turn_gives_none_and_cleans_up(image, temp_dirs):
    d, ollama, _ = describer(sips=FakeSips(jpeg=with_segment(JPEG, exif(6)), turn_rc=1))
    assert d.describe(image) is None and "upright" in d.last_error
    assert ollama.chats == [] and not any(t.exists() for t in temp_dirs)


# --- clean() --------------------------------------------------------------------------------

@pytest.mark.parametrize("reply, expected", [
    ("Here's a description of the image for your private notes:\n\nA receipt from Corner Cafe "
     "dated 3 May 2025 for $12.40.", "A receipt from Corner Cafe dated 3 May 2025 for $12.40."),
    ("Here\u2019s a description of the image in 1-3 plain sentences:\n\nA cat sleeping on a sofa.",
     "A cat sleeping on a sofa."),
    ("Here is the image description: A cat sleeping on a sofa.", "A cat sleeping on a sofa."),
    ("Here is what the photo shows: a red bicycle by a wall.", "a red bicycle by a wall."),
    ("Here is a receipt from Corner Cafe: coffee 3.50 and a bagel.",      # content, not preamble
     "Here is a receipt from Corner Cafe: coffee 3.50 and a bagel."),
    ("I cannot read the small print, the image shows a blue parking ticket.",
     "I cannot read the small print, the image shows a blue parking ticket."),
    ("Sorry we're closed sign hanging on a cafe door at night.",
     "Sorry we're closed sign hanging on a cafe door at night."),
])
def test_clean_drops_preambles_and_keeps_real_descriptions(reply, expected):
    assert vision.clean(reply) == expected


@pytest.mark.parametrize("reply", [
    "I'm sorry, but I can't help with identifying people.",
    "Sorry, I cannot describe this image.",
    "I apologize, but I am unable to view images.",
    "I can't identify people in images, sorry.",
    "I cannot see the image.",
])
def test_clean_still_drops_refusals(reply):
    assert vision.clean(reply) is None



def test_clean_keeps_plain_text():
    assert vision.clean("  A red bicycle leaning on a brick wall.  ") == \
        "A red bicycle leaning on a brick wall."


def test_clean_makes_one_paragraph():
    out = vision.clean("A beach at sunset.\n\nTwo people walk\nalong the shore.\r\n")
    assert out == "A beach at sunset. Two people walk along the shore."


def test_clean_strips_markdown():
    text = ("# Train ticket\n\n"
            "This is a **train ticket** from _London_ to *Leeds*.\n"
            "1. Date: 12 June 2025\n"
            "2. Price: `£45.10`\n"
            "> Seat [C12](http://example.com) ![logo](x.png)\n"
            "---\n"
            "| Coach | Seat |\n|---|---|\n| C | 12 |\n"
            "```text\nRef ABC123\n```")
    out = vision.clean(text)
    for mark in ("#", "**", "`", "](", "![", "---", "|", "*", "\n"):
        assert mark not in out
    assert out.startswith("Train ticket. This is a train ticket from London to Leeds.")
    assert "Date: 12 June 2025. Price: £45.10." in out
    assert "Seat C12 logo" in out and "Ref ABC123" in out


def test_clean_keeps_underscores_and_stars_inside_words():
    assert vision.clean("A screenshot of the file my_notes_v2 open, rated 4*5 stars.") == \
        "A screenshot of the file my_notes_v2 open, rated 4*5 stars."


def test_clean_drops_thinking_and_preambles():
    assert vision.clean("<think>hmm, a cat?</think>A cat on a windowsill.") == \
        "A cat on a windowsill."
    assert vision.clean("<think>never closed, all reasoning") is None
    assert vision.clean("Sure! Here's a short description of the image: A dog in snow.") == \
        "A dog in snow."
    assert vision.clean("**Description:** A dog in the snow.") == "A dog in the snow."


@pytest.mark.parametrize("reply", [
    "I'm sorry, but I can't describe this image.",
    "Sorry, I cannot help with that.",
    "I cannot identify people in images.",
    "I’m unable to view the image.",
])
def test_clean_rejects_refusals(reply):
    assert vision.clean(reply) is None


def test_clean_keeps_partial_refusals_with_content():
    reply = "I can't read the date, but it is a receipt from Corner Cafe for $12.40."
    assert vision.clean(reply) == reply


def test_clean_caps_length_at_a_sentence():
    sentence = "The photo shows a long whiteboard covered in planning notes. "
    out = vision.clean(sentence * 20)
    assert len(out) <= vision.MAX_CHARS and out.endswith("notes.")


def test_clean_caps_length_without_sentences():
    out = vision.clean("word " * 400)
    assert len(out) <= vision.MAX_CHARS + 1 and out.endswith("word…")
    out = vision.clean("x" * 2000)
    assert len(out) == vision.MAX_CHARS and out.endswith("…")


def test_clean_removes_control_and_bidi_characters():
    out = vision.clean("A note\x00 saying ‮evil‬ hello\x07 world \U0001F468‍\U0001F469")
    assert out == "A note saying evil hello world \U0001F468‍\U0001F469"


# --- real sips (macOS only) -----------------------------------------------------------------

def png(path: Path, width: int, height: int) -> Path:
    """A synthetic RGB gradient PNG, written with the standard library only."""
    rows = b"".join(
        b"\x00" + bytes(v for x in range(width) for v in (x % 256, y % 256, (x + y) % 256))
        for y in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    path.write_bytes(b"\x89PNG\r\n\x1a\n"
                     + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(rows))
                     + chunk(b"IEND", b""))
    return path


def jpeg_size(data: bytes) -> tuple[int, int]:
    """(width, height) from a JPEG's start-of-frame marker."""
    assert data[:2] == b"\xff\xd8", "not a JPEG"
    i = 2
    while i < len(data):
        assert data[i] == 0xFF
        marker = data[i + 1]
        length = struct.unpack(">H", data[i + 2:i + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height, width = struct.unpack(">HH", data[i + 5:i + 9])
            return width, height
        i += 2 + length
    raise AssertionError("no SOF marker")


real_sips = pytest.mark.skipif(sys.platform != "darwin" or not os.path.exists("/usr/bin/sips"),
                               reason="needs macOS sips")


def real_describer():
    ollama = FakeOllama()
    d = vision.VisionDescriber(local(), httpx.Client(transport=httpx.MockTransport(ollama)))
    return d, ollama


def sent_image(ollama: FakeOllama) -> bytes:
    return base64.b64decode(ollama.bodies[-1]["messages"][1]["images"][0])


@real_sips
@pytest.mark.parametrize("size, expected", [
    ((2000, 1200), (768, 461)),
    ((600, 1500), (307, 768)),
    ((200, 100), (200, 100)),            # small images are converted but not enlarged
])
def test_real_sips_downscales_to_jpeg(tmp_path, temp_dirs, size, expected):
    src = png(tmp_path / "synthetic.png", *size)
    before = src.read_bytes()
    d, ollama = real_describer()
    assert d.describe(src) == REPLY, d.last_error
    assert jpeg_size(sent_image(ollama)) == expected
    assert src.read_bytes() == before
    assert temp_dirs and not any(t.exists() for t in temp_dirs)


@real_sips
def test_real_sips_reads_heic(tmp_path):
    """iPhone photos arrive as HEIC: make one from a synthetic PNG and describe it."""
    heic = tmp_path / "synthetic.heic"
    src = png(tmp_path / "s.png", 1200, 900)
    subprocess.run(["/usr/bin/sips", "-s", "format", "heic", str(src), "--out", str(heic)],
                   capture_output=True, check=True, timeout=60)
    if not heic.exists():
        pytest.skip("this sips can't write HEIC")
    d, ollama = real_describer()
    assert d.describe(heic) == REPLY, d.last_error
    assert jpeg_size(sent_image(ollama)) == (768, 576)


@real_sips
def test_real_sips_respects_max_side(tmp_path):
    src = png(tmp_path / "synthetic.png", 1000, 1000)
    ollama = FakeOllama()
    d = vision.VisionDescriber(local(), httpx.Client(transport=httpx.MockTransport(ollama)),
                               max_side=256)
    assert d.describe(src) == REPLY
    assert jpeg_size(sent_image(ollama)) == (256, 256)


@real_sips
def test_real_sips_rejects_non_images(tmp_path, temp_dirs):
    junk = tmp_path / "junk.png"
    junk.write_bytes(b"this is not an image at all")
    d, ollama = real_describer()
    assert d.describe(junk) is None
    assert d.last_error == "not a readable image"
    assert ollama.requests == [] and temp_dirs == []


def marker_png(path: Path, width: int = 200, height: int = 100) -> Path:
    """White, with a red block in the top-left corner of the stored pixels."""
    rows = b"".join(
        b"\x00" + b"".join(b"\xff\x00\x00" if x < width // 4 and y < height // 3
                           else b"\xff\xff\xff" for x in range(width))
        for y in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    path.write_bytes(b"\x89PNG\r\n\x1a\n"
                     + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))
    return path


def red_corner(jpeg: bytes, tmp_path: Path) -> tuple[tuple[int, int], str]:
    """(size, which corner is red) of a JPEG, decoded by sips via BMP."""
    src, bmp = tmp_path / "sent.jpg", tmp_path / "sent.bmp"
    src.write_bytes(jpeg)
    subprocess.run(["/usr/bin/sips", "-s", "format", "bmp", str(src), "--out", str(bmp)],
                   capture_output=True, check=True, timeout=60)
    data = bmp.read_bytes()
    offset, = struct.unpack("<I", data[10:14])
    width, height = struct.unpack("<ii", data[18:26])
    bpp, = struct.unpack("<H", data[28:30])
    step, row = bpp // 8, (width * bpp // 8 + 3) & ~3
    top_down = height < 0
    height = abs(height)

    def red(x, y):
        r = y if top_down else height - 1 - y
        i = offset + r * row + x * step
        b, g, rr = data[i], data[i + 1], data[i + 2]
        return rr > 180 and g < 90 and b < 90

    corners = {"top-left": (2, 2), "top-right": (width - 3, 2),
               "bottom-left": (2, height - 3), "bottom-right": (width - 3, height - 3)}
    found = [name for name, (x, y) in corners.items() if red(x, y)]
    assert len(found) == 1, found
    return (width, height), found[0]


# Where the stored top-left corner appears once the EXIF orientation is applied.
UPRIGHT_CORNER = {1: "top-left", 2: "top-right", 3: "bottom-right", 4: "bottom-left",
                  5: "top-left", 6: "top-right", 7: "bottom-right", 8: "bottom-left"}


@real_sips
@pytest.mark.parametrize("orientation", range(1, 9))
def test_real_sips_turns_photos_upright_and_strips_metadata(tmp_path, orientation):
    """A phone photo is stored sideways with an EXIF tag saying how to turn it; the model
    ignores the tag, so the copy it gets must already be upright, with no EXIF (GPS) left."""
    raw = tmp_path / "raw.jpg"
    subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", str(marker_png(tmp_path / "m.png")),
                    "--out", str(raw)], capture_output=True, check=True, timeout=60)
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(with_segment(raw.read_bytes(), exif(orientation, gps=True)))
    d, ollama = real_describer()
    assert d.describe(photo) == REPLY, d.last_error
    sent = sent_image(ollama)
    assert 0xE1 not in [m for m, _, _ in vision._segments(sent)]
    size, corner = red_corner(sent, tmp_path)
    assert size == ((100, 200) if orientation >= 5 else (200, 100))
    assert corner == UPRIGHT_CORNER[orientation]


def test_descriptions_are_greedy_and_seeded(image):
    """The same image should get the same words when it's read again."""
    d, ollama, _ = describer()
    d.describe(image)
    options = ollama.bodies[-1]["options"]
    assert options["temperature"] == 0 and options["seed"] == vision.SEED
