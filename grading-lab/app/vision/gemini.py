"""Google Gemini native vision provider over ``v1beta/models/{model}:generateContent``.

Uses stdlib ``urllib`` only (zero extra dependencies) and speaks Gemini's native
multimodal JSON mode (``inline_data`` + ``responseMimeType: application/json``).
"""

from __future__ import annotations

import json
import random
import socket
import time
import urllib.error
import urllib.request
from typing import Any

from .deepseek import VisionError, _strip_fences, encode_jpeg
from .prompts import SYSTEM_PROMPT, build_user_prompt
from .types import DEFECTS, SEVERITIES, VisionUsage, ZoneFinding, ZoneRequest

__all__ = ["GeminiVisionProvider"]


class GeminiVisionProvider:
    """Calls Gemini ``generateContent`` with one zone crop and expects strict JSON."""

    name = "gemini"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "gemini-flash-lite-latest",
        base_url: str = "https://generativelanguage.googleapis.com",
        timeout_s: float = 60.0,
        max_retries: int = 3,
        max_tokens: int = 600,
    ) -> None:
        if not api_key:
            raise VisionError("GEMINI_API_KEY is empty")
        self._key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.max_tokens = max_tokens

    def inspect(self, req: ZoneRequest) -> tuple[list[ZoneFinding], VisionUsage]:
        payload = self._payload(req)
        usage = VisionUsage(requests=1, images=1)

        data = self._post_with_retry(payload, usage)
        meta = data.get("usageMetadata") or {}
        usage.prompt_tokens += int(meta.get("promptTokenCount", 0))
        usage.completion_tokens += int(meta.get("candidatesTokenCount", 0))

        candidates = data.get("candidates") or []
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
        content = "".join(str(p.get("text") or "") for p in parts).strip()
        if not content:
            raise VisionError("gemini returned empty content", retryable=True)

        try:
            body = json.loads(_strip_fences(content))
        except json.JSONDecodeError as exc:
            raise VisionError(f"invalid json from gemini: {exc}", retryable=True) from exc

        return self._validate(body, req), usage

    def _payload(self, req: ZoneRequest) -> dict[str, Any]:
        b64 = encode_jpeg(req.image)
        return {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": build_user_prompt(req.zone, req.side)},
                        {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0,
                "maxOutputTokens": self.max_tokens,
                "responseMimeType": "application/json",
            },
        }

    def _post_with_retry(self, payload: dict[str, Any], usage: VisionUsage) -> dict[str, Any]:
        last: Exception | None = None
        for attempt in range(self.max_retries + 1):
            if attempt:
                usage.retries += 1
                time.sleep(min(8.0, 1.0 * (2 ** (attempt - 1))) + random.random() * 0.4)
            try:
                return self._post(payload)
            except VisionError as exc:
                last = exc
                if not exc.retryable:
                    raise
        assert last is not None
        raise last

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}/v1beta/models/{self.model}:generateContent"
        raw = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=raw,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-goog-api-key": self._key,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            retryable = exc.code in {408, 429, 500, 502, 503, 504}
            raise VisionError(f"HTTP {exc.code}: {body}", status=exc.code, retryable=retryable) from exc
        except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
            raise VisionError(f"network error: {exc}", retryable=True) from exc

    def _validate(self, body: Any, req: ZoneRequest) -> list[ZoneFinding]:
        if not isinstance(body, dict):
            return []
        raw_list = body.get("findings")
        if not isinstance(raw_list, list):
            return []
        out: list[ZoneFinding] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            defect = str(item.get("defect") or "").strip().lower()
            sev = str(item.get("severity") or "minor").strip().lower()
            if defect not in DEFECTS:
                continue
            if sev not in SEVERITIES:
                sev = "minor"
            try:
                conf = float(item.get("confidence", 0.7))
            except (TypeError, ValueError):
                conf = 0.7
            conf = max(0.0, min(1.0, conf))
            evidence = str(item.get("evidence") or "").strip()[:200]
            out.append(
                ZoneFinding(
                    zone=req.zone,
                    side=req.side,
                    defect=defect,
                    severity=sev,
                    confidence=conf,
                    evidence=evidence,
                )
            )
        return out
