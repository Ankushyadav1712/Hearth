"""Short descriptions of images that have little text, from a local vision model (Ollama).

Photos, diagrams and screenshots with little text give OCR almost nothing to read. For those, a
copy of the image is shrunk with macOS's built-in `sips` into a private temp directory (the
original is never touched), turned upright, stripped of its metadata (EXIF, GPS position, XMP),
sent to the configured Ollama server (localhost by default, never through a proxy) and the
model's reply is cleaned into one short plain paragraph. The copy is deleted before the model is
even asked. The reply is untrusted text: it is stored and shown, never executed. Files iCloud
keeps only online are never opened: that would download them.
"""

from __future__ import annotations

import base64
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import unicodedata
from pathlib import Path

import httpx

from . import config
from .llm import LocalLLMError
from .ocr import SF_DATALESS

SIPS = "/usr/bin/sips"
SIPS_TIMEOUT = 60.0
MAX_BYTES = 60 * 1024 * 1024       # bigger "images" are camera RAWs, scans or not images at all
MAX_PIXELS = 50_000_000            # sips decodes in full: 50 MP of 16-bit RGBA is ~400 MB
MIN_SIDE = 32                      # icons and spacer images aren't worth a description
MAX_JPEG_BYTES = 5 * 1024 * 1024   # the shrunk copy; ~100-300 KB in practice
MAX_CHARS = 600
MIN_CHARS = 12

KEEP_ALIVE = "1m"                  # free the memory soon after a batch: triage needs its own model
NUM_CTX = 2048                     # one image (~256 tokens) + prompt + a short reply
NUM_PREDICT = 200
SEED = 7
TAGS_TIMEOUT = httpx.Timeout(10.0, connect=3.0)
TIMEOUT = httpx.Timeout(600.0, connect=5.0)  # first call may load the model (minutes on 8 GB)

SYSTEM = (
    "You describe images for the owner's private notes. Reply with 1 to 3 plain sentences: no "
    "markdown, no lists, no headings, no preamble. Describe only what is actually visible; never "
    "invent or guess names, places, dates or numbers you cannot read. If the image shows a "
    "document, receipt, ticket, invoice or message, state its key facts: who, what, when and any "
    "amounts."
)
PROMPT = (
    "Describe this image in 1 to 3 plain sentences for my private notes. If it shows a document, "
    "receipt, ticket or message, state its key facts (who, what, when, amounts). Never invent "
    "details. No markdown."
)


# EXIF orientation → the sips steps that turn the stored pixels upright, in order.
UPRIGHT = {
    2: [["-f", "horizontal"]],
    3: [["-r", "180"]],
    4: [["-f", "vertical"]],
    5: [["-f", "horizontal"], ["-r", "270"]],
    6: [["-r", "90"]],
    7: [["-f", "horizontal"], ["-r", "90"]],
    8: [["-r", "270"]],
}
_DROP = {0xE1, 0xED, 0xFE}          # APP1 (EXIF, XMP), APP13 (IPTC), comments


