from __future__ import annotations

import re
import ssl

import httpx


def exception_chain(exc: BaseException):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__


def failure_details(exc: BaseException) -> dict:
    causes = []
    for current in exception_chain(exc):
        detail = {"type": type(current).__name__, "module": type(current).__module__}
        if isinstance(current, ssl.SSLError):
            for name in ("errno", "verify_code"):
                value = getattr(current, name, None)
                if isinstance(value, int):
                    detail[name] = value
            for name in ("library", "reason"):
                value = getattr(current, name, None)
                if isinstance(value, str) and re.fullmatch(r"[A-Z0-9_]{1,128}", value):
                    detail[name] = value
        causes.append(detail)
    return {"error_type": type(exc).__name__, "cause_types": [c["type"] for c in causes], "causes": causes,
            "status_code": getattr(exc, "status_code", None)}


def before_transmission(exc: BaseException) -> bool:
    for current in exception_chain(exc):
        if isinstance(current, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout):
            return True
        if isinstance(current, httpx.TransportError):
            return False
    return False


def retry_reason(exc: BaseException) -> str | None:
    causes = list(exception_chain(exc))
    fatal_reasons = {"CERTIFICATE_VERIFY_FAILED", "HOSTNAME_MISMATCH", "CERTIFICATE_REQUIRED",
                     "WRONG_VERSION_NUMBER", "NO_SHARED_CIPHER", "UNSUPPORTED_PROTOCOL"}
    if any(isinstance(cause, ssl.SSLCertVerificationError)
           or getattr(cause, "reason", None) in fatal_reasons for cause in causes):
        return None
    if any(isinstance(cause, ssl.SSLError) for cause in causes):
        return "tls_transport"
    return "pre_transmission" if before_transmission(exc) else None


def trace_request(evidence: dict):
    async def trace(event: str, info: dict):
        if not re.fullmatch(r"(?:connection|http11|http2|proxy|socks_proxy)\.[a-z0-9_.]+", event):
            return
        evidence["last_stage"] = event
        stages = evidence.setdefault("stages", [])
        if len(stages) < 64:
            stages.append(event)
        if event.endswith(".failed") and isinstance(info.get("exception"), BaseException):
            evidence["failure"] = failure_details(info["exception"])
    return trace
