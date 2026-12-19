"""A minimal OpenAI-compatible chat client (OpenRouter by default), plus a mock.

No SDK: one POST endpoint does not justify a dependency, and owning the call
makes the failure policy explicit. A bad key raises LLMAuthError at once and is
never retried, so a broken key costs one request, not a retry storm.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass

import httpx


class LLMError(Exception):
    pass


class LLMAuthError(LLMError):
    """The key was rejected. Callers must stop, not retry."""


@dataclass
class Completion:
    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0


class OpenRouterLLM:
    def __init__(self, api_key: str, model: str, base_url: str, client: httpx.Client | None = None,
                 max_output_tokens: int = 4000, reasoning_effort: str = "low", retries: int = 2):
        self.model, self.retries = model, retries
        self.max_output_tokens, self.reasoning_effort = max_output_tokens, reasoning_effort
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.client = client or httpx.Client(timeout=90)
        self.headers = {"Authorization": f"Bearer {api_key}"}

    def complete(self, system: str, user: str, retries: int | None = None) -> Completion:
        retries = self.retries if retries is None else retries
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            # JSON mode where the model supports it; review.parse_reply still validates every reply.
            "response_format": {"type": "json_object"},
            # Output cap includes the model's hidden reasoning; low effort keeps reviews cheap and fast.
            "max_tokens": self.max_output_tokens,
            "reasoning": {"effort": self.reasoning_effort, "exclude": True},
        }
        for attempt in range(retries + 1):
            try:
                r = self.client.post(self.url, json=body, headers=self.headers)
            except httpx.TransportError as e:
                error: str = f"network error: {e}"
            else:
                if r.status_code in (401, 403):
                    raise LLMAuthError(f"LLM key rejected ({r.status_code})")
                if r.status_code == 200:
                    data = r.json()
                    if "choices" not in data:  # OpenRouter can return 200 with an error body
                        raise LLMError(f"LLM error: {data.get('error', data)}")
                    usage = data.get("usage") or {}
                    return Completion(
                        text=data["choices"][0]["message"]["content"] or "",
                        prompt_tokens=usage.get("prompt_tokens", 0),
                        completion_tokens=usage.get("completion_tokens", 0),
                    )
                if r.status_code != 429 and r.status_code < 500:
                    raise LLMError(f"LLM request failed ({r.status_code}): {r.text[:200]}")
                # Keep the provider's reason: "upstream rate-limited" and "daily limit" need different fixes.
                error = f"LLM busy ({r.status_code}): {r.text[:160]}"
            if attempt < retries:
                time.sleep(2 ** (attempt + 1))
        raise LLMError(error)


class MockLLM:
    """Used until a key is configured: flags the first added line, costs nothing."""

    model = "mock"

    def complete(self, system: str, user: str, retries: int = 2) -> Completion:
        m = re.search(r"^File: (.+)\n(?:.*\n)*?L(\d+) \+", user, re.M)
        if not m:
            return Completion('{"comments": []}')
        return Completion(json.dumps({"comments": [{
            "path": m[1], "line": int(m[2]), "severity": "low", "category": "maintainability",
            "message": "Mock review: set OPENROUTER_API_KEY for real reviews."}]}))


# Caught 6/6 planted bugs in eval/ (prompt v3). z-ai/glm-5.3:free scores higher on coding
# benchmarks but was rate-limited upstream when tested; set LLM_MODEL to try it.
DEFAULT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b:free"


def from_env() -> OpenRouterLLM | MockLLM:
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        return MockLLM()
    return OpenRouterLLM(
        api_key=key,
        # "or": an Actions variable that is unset arrives as an empty string, not missing.
        model=os.environ.get("LLM_MODEL") or DEFAULT_MODEL,
        base_url=os.environ.get("LLM_BASE_URL") or "https://openrouter.ai/api/v1",
        max_output_tokens=int(os.environ.get("LLM_MAX_OUTPUT_TOKENS") or 4000),
        reasoning_effort=os.environ.get("LLM_REASONING_EFFORT") or "low",
    )