class VisionDescriber:
    def __init__(self, cfg: config.LocalLLM, http: httpx.Client | None = None,
                 runner=None, max_side: int = 768):
        self.cfg = cfg
        # trust_env=False: a proxy set in the environment or System Settings must never see
        # the images (httpx doesn't exempt localhost from the macOS proxy settings).
        self.http = http or httpx.Client(trust_env=False)
        self.runner = runner or subprocess.run      # looked up now, so tests can swap it
        self.max_side = max_side
        self.last_error: str | None = None   # short reason the last describe() gave None
        self._unusable: str | None = None    # set once the model turned out to be missing
        self._think = True                   # send "think": false (dropped if Ollama objects)

    @property
    def model(self) -> str:
        return (self.cfg.vision_model or "").strip()

    @property
    def unusable(self) -> str | None:
        """Why this model can't describe anything (not pulled, can't read images), once
        a request has shown it; None otherwise."""
        return self._unusable

    def _url(self, endpoint: str) -> str:
        return f"{self.cfg.url.rstrip('/')}/api/{endpoint}"

    # --- availability ---------------------------------------------------------------------

    def available(self) -> tuple[bool, str]:
        """Is a vision model configured, pulled and able to read images? Never raises."""
        model = self.model
        if not model:
            return False, "image descriptions are off ([llm.local] vision_model is empty)"
        if self._unusable:
            return False, self._unusable
        if not os.path.exists(SIPS):
            return False, "image descriptions need macOS (sips was not found)"
        try:
            r = self.http.get(self._url("tags"), timeout=TAGS_TIMEOUT)
            r.raise_for_status()
            names = {m.get("name", "").casefold() for m in r.json().get("models", [])}
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, AttributeError, TypeError):
            return False, f"Ollama is not reachable at {self.cfg.url}"
        names |= {n.removesuffix(":latest") for n in names}
        wanted = model.casefold()                   # Ollama's own names ignore case
        if not names & {wanted, wanted.removesuffix(":latest")}:
            return False, f"{model} is not pulled; run `ollama pull {model}`"
        if not self._reads_images(model):
            return False, (f"{model} can't read images; set [llm.local] vision_model to a "
                           "vision model such as gemma3:4b")
        return True, f"{model} ready"

    def _reads_images(self, model: str) -> bool:
        """Ollama lists a model's capabilities; if it can't tell us, assume the user knows."""
        try:
            r = self.http.post(self._url("show"), json={"model": model}, timeout=TAGS_TIMEOUT)
            caps = r.json().get("capabilities") if r.status_code == 200 else None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, AttributeError):
            return True
        if not isinstance(caps, list) or not caps:
            return True
        return "vision" in caps

    # --- describing -----------------------------------------------------------------------

    def describe(self, path: Path) -> str | None:
        """A short plain description of the image, or None if it can't be had.

        Raises LocalLLMError when Ollama itself can't be reached or fails (a 5xx: out of
        memory, a crashed runner), so the caller stops rather than passing images over.
        """
        self.last_error = None
        if not self.model:
            return self._fail("vision model off")
        if self._unusable:
            return self._fail("vision model unavailable")
        jpeg = self._shrink(Path(path))
        if jpeg is None:
            return None
        return self._ask(base64.b64encode(jpeg).decode("ascii"))

    def _fail(self, reason: str) -> None:
        self.last_error = reason
        return None

    def _sips(self, args: list[str]) -> subprocess.CompletedProcess | None:
        try:
            return self.runner([SIPS, *args], capture_output=True, text=True, errors="replace",
                               timeout=SIPS_TIMEOUT, check=False)
        except subprocess.TimeoutExpired:
            self.last_error = "sips timed out"
        except (OSError, subprocess.SubprocessError) as e:
            self.last_error = f"sips failed ({type(e).__name__})"
        return None

    def _dimensions(self, src: Path) -> tuple[int, int] | None:
        proc = self._sips(["-g", "pixelWidth", "-g", "pixelHeight", str(src)])
        if proc is None:
            return None
        out = proc.stdout or ""
        # Properties follow the (echoed) path, so the last match is sips's, never the file name.
        width = re.findall(r"^\s+pixelWidth: (\d+)\s*$", out, re.M)
        height = re.findall(r"^\s+pixelHeight: (\d+)\s*$", out, re.M)
        if proc.returncode != 0 or not width or not height:
            return self._fail("not a readable image")
        return int(width[-1]), int(height[-1])

    def _shrink(self, path: Path) -> bytes | None:
        """A JPEG copy at most max_side pixels on its longest side, made in a private temp dir."""
        src = path.absolute()  # absolute: a name starting with "-" can't pass for a sips option
        try:
            st = os.stat(src)
        except OSError as e:
            return self._fail(f"unreadable ({type(e).__name__})")
        if not stat.S_ISREG(st.st_mode):
            return self._fail("not a regular file")
        if getattr(st, "st_flags", 0) & SF_DATALESS:
            return self._fail("only in iCloud")         # reading it would download it
        if not 0 < st.st_size <= MAX_BYTES:
            return self._fail("empty file" if st.st_size == 0 else "file too large")
        size = self._dimensions(src)
        if size is None:
            return None
        width, height = size
        if width * height > MAX_PIXELS:
            return self._fail("too many pixels")
        if min(width, height) < MIN_SIDE:
            return self._fail("image too small")
        side = min(self.max_side, max(width, height))       # shrink only, never enlarge
        tmp = Path(tempfile.mkdtemp(prefix="hearth-vision-"))  # mkdtemp is mode 0700
        try:
            out = tmp / "image.jpg"
            proc = self._sips(["-Z", str(side), "-s", "format", "jpeg", str(src),
                               "--out", str(out)])
            if proc is None:
                return None
            if proc.returncode != 0:
                return self._fail(f"sips could not convert it (exit {proc.returncode})")
            try:
                if not 0 < out.stat().st_size <= MAX_JPEG_BYTES:
                    return self._fail("converted copy empty or too large")
                data = out.read_bytes()
            except OSError:
                # sips exits 0 even when it skipped the file, leaving no output behind.
                return self._fail("sips produced no image")
            # sips keeps the EXIF orientation tag but not its meaning, and the model ignores
            # the tag: turn the pixels upright (a portrait phone photo is stored sideways).
            steps = UPRIGHT.get(jpeg_orientation(data), [])
            for step in steps:
                proc = self._sips([*step, str(out)])
                if proc is None:
                    return None
                if proc.returncode != 0:
                    return self._fail(f"sips could not turn it upright (exit {proc.returncode})")
            try:
                data = out.read_bytes() if steps else data
            except OSError:
                return self._fail("sips produced no image")
            # The model needs the pixels only, never where or with what the photo was taken.
            bare = strip_metadata(data)
            return bare if bare is not None else self._fail("converted copy unreadable")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _ask(self, image_b64: str) -> str | None:
        model = self.model
        body = {
            "model": model,
            "stream": False,
            "think": False,
            "keep_alive": KEEP_ALIVE,
            # Greedy and seeded: the same image gets the same words when it's read again.
            "options": {"temperature": 0, "seed": SEED, "num_ctx": NUM_CTX,
                        "num_predict": NUM_PREDICT},
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": PROMPT, "images": [image_b64]},
            ],
        }
        if not self._think:
            del body["think"]
        r = self._post(body)
        if r.status_code == 400 and self._think and "thinking" in _error_text(r):
            # A server that rejects "think" for a model without it: ask again without the flag.
            self._think = False
            del body["think"]
            r = self._post(body)
        if r.status_code == 404:
            self._unusable = f"{model} is not pulled; run `ollama pull {model}`"
            return self._fail("vision model not pulled")
        if r.status_code == 400 and _NO_IMAGES.search(_error_text(r)):
            self._unusable = (f"{model} can't read images; set [llm.local] vision_model to a "
                              "vision model such as gemma3:4b")
            return self._fail("vision model can't read images")
        if r.status_code >= 500:
            # The server's trouble, not the image's (the image is always a fresh sips JPEG):
            # out of memory on an 8 GB Mac, a runner that crashed. Stop; try again next run.
            raise LocalLLMError(f"Ollama returned HTTP {r.status_code}")
        if r.status_code >= 400:
            return self._fail(f"Ollama returned HTTP {r.status_code}")
        try:
            content = r.json()["message"]["content"]
        except (ValueError, KeyError, TypeError):
            return self._fail("unexpected Ollama response")
        if not isinstance(content, str):
            return self._fail("unexpected Ollama response")
        text = clean(content)
        return text if text is not None else self._fail("reply unusable")

    def _post(self, body: dict) -> httpx.Response:
        try:
            return self.http.post(self._url("chat"), json=body, timeout=TIMEOUT)
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            raise LocalLLMError(f"Ollama unreachable at {self.cfg.url}: {type(e).__name__}") from e


