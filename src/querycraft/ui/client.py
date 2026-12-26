"""HTTP client for the QueryCraft API, used by the Streamlit UI."""

from __future__ import annotations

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
    detail = detail if isinstance(detail, str) else ""
    if resp.status_code == 401:
        return "The API key is missing or not valid. Add a key in the sidebar."
    if resp.status_code == 429:
        wait = resp.headers.get("retry-after")
        return detail + (f" Try again in {wait} s." if wait else "")
    if resp.status_code == 422:
        return detail or "Please check the question (1 to 500 characters)."
    if resp.status_code == 502:
        return "The language model provider is unavailable right now. Please try again."
    if resp.status_code == 503:
        return detail or "The service is temporarily unavailable."
    return detail or f"The service returned an error (HTTP {resp.status_code})."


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
