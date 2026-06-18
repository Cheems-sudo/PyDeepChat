from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator
from threading import Lock
from typing import Any

import httpx

from config import (
    DEEPSEEK_API_KEY,
    DEEPSEEK_BASE_URL,
    DEEPSEEK_MODEL,
    DEEPSEEK_RETRIES,
    DEEPSEEK_TIMEOUT,
)


class RequestCancelled(Exception):
    pass


class DeepSeekError(Exception):
    pass


class DeepSeekConfigurationError(DeepSeekError):
    pass


class DeepSeekAPIError(DeepSeekError):
    pass


class DeepSeekNetworkError(DeepSeekError):
    pass


class DeepSeekResponseError(DeepSeekError):
    pass


class DeepSeekClient:
    def __init__(
        self,
        api_key: str = DEEPSEEK_API_KEY,
        base_url: str = DEEPSEEK_BASE_URL,
        model: str = DEEPSEEK_MODEL,
        timeout: int = DEEPSEEK_TIMEOUT,
        retries: int = DEEPSEEK_RETRIES,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = httpx.Timeout(timeout, connect=15)
        self.retries = retries
        self._active_response: httpx.Response | None = None
        self._active_response_lock = Lock()
        self.client = self._create_client()

    def _create_client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
            headers={"Content-Type": "application/json"},
        )

    def chat(self, messages: list[dict[str, str]]) -> str:
        data = self._request_json(messages, stream=False)
        return self._extract_content(data)

    def validate_configuration(self) -> None:
        self._ensure_api_key()

    def stream_chat(
        self,
        messages: list[dict[str, str]],
        should_cancel: Callable[[], bool] | None = None,
    ) -> Iterator[str]:
        for kind, content in self.stream_chat_events(messages, should_cancel):
            if kind == "content":
                yield content

    def stream_chat_events(
        self,
        messages: list[dict[str, str]],
        should_cancel: Callable[[], bool] | None = None,
    ) -> Iterator[tuple[str, str]]:
        self._ensure_api_key()
        self._ensure_client_open()
        payload = self._payload(messages, stream=True)
        emitted_any_chunk = False
        last_error: Exception | None = None

        for attempt in range(self.retries + 1):
            self._raise_if_cancelled(should_cancel)
            try:
                with self.client.stream("POST", "/chat/completions", json=payload, headers=self._auth_headers()) as response:
                    self._set_active_response(response)
                    try:
                        response.raise_for_status()
                        for line in response.iter_lines():
                            self._raise_if_cancelled(should_cancel)
                            if not line or not line.startswith("data:"):
                                continue
                            data = line.removeprefix("data:").strip()
                            if data == "[DONE]":
                                return
                            kind, chunk = self._extract_stream_delta(_loads_json(data))
                            if chunk:
                                emitted_any_chunk = True
                                yield kind, chunk
                        return
                    finally:
                        self._set_active_response(None)
            except RequestCancelled:
                raise
            except httpx.HTTPStatusError as exc:
                self._raise_if_cancelled(should_cancel)
                if emitted_any_chunk or exc.response.status_code < 500 or attempt == self.retries:
                    raise DeepSeekAPIError(_format_http_error(exc.response)) from exc
                last_error = exc
            except httpx.TimeoutException as exc:
                self._raise_if_cancelled(should_cancel)
                if emitted_any_chunk or attempt == self.retries:
                    raise DeepSeekNetworkError("DeepSeek API request timed out.") from exc
                last_error = exc
            except httpx.TransportError as exc:
                self._raise_if_cancelled(should_cancel)
                if emitted_any_chunk or attempt == self.retries:
                    raise DeepSeekNetworkError(f"Could not connect to DeepSeek API: {exc}") from exc
                last_error = exc

            time.sleep(0.5 * (2**attempt))

        if last_error is not None:
            raise DeepSeekNetworkError("DeepSeek API streaming request failed.") from last_error
        raise DeepSeekNetworkError("DeepSeek API streaming request failed.")

    def close(self) -> None:
        self.client.close()

    def cancel_active_request(self) -> None:
        with self._active_response_lock:
            response = self._active_response
        if response is not None:
            response.close()

    def _set_active_response(self, response: httpx.Response | None) -> None:
        with self._active_response_lock:
            self._active_response = response

    def _request_json(self, messages: list[dict[str, str]], stream: bool) -> dict[str, Any]:
        self._ensure_api_key()
        self._ensure_client_open()
        last_error: Exception | None = None

        for attempt in range(self.retries + 1):
            try:
                response = self.client.post(
                    "/chat/completions",
                    json=self._payload(messages, stream=stream),
                    headers=self._auth_headers(),
                )
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code < 500 or attempt == self.retries:
                    raise DeepSeekAPIError(_format_http_error(exc.response)) from exc
                last_error = exc
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt == self.retries:
                    last_error = exc
                    break
                last_error = exc
            time.sleep(0.5 * (2**attempt))

        if isinstance(last_error, httpx.TimeoutException):
            raise DeepSeekNetworkError("DeepSeek API request timed out.") from last_error
        if isinstance(last_error, httpx.TransportError):
            raise DeepSeekNetworkError(f"Could not connect to DeepSeek API: {last_error}") from last_error
        raise DeepSeekNetworkError("DeepSeek API request failed.")

    def _payload(self, messages: list[dict[str, str]], stream: bool) -> dict[str, Any]:
        return {
            "model": self.model,
            "messages": messages,
            "stream": stream,
        }

    def _ensure_api_key(self) -> None:
        if not self.api_key:
            raise DeepSeekConfigurationError("DEEPSEEK_API_KEY is not configured.")
        try:
            self.api_key.encode("ascii")
        except UnicodeEncodeError as exc:
            raise DeepSeekConfigurationError("DEEPSEEK_API_KEY contains invalid characters.") from exc

    def _auth_headers(self) -> dict[str, str]:
        self._ensure_api_key()
        return {"Authorization": f"Bearer {self.api_key}"}

    def _ensure_client_open(self) -> None:
        if self.client.is_closed:
            self.client = self._create_client()

    @staticmethod
    def _raise_if_cancelled(should_cancel: Callable[[], bool] | None) -> None:
        if should_cancel is not None and should_cancel():
            raise RequestCancelled("Generation stopped.")

    @staticmethod
    def _extract_content(data: dict[str, Any]) -> str:
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise DeepSeekResponseError("DeepSeek API returned an unexpected response format.") from exc

        if not isinstance(content, str):
            raise DeepSeekResponseError("DeepSeek API returned an unexpected response format.")
        return content

    @staticmethod
    def _extract_stream_delta(data: dict[str, Any]) -> tuple[str, str]:
        try:
            delta = data["choices"][0]["delta"]
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise DeepSeekResponseError("DeepSeek API returned an unexpected streaming response format.") from exc

        if not isinstance(delta, dict):
            raise DeepSeekResponseError("DeepSeek API returned an unexpected streaming response format.")

        content = delta.get("content")
        if not isinstance(content, str):
            if content is not None:
                raise DeepSeekResponseError("DeepSeek API returned an unexpected streaming response format.")
        if content:
            return "content", content

        reasoning_content = delta.get("reasoning_content")
        if reasoning_content is None:
            return "empty", ""
        if not isinstance(reasoning_content, str):
            raise DeepSeekResponseError("DeepSeek API returned an unexpected streaming response format.")
        return "reasoning", reasoning_content


def _loads_json(data: str) -> dict[str, Any]:
    value = json.loads(data)
    if not isinstance(value, dict):
        raise DeepSeekResponseError("DeepSeek API returned an unexpected streaming response format.")
    return value


def _format_http_error(response: httpx.Response) -> str:
    detail = _redact_secrets(response.text.strip())
    if len(detail) > 500:
        detail = detail[:500] + "..."
    if detail:
        return f"DeepSeek API request failed: HTTP {response.status_code}. {detail}"
    return f"DeepSeek API request failed: HTTP {response.status_code}."


def _redact_secrets(text: str) -> str:
    return re.sub(r"sk-[A-Za-z0-9_-]+", "sk-***", text)