_NO_IMAGES = re.compile(r"not support\w* (multimodal|image|vision)")


# --- the JPEG sips made -------------------------------------------------------------------

def _segments(data: bytes) -> list[tuple[int, int, int]] | None:
    """(marker, start, end) of each JPEG segment up to and including the scan (which runs to
    the end of the file); None if this isn't a well-formed JPEG."""
    if data[:2] != b"\xff\xd8":
        return None
    found, i = [], 2
    while i + 2 <= len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1                                  # fill byte
            continue
        if marker == 0xDA:                          # start of scan: image data follows
            found.append((marker, i, len(data)))
            return found
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:
            found.append((marker, i, i + 2))        # markers without a length
            i += 2
            continue
        if i + 4 > len(data):
            return None
        (length,) = struct.unpack(">H", data[i + 2:i + 4])
        if length < 2 or i + 2 + length > len(data):
            return None
        found.append((marker, i, i + 2 + length))
        i += 2 + length
    return None


def jpeg_orientation(data: bytes) -> int:
    """The EXIF orientation (1-8) of a JPEG; 1 when there is none or it can't be read."""
    for marker, start, end in _segments(data) or []:
        body = data[start + 4:end]
        if marker == 0xE1 and body.startswith(b"Exif\0\0"):
            return _tiff_orientation(body[6:])
    return 1


