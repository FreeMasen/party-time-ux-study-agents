"""Chat completions against an OpenAI-compatible API (Vultr Inference by
default), with tool calling, retries and token accounting. `StubLLM` stands
in for it when testing the harness without a key.
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_BASE_URL = "https://api.vultrinference.com/v1"
KEY_ENV = "VULTR_SERVERLESS_INFERENCE_API_KEY"
DEFAULT_KEY_FILE = Path.home() / ".config" / "vultr" / "inference.key"


class LLMError(Exception):
    pass


class LLM:
    def __init__(self, base_url: str, key: str, model: str, temperature: float, max_concurrency: int,
                 log_path: Path | None = None, reasoning_effort: str = ""):
        self.base_url, self.key, self.model, self.temperature = base_url.rstrip("/"), key, model, temperature
        self.reasoning_effort = reasoning_effort
        self.retry_reasons: dict[str, int] = {}
        self.gate = threading.Semaphore(max_concurrency)
        self.lock = threading.Lock()
        self.calls = self.prompt_tokens = self.completion_tokens = self.errors = 0
        self.log = open(log_path, "a") if log_path else None

    def models(self) -> list[str]:
        """The models this key can use."""
        for path in ("/chat/models", "/models"):
            try:
                data = self._request("GET", path)
            except LLMError:
                continue
            items = data.get("data") or data.get("models") or []
            return [m.get("id") or m.get("name") for m in items if isinstance(m, dict)]
        raise LLMError("couldn't list models")

    def chat(self, messages: list[dict], tools: list[dict] | None = None, json_mode: bool = False,
             max_tokens: int = 1200, who: str = "", reasoning_effort: str | None = None) -> dict:
        """One completion; returns the assistant message (with any tool_calls)."""
        body = {"model": self.model, "messages": messages, "temperature": self.temperature, "max_tokens": max_tokens}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        effort = reasoning_effort if reasoning_effort is not None else self.reasoning_effort
        if effort:
            body["reasoning_effort"] = effort
        with self.gate:
            started = time.time()
            data = self._request("POST", "/chat/completions", body)
        msg = data["choices"][0]["message"]
        usage = data.get("usage") or {}
        with self.lock:
            self.calls += 1
            self.prompt_tokens += usage.get("prompt_tokens", 0)
            self.completion_tokens += usage.get("completion_tokens", 0)
            if self.log:
                self.log.write(json.dumps({"who": who, "secs": round(time.time() - started, 2), "usage": usage}) + "\n")
                self.log.flush()
        return msg

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        # Short, capped backoff: at 15 seconds a simulated day, a long wait
        # means an agent acts days late.
        delay, attempts = 1.0, 9
        for attempt in range(attempts):
            req = urllib.request.Request(
                self.base_url + path, method=method,
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"})
            try:
                return json.loads(urllib.request.urlopen(req, timeout=180).read())
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")[:500]
                retryable = e.code in (429, 500, 502, 503, 504) and attempt < attempts - 1
                with self.lock:
                    self.retry_reasons[str(e.code)] = self.retry_reasons.get(str(e.code), 0) + 1
                    if self.log and self.retry_reasons[str(e.code)] <= 5:
                        headers = {k: v for k, v in e.headers.items()
                                   if any(w in k.lower() for w in ("retry", "limit", "reset"))}
                        self.log.write(json.dumps({"http_error": e.code, "path": path, "body": detail,
                                                   "headers": headers}) + "\n")
                        self.log.flush()
                if not retryable:
                    raise LLMError(f"{e.code} from {path}: {detail}") from None
                with self.lock:
                    self.errors += 1
                wait = _retry_after(e.headers.get("Retry-After")) or delay
                time.sleep(min(20.0, wait) + random.random())
                delay = min(20.0, delay * 2)
            except (urllib.error.URLError, TimeoutError) as e:
                with self.lock:
                    self.retry_reasons["network"] = self.retry_reasons.get("network", 0) + 1
                if attempt == attempts - 1:
                    raise LLMError(f"couldn't reach {self.base_url}: {e}") from None
                with self.lock:
                    self.errors += 1
                time.sleep(delay)
                delay = min(20.0, delay * 2)
        raise LLMError("gave up after retries")

    def usage(self) -> dict:
        return {"model": self.model, "calls": self.calls, "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens, "retries": self.errors,
                "retry_reasons": dict(self.retry_reasons)}


def _retry_after(value: str | None) -> float | None:
    try:
        return float(value) if value else None
    except ValueError:
        return None


def read_key(key_file: Path | None) -> str:
    import os
    if os.environ.get(KEY_ENV):
        return os.environ[KEY_ENV].strip()
    path = key_file or DEFAULT_KEY_FILE
    if path.exists():
        return path.read_text().strip()
    raise SystemExit(f"no API key: set {KEY_ENV} or put it in {path} (chmod 600)")


class StubLLM:
    """Plays every agent with simple canned behavior, for testing the
    harness: opens links it was sent, RSVPs, answers texts, fills surveys."""

    model = "stub"

    def __init__(self, seed: int = 1):
        self.rng = random.Random(seed)
        self.lock = threading.Lock()
        self.calls = 0

    def chat(self, messages, tools=None, json_mode=False, max_tokens=1200, who="", reasoning_effort=None):
        with self.lock:
            self.calls += 1
            rng = random.Random(self.rng.random())
        time.sleep(0.05)
        last = messages[-1]
        if json_mode:
            return {"role": "assistant", "content": json.dumps(self._survey(rng))}
        if tools is None:
            return {"role": "assistant", "content": "Earlier this year: things happened."}
        if last["role"] == "tool":
            result = last["content"]
            if "link: http" in result and "Lindqvist" in result:  # Maya's `guest list`
                pairs = re.findall(r"^\s*\d+\s+(\w+)[^\n]*\n\s*link: (\S+)", result, re.M)
                body = "Your party-time links!\n" + "\n".join(f"{n}: {u}" for n, u in pairs if n != "Maya")
                return self._call("text", {"to": "group", "message": body})
            if "[form" in result and "response" in result and rng.random() < 0.7:
                form = re.search(r"\[form (\d+)\] POST /events/\d+/rsvp", result)
                if form:
                    return self._call("submit_form", {"form": int(form.group(1)),
                                                      "fields": {"response": rng.choice(["yes", "maybe", "no"])}})
            if "[link" in result and "/events/" in result and rng.random() < 0.5:
                m = re.search(r"\[link (\d+): [^\]]+\]", result.split("Your parties")[-1])
                if m:
                    return self._call("click_link", {"link": int(m.group(1))})
            return {"role": "assistant", "content": "done"}
        prompt = last["content"]
        me = re.search(r"You are (\w+) \w+, \d+", messages[0]["content"]).group(1)
        if last["role"] == "user" and "party_admin" in json.dumps(tools) and "Day one" in prompt:
            return self._call("party_admin", {"command": "guest list"})
        mine = re.search(rf"{me}[^\n]*?(https?://127\.0\.0\.1:\d+/i/[0-9a-f]+)", prompt)
        if mine and rng.random() < 0.9:
            return self._call("open_url", {"url": mine.group(1)})
        if "From " in prompt and rng.random() < 0.5:
            sender = re.search(r"From (\w+)", prompt)
            if sender:
                return self._call("text", {"to": sender.group(1), "message": "sounds good!"})
        if "/events" in prompt or rng.random() < 0.3:
            return self._call("open_url", {"url": "/events"})
        return {"role": "assistant", "content": "nothing today"}

    @staticmethod
    def _call(name: str, args: dict) -> dict:
        return {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"call_{random.randrange(1 << 30)}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(args)}}]}

    @staticmethod
    def _survey(rng):
        return {"sus": [rng.randint(1, 5) for _ in range(10)], "tasks": {}, "nps": rng.randint(0, 10),
                "liked": ["stub"], "disliked": ["stub"], "wish": ["stub"], "story": "A stub year."}

    def usage(self):
        return {"model": "stub", "calls": self.calls}
