"""A minimal OpenAI-compatible chat client (OpenRouter by default), plus a mock.

No SDK: one POST endpoint does not justify a dependency, and owning the call
makes the failure policy explicit. A bad key raises LLMAuthError at once and is
never retried, so a broken key costs one request, not a retry storm.
"""

from __future__ import annotations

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
    def __init__(self, api_key: str, model: str, base_url: str, client: httpx.Client | None = None):
        self.model = model
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.client = client or httpx.Client(timeout=90)
        self.headers = {"Authorization": f"Bearer {api_key}"}

    def complete(self, system: str, user: str, retries: int = 2) -> Completion:
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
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
                error = f"LLM busy ({r.status_code})"
            if attempt < retries:
                time.sleep(2 ** (attempt + 1))
        raise LLMError(error)


class MockLLM:
    """Used until a key is configured: flags the first added line, costs nothing."""

    model = "mock"

    def complete(self, system: str, user: str, retries: int = 2) -> Completion:
        m = re.search(r"^L(\d+) \+", user, re.M)
        if not m:
            return Completion('{"comments": []}')
        return Completion(
            '{"comments": [{"line": %s, "severity": "low", "category": "maintainability", '
            '"message": "Mock review: set OPENROUTER_API_KEY for real reviews."}]}' % m[1]
        )


def from_env() -> OpenRouterLLM | MockLLM:
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        return MockLLM()
    return OpenRouterLLM(
        api_key=key,
        # "or": an Actions variable that is unset arrives as an empty string, not missing.
        model=os.environ.get("LLM_MODEL") or "meta-llama/llama-3.3-70b-instruct:free",
        base_url=os.environ.get("LLM_BASE_URL") or "https://openrouter.ai/api/v1",
    )