def _tiff_orientation(tiff: bytes) -> int:
    order = {b"II": "<", b"MM": ">"}.get(tiff[:2])
    if order is None or len(tiff) < 8:
        return 1
    (ifd,) = struct.unpack(order + "I", tiff[4:8])
    if ifd + 2 > len(tiff):
        return 1
    (count,) = struct.unpack(order + "H", tiff[ifd:ifd + 2])
    for n in range(min(count, 1000)):
        entry = ifd + 2 + 12 * n
        if entry + 12 > len(tiff):
            break
        tag, kind, values = struct.unpack(order + "HHI", tiff[entry:entry + 8])
        if tag == 0x0112 and kind == 3 and values >= 1:
            (value,) = struct.unpack(order + "H", tiff[entry + 8:entry + 10])
            return value if 1 <= value <= 8 else 1
    return 1


def strip_metadata(data: bytes) -> bytes | None:
    """The JPEG without EXIF/XMP, IPTC and comments; None if it isn't a well-formed JPEG."""
    found = _segments(data)
    if found is None:
        return None
    return b"\xff\xd8" + b"".join(data[s:e] for m, s, e in found if m not in _DROP)


def _error_text(r: httpx.Response) -> str:
    """Ollama's own error message (about the request, never the image), lowercased."""
    try:
        data = r.json()
        return str(data.get("error", "")).lower() if isinstance(data, dict) else ""
    except ValueError:
        return ""


# --- reply cleaning -----------------------------------------------------------------------

