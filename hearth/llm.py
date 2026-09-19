"""Model clients.

Cloud access goes through exactly one door, `EgressGuard.complete()`, which:
  1. refuses unless cloud is enabled in config and the task is allowed,
  2. accepts only `SafeText` (raw `str` is a TypeError),
  3. re-scans the payload and refuses if any identifier or deny-term slipped through,
  4. logs the request to the `egress` table *before* sending, so failed attempts are visible.

Local inference goes through `OllamaClient`, which only ever talks to the configured Ollama
server (localhost by default) and needs no guard: raw text may be read on-device.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass

import httpx

from . import config, pii
from .store import Store

PREVIEW_CHARS = 200
DEFAULT_MAX_TOKENS = 4096
TIMEOUT = httpx.Timeout(120.0, connect=10.0)

API_KEY_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "openai_compatible": "HEARTH_CLOUD_API_KEY",
}


class LocalLLMError(RuntimeError):
    """The local model could not be reached or failed; the run should stop, not guess."""


class OllamaClient:
    # One context size for every call: changing num_ctx makes Ollama reload the model.
    NUM_CTX = 4096
    TIMEOUT = httpx.Timeout(600.0, connect=5.0)  # first call may load the model (~2 min on 8 GB)

    def __init__(self, cfg: config.LocalLLM, http: httpx.Client | None = None):
        self.cfg = cfg
        # trust_env=False: raw text goes to this server, so a proxy from the environment or
        # System Settings must never sit in between (httpx doesn't exempt localhost from it).
        self.http = http or httpx.Client(trust_env=False)

    def problem(self) -> str | None:
        """Why the model can't be used right now (Ollama not reachable, model not pulled), or
        None. A quick check before a run, so a run with no model says so at once."""
        try:
            r = self.http.get(f"{self.cfg.url.rstrip('/')}/api/tags", timeout=3.0)
            r.raise_for_status()
            names = {str(m.get("name", "")).casefold() for m in r.json().get("models", [])}
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, AttributeError, TypeError):
            return f"Ollama unreachable at {self.cfg.url}"
        names |= {n.removesuffix(":latest") for n in names}
        wanted = self.cfg.model.casefold()
        if not names & {wanted, wanted.removesuffix(":latest")}:
            return f"{self.cfg.model} is not pulled; run `ollama pull {self.cfg.model}`"
        return None

    def chat_json(self, system: str, user: str, schema: dict, max_tokens: int = 512) -> str:
        """One structured-output chat turn. Returns the raw JSON text the model produced."""
        body = {
            "model": self.cfg.model,
            "stream": False,
            "think": False,
            "format": schema,
            "keep_alive": "10m",
            "options": {
                "temperature": 0.1,
                "num_ctx": self.NUM_CTX,
                "num_predict": max_tokens,
            },
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        url = f"{self.cfg.url.rstrip('/')}/api/chat"
        try:
            r = self.http.post(url, json=body, timeout=self.TIMEOUT)
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            raise LocalLLMError(f"Ollama unreachable at {self.cfg.url}: {type(e).__name__}") from e
        if r.status_code == 404:
            raise LocalLLMError(f"model {self.cfg.model!r} not found; run `ollama pull {self.cfg.model}`")
        if r.status_code >= 400:
            raise LocalLLMError(f"Ollama returned HTTP {r.status_code}")
        try:
            return r.json()["message"]["content"]
        except (ValueError, KeyError, TypeError) as e:
            raise LocalLLMError("unexpected Ollama response") from e


class EgressRefused(RuntimeError):
    """The guard declined to send; nothing left the machine."""


class CloudError(RuntimeError):
    """The provider call failed after the request was logged."""


@dataclass(frozen=True)
class CloudRequest:
    instructions: str
    content: str
    max_tokens: int


class CloudClient:
    provider = ""

    def __init__(self, cfg: config.CloudLLM, http: httpx.Client, api_key: str):
        self.cfg = cfg
        self.http = http
        self.api_key = api_key

    def send(self, req: CloudRequest) -> str:  # pragma: no cover - abstract
        raise NotImplementedError

    def _post(self, url: str, headers: dict, body: dict) -> dict:
        try:
            r = self.http.post(url, headers=headers, json=body, timeout=TIMEOUT)
        except httpx.HTTPError as e:
            raise CloudError(f"{self.provider}: {type(e).__name__}") from e
        if r.status_code >= 400:
            # The body may echo our request; keep only the status in the error.
            raise CloudError(f"{self.provider}: HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError as e:
            raise CloudError(f"{self.provider}: invalid JSON response") from e


class AnthropicClient(CloudClient):
    provider = "anthropic"
    url = "https://api.anthropic.com/v1/messages"

    def send(self, req: CloudRequest) -> str:
        data = self._post(
            self.url,
            {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"},
            {
                "model": self.cfg.model,
                "max_tokens": req.max_tokens,
                "system": req.instructions,
                "messages": [{"role": "user", "content": req.content}],
            },
        )
        parts = [b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"]
        if not parts:
            raise CloudError("anthropic: no text in response")
        return "".join(parts)


class OpenAIClient(CloudClient):
    """OpenAI and any OpenAI-compatible Chat Completions endpoint (OpenRouter, LM Studio, …)."""

    provider = "openai"

    def send(self, req: CloudRequest) -> str:
        base = self.cfg.url.rstrip("/") if self.cfg.url else "https://api.openai.com/v1"
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        data = self._post(
            f"{base}/chat/completions",
            headers,
            {
                "model": self.cfg.model,
                "max_tokens": req.max_tokens,
                "messages": [
                    {"role": "system", "content": req.instructions},
                    {"role": "user", "content": req.content},
                ],
            },
        )
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as e:
            raise CloudError(f"{self.provider}: unexpected response shape") from e
        if not isinstance(text, str):
            raise CloudError(f"{self.provider}: no text in response")
        return text


def make_client(cfg: config.CloudLLM, http: httpx.Client | None = None) -> CloudClient:
    api_key = os.environ.get(API_KEY_ENV[cfg.provider], "")
    if not api_key and cfg.provider != "openai_compatible":
        raise EgressRefused(
            f"cloud is enabled but {API_KEY_ENV[cfg.provider]} is not set"
        )
    cls = AnthropicClient if cfg.provider == "anthropic" else OpenAIClient
    client = cls(cfg, http or httpx.Client(), api_key)
    client.provider = cfg.provider
    return client


class EgressGuard:
    def __init__(
        self,
        cfg: config.Config,
        store: Store,
        redactor: pii.Redactor | None = None,
        client: CloudClient | None = None,
    ):
        self.cfg = cfg
        self.store = store
        self.redactor = redactor or pii.Redactor(cfg.privacy.deny_terms)
        self._client = client

    def allowed(self, task: str) -> bool:
        return self.cfg.cloud.enabled and task in self.cfg.cloud.tasks

    def complete(
        self,
        task: str,
        instructions: pii.SafeText,
        content: pii.SafeText,
        max_tokens: int = DEFAULT_MAX_TOKENS,
    ) -> str:
        """Send redacted text to the configured cloud model. The reply is untrusted text."""
        if not isinstance(instructions, pii.SafeText) or not isinstance(content, pii.SafeText):
            raise TypeError("cloud requests accept only SafeText; call Redactor.redact() first")
        if task not in config.CLOUD_TASKS:
            raise EgressRefused(f"task {task!r} may never use the cloud")
        if not self.cfg.cloud.enabled:
            raise EgressRefused("cloud is disabled in config")
        if task not in self.cfg.cloud.tasks:
            raise EgressRefused(f"cloud is not enabled for task {task!r}")

        payload = f"{instructions.text}\n\n{content.text}"
        # Defense in depth: the redactor already ran, so any finding here is a bug.
        leftovers = pii.scan(payload)
        if leftovers:
            kinds = ", ".join(sorted({f.kind for f in leftovers}))
            raise EgressRefused(f"payload still contains identifiers ({kinds})")
        if self.redactor.denied_term(payload) is not None:
            raise EgressRefused("payload mentions a deny-term")

        client = self._client or make_client(self.cfg.cloud)
        self._client = client
        encoded = payload.encode()
        self.store.log_egress(
            provider=client.provider,
            task=task,
            nbytes=len(encoded),
            preview=content.text[:PREVIEW_CHARS],
            sha256=hashlib.sha256(encoded).hexdigest(),
        )
        return client.send(CloudRequest(instructions.text, content.text, max_tokens))
