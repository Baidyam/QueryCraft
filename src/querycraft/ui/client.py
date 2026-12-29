"""HTTP client for the QueryCraft API, used by the Streamlit UI."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any, Literal

import httpx


class ApiError(Exception):
    """A request the user should see a friendly message for."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _friendly(resp: httpx.Response) -> str:
    try:
        detail = resp.json().get("detail")
    except ValueError:
        detail = None
    return _friendly_status(resp.status_code, detail, resp.headers.get("retry-after"))


def _friendly_status(status: int, raw_detail: Any, retry_after: str | None = None) -> str:
    detail = raw_detail if isinstance(raw_detail, str) else ""
    if status == 401:
        return "The API key is missing or not valid. Add a key in the sidebar."
    if status == 429:
        return detail + (f" Try again in {retry_after} s." if retry_after else "")
    if status == 422:
        return detail or "Please check the question (1 to 500 characters)."
    if status == 502:
        return "The language model provider is unavailable right now. Please try again."
    if status == 503:
        return detail or "The service is temporarily unavailable."
    return detail or f"The service returned an error (HTTP {status})."


def parse_sse(lines: Iterator[str]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Server-sent events -> (event, data) pairs. Comments (keepalives) are skipped."""
    kind, data = "message", list[str]()
    for line in lines:
        if not line:
            if data:
                yield kind, json.loads("\n".join(data))
            kind, data = "message", []
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            kind = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
    if data:
        yield kind, json.loads("\n".join(data))


class QueryCraftClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 90.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            transport=transport,
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
        )

    def health(self) -> dict[str, Any]:
        """Readiness of the API and its dependencies; never raises."""
        try:
            r = self._http.get("/readyz", timeout=3)
            data: dict[str, Any] = r.json()
            return data
        except (httpx.HTTPError, ValueError):
            return {"status": "unreachable", "checks": {}}

    def ask(self, question: str, *, session_id: str | None = None) -> dict[str, Any]:
        try:
            r = self._http.post("/v1/ask", json={"question": question, "session_id": session_id})
        except httpx.TimeoutException as e:
            raise ApiError("The question took too long to answer. Please try again.") from e
        except httpx.HTTPError as e:
            raise ApiError("Could not reach the QueryCraft API. Is it running?") from e
        if r.status_code != 200:
            raise ApiError(_friendly(r), r.status_code)
        data: dict[str, Any] = r.json()
        return data

    def ask_stream(
        self, question: str, *, session_id: str | None = None
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        """Yields the /v1/ask/stream events as they arrive, ending with ("done",
        full response). An `error` event, or a refused request, raises ApiError.
        Against an API without the stream endpoint it yields one "done"."""
        body = {"question": question, "session_id": session_id}
        try:
            with self._http.stream("POST", "/v1/ask/stream", json=body) as r:
                if r.status_code == 404:
                    yield "done", self.ask(question, session_id=session_id)
                    return
                if r.status_code != 200:
                    r.read()
                    raise ApiError(_friendly(r), r.status_code)
                for kind, data in parse_sse(r.iter_lines()):
                    if kind == "error":
                        status = int(data.get("status_code", 500))
                        raise ApiError(_friendly_status(status, data.get("detail")), status)
                    yield kind, data
                    if kind == "done":
                        return
        except httpx.TimeoutException as e:
            raise ApiError("The question took too long to answer. Please try again.") from e
        except httpx.HTTPError as e:
            raise ApiError("Could not reach the QueryCraft API. Is it running?") from e
        except ValueError as e:  # a malformed event
            raise ApiError("The service sent a reply the app could not read.") from e
        raise ApiError("The answer stream ended early. Please try again.")

    def feedback(
        self, query_id: str, rating: int, note: str | None = None
    ) -> Literal["recorded", "evicted", "failed"]:
        """'evicted': a thumbs-down also removed the answer from the shared cache."""
        try:
            r = self._http.post(
                "/v1/feedback", json={"query_id": query_id, "rating": rating, "note": note}
            )
        except httpx.HTTPError:
            return "failed"
        if r.status_code != 201:
            return "failed"
        try:
            evicted = bool(r.json().get("cache_evicted"))
        except ValueError:
            evicted = False
        return "evicted" if evicted else "recorded"