_THINK = re.compile(r"<think>.*?(</think>|$)", re.S | re.I)
_IMAGE_LINK = re.compile(r"!\[([^\]\n]*)\]\([^)\n]*\)")
_LINK = re.compile(r"\[([^\]\n]+)\]\([^)\n]*\)")
_FENCE = re.compile(r"```[\w-]*")
_RULE = re.compile(r"^\s*([-*_=]\s*){3,}$|^\s*\|?\s*:?-{3,}")
_MARKER = re.compile(r"^\s{0,3}(#{1,6}\s+|>\s?|[-*+\u2022]\s+|\d{1,2}[.)]\s+)")
_BOLD_LINE = re.compile(r"^\s*(\*\*|__).+(\*\*|__):?\s*$")
_EMPHASIS = re.compile(r"(?<![\w*_])[*_](?=\S)([^*_\n]+?)(?<=\S)[*_](?![\w*_])")
_PREAMBLE = re.compile(
    r"^((sure|okay|ok|certainly|of course)\s*[,!.]\s*)?"
    # "Here's a description of the image for your notes:", "Here is what the photo shows:"
    r"(here(?:'s| is)\b[^:.!?]{0,120}?\b(?:descri\w*|image|photo|picture|screenshot)\b"
    r"[^:.!?]{0,80}:\s*"
    r"|here(?:'s| is) (?:a |the |my )?(?:short |brief )?description"
    r"(?: of (?:the|this) image)?\s*[.\-]\s*|(?:image )?description\s*:\s*)?",
    re.I,
)
# An apology only when a refusal follows ("Sorry, I can't ..."): "Sorry we're closed" is a sign.
_APOLOGY = re.compile(
    r"^(i'?m sorry|i am sorry|sorry|i apologi[sz]e)\b[\s,.!]*(but\s+)?"
    r"(i\s*(cannot|can'?t|can not|am unable|am not able|'m unable|'m not able|won'?t|"
    r"do not|don'?t|will not)|that'?s not something|this (?:is|isn'?t))", re.I)
_CLAUSE = re.compile(r"\s+but\s+|[,;:]\s+|\s+[-\u2013\u2014]\s+")
_CANNOT = re.compile(r"^i( cannot| can'?t| can not| am unable| am not able|'m unable|'m not able)",
                     re.I)
_KEEP_FORMAT = {"\u200c", "\u200d"}  # joiners some scripts and emoji need


def clean(text: str) -> str | None:
    """Model reply → one plain paragraph of at most MAX_CHARS, or None if nothing is usable."""
    text = _THINK.sub(" ", text).replace("</think>", " ").replace("\u2019", "'")
    text = _IMAGE_LINK.sub(r"\1", text)
    text = _LINK.sub(r"\1", text)
    text = _FENCE.sub(" ", text).replace("`", "")
    lines: list[tuple[str, bool]] = []          # (text, was a heading / list item / bold line)
    for line in text.splitlines():
        if _RULE.match(line):
            continue
        marked = bool(_MARKER.match(line) or _BOLD_LINE.match(line))
        line = _MARKER.sub("", line).replace("|", " ")
        for mark in ("**", "__", "~~"):
            line = line.replace(mark, "")
        line = _EMPHASIS.sub(r"\1", line).strip()
        if not line:
            continue
        # List items and headings carry no full stop of their own: add one so they don't run on.
        if lines and (marked or lines[-1][1]) and lines[-1][0][-1] not in ".!?:;,":
            lines[-1] = (lines[-1][0] + ".", lines[-1][1])
        lines.append((line, marked))
    text = "".join(_plain(ch) for ch in " ".join(t for t, _ in lines))
    text = re.sub(r"\s+", " ", text).strip()
    text = _PREAMBLE.sub("", text, count=1).strip()
    if len(text) < MIN_CHARS or _refusal(text):
        return None
    return _cap(text)


def _refusal(text: str) -> bool:
    if _APOLOGY.match(text):
        return True
    if not _CANNOT.match(text) or len(text) >= 100:
        return False
    # "I can't read the date, but it's a receipt from ..." and "I cannot read the small print,
    # the image shows a parking ticket" still describe the image.
    rest = _CLAUSE.split(text, maxsplit=1)
    return len(rest) < 2 or len(rest[1].split()) < 3


def _plain(ch: str) -> str:
    cat = unicodedata.category(ch)
    if cat == "Cc":
        return " "
    if cat == "Cf" and ch not in _KEEP_FORMAT:
        return ""                    # invisible format characters, e.g. bidi overrides
    return ch


def _cap(text: str, limit: int = MAX_CHARS) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if end >= limit // 2:
        return cut[: end + 1]
    space = cut.rfind(" ")
    return (cut[:space] if space > 0 else cut[: limit - 1]).rstrip(" ,;:") + "…"
