"""Alerts for dead-lettered runs and for a circuit breaker opening."""

from __future__ import annotations

import logging
from typing import Protocol

import httpx

log = logging.getLogger("order_intake.alerts")


class AlertSink(Protocol):
    def send(self, title: str, detail: str) -> None: ...


class LogAlerts:
    def send(self, title: str, detail: str) -> None:
        log.warning("ALERT %s: %s", title, detail)


class SlackAlerts:
    """Posts to a Slack incoming webhook. An alert failure is logged, never raised."""

    def __init__(self, webhook_url: str, http: httpx.Client | None = None):
        self.url = webhook_url
        self.http = http or httpx.Client(timeout=5)

    def send(self, title: str, detail: str) -> None:
        try:
            r = self.http.post(self.url, json={"text": f"*{title}*\n{detail[:2500]}"})
            r.raise_for_status()
        except httpx.HTTPError as exc:
            log.error("Slack alert failed (%s); alert was: %s: %s", exc, title, detail)


class ListAlerts:
    """Keeps alerts in memory. Used by tests and the offline eval."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send(self, title: str, detail: str) -> None:
        self.sent.append((title, detail))
