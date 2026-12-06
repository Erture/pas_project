"""HTTP-клиент с таймаутами, повторами и экспоненциальной паузой."""
from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger(__name__)

RETRY_STATUSES = {429, 500, 502, 503, 504}


class SourceUnavailable(RuntimeError):
    """Источник не ответил после всех повторов."""


class HttpClient:
    def __init__(self, timeout: float = 30, max_retries: int = 5, backoff: float = 2,
                 user_agent: str = "ParkCast/1.0", session: requests.Session | None = None,
                 sleep=time.sleep):
        self.timeout, self.max_retries, self.backoff = timeout, max_retries, backoff
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = user_agent
        self._sleep = sleep

    @classmethod
    def from_config(cls, cfg: dict) -> "HttpClient":
        h = cfg["http"]
        return cls(h["timeout_sec"], h["max_retries"], h["backoff_sec"], h["user_agent"])

    def request_json(self, method: str, url: str, **kwargs) -> tuple[dict, int, str]:
        """Возвращает (json, число попыток, итоговый URL)."""
        last_error = None
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self.session.request(method, url, timeout=self.timeout, **kwargs)
                if resp.status_code in RETRY_STATUSES:
                    retry_after = resp.headers.get("Retry-After")
                    wait = float(retry_after) if retry_after and retry_after.isdigit() else None
                    raise _Retryable(f"HTTP {resp.status_code}", wait)
                if resp.status_code >= 400:  # 4xx кроме 429 — повтор не поможет
                    raise SourceUnavailable(f"HTTP {resp.status_code}: {resp.text[:200]}")
                return resp.json(), attempt, resp.url
            except (_Retryable, requests.Timeout, requests.ConnectionError, ValueError) as e:
                last_error = e
                wait = getattr(e, "wait", None) or self.backoff * 2 ** (attempt - 1)
                if attempt < self.max_retries:
                    log.warning("%s %s: %s, попытка %d/%d, жду %.1f с",
                                method, url, e, attempt, self.max_retries, wait)
                    self._sleep(wait)
        raise SourceUnavailable(f"{url}: {last_error} после {self.max_retries} попыток")

    def get_json(self, url: str, params: dict | None = None):
        return self.request_json("GET", url, params=params)

    def post_json(self, url: str, data: dict | None = None):
        return self.request_json("POST", url, data=data)


class _Retryable(Exception):
    def __init__(self, msg: str, wait: float | None = None):
        super().__init__(msg)
        self.wait = wait
