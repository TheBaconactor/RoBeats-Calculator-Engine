"""Service boundary exceptions."""

from __future__ import annotations


class RequestError(ValueError):
    """A bad request from the caller -> HTTP 400 (an internal failure -> 500)."""


class RequestTooLarge(RequestError):
    """The request body exceeds the configured cap -> HTTP 413."""


class ServiceNotReady(RuntimeError):
    """The service is draining for a code update -> HTTP 503."""
