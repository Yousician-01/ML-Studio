"""Trusted adapter result, never constructed from visitor input."""

from dataclasses import dataclass


@dataclass(frozen=True)
class RuntimeEndpoint:
    url: str
    container_id: str
    network_id: str = ""
    endpoint_id: str = ""
    started_at: str = ""
    restart_count: int = 0
