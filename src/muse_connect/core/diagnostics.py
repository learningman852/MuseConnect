"""Safe diagnostic fields shared by IM, Web and background operations."""

from __future__ import annotations

from typing import Literal

import httpx
from curl_cffi.requests import WebSocketClosed
from curl_cffi.requests import exceptions as curl_errors

from muse_connect.account_proxy import AccountProxyError
from muse_connect.muse.base import MuseGatewayError
from muse_connect.proxy import ProxyRequiredError, ProxyValidationError

TransportFailure = Literal["timeout", "connection", "proxy"]
_PROXY_ERRORS = (
    ProxyRequiredError, ProxyValidationError, AccountProxyError, httpx.ProxyError, curl_errors.ProxyError,
)
_CONNECTION_ERRORS = (ConnectionError, httpx.NetworkError, curl_errors.ConnectionError, WebSocketClosed)


class MuseRequestError(MuseGatewayError):
    """Keep transport facts when discarding the upstream message and URL."""

    def __init__(
        self,
        message: str,
        *,
        timeout: bool = False,
        status: int | None = None,
        failure: TransportFailure | None = None,
    ):
        super().__init__(message)
        self.failure: TransportFailure | None = "timeout" if timeout else failure
        self.timeout = self.failure == "timeout"
        self.status_code = status


def transport_failure(error: Exception) -> TransportFailure | None:
    if isinstance(error, _PROXY_ERRORS) or isinstance(error.__cause__, _PROXY_ERRORS):
        return "proxy"
    if isinstance(error, MuseRequestError):
        return error.failure
    # curl's ConnectTimeout is also a ConnectionError.
    if isinstance(error, (TimeoutError, httpx.TimeoutException, curl_errors.Timeout)):
        return "timeout"
    if isinstance(error, _CONNECTION_ERRORS):
        return "connection"
    return None


def failure_fields(error: Exception) -> dict[str, str | int]:
    if failure := transport_failure(error):
        return {"failure": failure}
    status = (
        error.response.status_code
        if isinstance(error, httpx.HTTPStatusError)
        else getattr(error, "status_code", None)
    )
    if type(status) is int and 100 <= status <= 599:
        return {"status_code": status}
    return {}


def failure_reason(error: Exception) -> str:
    fields = failure_fields(error)
    if status := fields.get("status_code"):
        return f"HTTP {status}"
    return str(fields.get("failure", type(error).__name__))
