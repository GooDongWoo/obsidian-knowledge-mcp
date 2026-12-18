"""Stdlib-only HTTP client, readiness wait loop, and formatters for CLI daemon commands."""

from __future__ import annotations

import json
import math
import sys
import time
from typing import Any, Callable, TextIO
import urllib.error
import urllib.request

from .config import normalize_daemon_base_url, resolve_local_connect_host


EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DAEMON_NOT_RUNNING = 2
EXIT_DAEMON_NOT_READY = 3
EXIT_TIMEOUT = 4
EXIT_AUTH_ERROR = 5

_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class DaemonClientError(RuntimeError):
    exit_code = EXIT_ERROR

    def __init__(self, message: str, *, code: str | None = None, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        if exit_code is not None:
            self.exit_code = exit_code


class DaemonNotRunningError(DaemonClientError):
    exit_code = EXIT_DAEMON_NOT_RUNNING


class DaemonNotReadyError(DaemonClientError):
    exit_code = EXIT_DAEMON_NOT_READY


class DaemonTimeoutError(DaemonClientError):
    exit_code = EXIT_TIMEOUT


class DaemonApiError(DaemonClientError):
    exit_code = EXIT_ERROR


class DaemonAuthError(DaemonClientError):
    exit_code = EXIT_AUTH_ERROR


def _resolve_base_url(host: str, port: int, base_url: str | None = None) -> str:
    if base_url:
        return normalize_daemon_base_url(base_url)
    return f"http://{resolve_local_connect_host(host)}:{port}"


def _remote_unreachable_error(resolved_base: str) -> DaemonNotRunningError:
    return DaemonNotRunningError(
        f"Remote daemon at {resolved_base} is unreachable. Check host power/daemon status and network/VPN connectivity.",
        code="remote_daemon_unreachable",
    )


def configure_console_utf8() -> None:
    """Prevent CP949/Windows console encoding errors when printing non-ASCII text."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def validate_positive_timeout(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise DaemonApiError(f"{name} must be a finite positive number.", code="invalid_argument")
    return float(value)


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError):
        return True
    return False


def get_health(
    host: str,
    port: int,
    *,
    timeout: float = 1.0,
    base_url: str | None = None,
) -> dict[str, Any] | None:
    """Return parsed /health JSON payload when reachable, or None when unreachable."""
    resolved_base = _resolve_base_url(host, port, base_url)
    req = urllib.request.Request(f"{resolved_base}/health", method="GET")
    try:
        with _LOCAL_OPENER.open(req, timeout=timeout) as response:
            if response.status != 200:
                return None
            body = json.loads(response.read().decode("utf-8"))
            return body if isinstance(body, dict) else {"status": "unknown"}
    except Exception:
        return None


def _http_json(
    method: str,
    host: str,
    port: int,
    path: str,
    *,
    payload: dict[str, Any] | None = None,
    timeout: float,
    timeout_message: str | None = None,
    token: str | None = None,
    base_url: str | None = None,
    remote_mode: bool = False,
) -> dict[str, Any]:
    resolved_base = _resolve_base_url(host, port, base_url)
    data: bytes | None = None
    headers: dict[str, str] = {"Accept": "application/json"}
    clean_token = token.strip() if isinstance(token, str) else ""
    if clean_token:
        headers["Authorization"] = f"Bearer {clean_token}"
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(f"{resolved_base}{path}", data=data, headers=headers, method=method)
    try:
        with _LOCAL_OPENER.open(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise DaemonApiError("Daemon returned an unexpected response shape.", code="invalid_response")
            return parsed
    except urllib.error.HTTPError as exc:
        body_code: str | None = None
        body_error: str | None = None
        try:
            err_body = json.loads(exc.read().decode("utf-8"))
            if isinstance(err_body, dict):
                body_code = err_body.get("code")
                body_error = err_body.get("error")
        except Exception:
            pass
        if exc.code == 401:
            raise DaemonAuthError(
                body_error
                or "Authentication failed (401). Run 'knowledge-mcp login <url>' or check KNOWLEDGE_API_TOKEN.",
                code=body_code or "unauthorized",
            ) from None
        if exc.code == 429:
            raise DaemonApiError(
                body_error or "Too many requests (429). Retry later.",
                code=body_code or "rate_limited",
            ) from None
        message = body_error or f"Daemon returned HTTP {exc.code}."
        if exc.code == 503:
            raise DaemonNotReadyError(message, code=body_code) from None
        raise DaemonApiError(message, code=body_code) from None
    except Exception as exc:
        if _is_timeout_error(exc):
            raise DaemonTimeoutError(timeout_message or f"Request timed out after {timeout}s.", code="timeout") from None
        if isinstance(exc, urllib.error.URLError) or isinstance(exc, OSError):
            if remote_mode:
                raise _remote_unreachable_error(resolved_base) from None
            raise DaemonNotRunningError(
                f"Daemon is not running on {resolved_base}. Run 'knowledge-mcp daemon start' first.",
                code="daemon_not_running",
            ) from None
        if isinstance(exc, DaemonClientError):
            raise
        raise DaemonApiError(f"Unexpected daemon client error: {type(exc).__name__}", code="client_error") from None


def _emit(stderr: TextIO | None, message: str) -> None:
    target = sys.stderr if stderr is None else stderr
    print(message, file=target, flush=True)


def _ensure_ready(
    host: str,
    port: int,
    *,
    wait_states: frozenset[str],
    auto_start: bool,
    wait: bool,
    deadline: float,
    start_daemon: Callable[[], int] | None,
    stderr: TextIO | None,
    poll_interval: float,
    base_url: str | None = None,
    remote_mode: bool = False,
    health_timeout: float = 1.0,
) -> None:
    resolved_base = _resolve_base_url(host, port, base_url)
    if remote_mode:
        auto_start = False

    health = get_health(host, port, timeout=health_timeout, base_url=base_url)
    if health is None:
        if remote_mode:
            raise _remote_unreachable_error(resolved_base)
        if not auto_start:
            raise DaemonNotRunningError(
                f"Daemon is not running on {resolved_base}. Run 'knowledge-mcp daemon start' or omit --no-auto-start.",
                code="daemon_not_running",
            )
        if start_daemon is None:
            raise DaemonNotRunningError(
                f"Daemon is not running on {resolved_base} and no launcher was configured.",
                code="daemon_not_running",
            )
        _emit(stderr, "Daemon is not running; starting...")
        start_daemon()
        health = get_health(host, port, timeout=health_timeout, base_url=base_url)

    last_reported: str | None = None
    while True:
        if health is None:
            if remote_mode:
                raise _remote_unreachable_error(resolved_base)
            if time.monotonic() >= deadline:
                raise DaemonTimeoutError(
                    f"Timed out waiting for daemon listener on {resolved_base}.",
                    code="wait_timeout",
                )
            time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
            health = get_health(host, port, timeout=health_timeout, base_url=base_url)
            continue

        state = str(health.get("status", "unknown"))
        if state not in wait_states:
            return
        if not wait:
            raise DaemonNotReadyError(
                f"Daemon is currently '{state}'; retry shortly or omit --no-wait.",
                code=f"daemon_{state}",
            )
        if state != last_reported:
            _emit(stderr, f"Waiting for daemon ({state})...")
            last_reported = state
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DaemonTimeoutError(
                f"Timed out waiting for daemon to leave '{state}' state. Check 'knowledge-mcp status'.",
                code="wait_timeout",
            )
        time.sleep(min(poll_interval, remaining))
        health = get_health(host, port, timeout=health_timeout, base_url=base_url)


def find_via_daemon(
    host: str,
    port: int,
    payload: dict[str, Any],
    *,
    timeout: float = 30.0,
    wait_timeout: float = 120.0,
    auto_start: bool = True,
    wait: bool = True,
    start_daemon: Callable[[], int] | None = None,
    stderr: TextIO | None = None,
    poll_interval: float = 0.5,
    token: str | None = None,
    base_url: str | None = None,
    remote_mode: bool = False,
) -> dict[str, Any]:
    timeout = validate_positive_timeout(timeout, "--timeout")
    wait_timeout = validate_positive_timeout(wait_timeout, "--wait-timeout")
    normalized_base = normalize_daemon_base_url(base_url) if base_url else None
    effective_auto_start = False if remote_mode else auto_start
    health_timeout = min(1.5, timeout) if remote_mode else min(1.0, timeout)
    deadline = time.monotonic() + wait_timeout

    while True:
        _ensure_ready(
            host,
            port,
            wait_states=frozenset({"starting", "indexing"}),
            auto_start=effective_auto_start,
            wait=wait,
            deadline=deadline,
            start_daemon=start_daemon,
            stderr=stderr,
            poll_interval=poll_interval,
            base_url=normalized_base,
            remote_mode=remote_mode,
            health_timeout=health_timeout,
        )
        try:
            return _http_json(
                "POST",
                host,
                port,
                "/api/find",
                payload=payload,
                timeout=timeout,
                token=token,
                base_url=normalized_base,
                remote_mode=remote_mode,
            )
        except DaemonNotReadyError as exc:
            if exc.code in {"daemon_starting", "daemon_indexing"} and wait and time.monotonic() < deadline:
                effective_auto_start = False
                time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
                continue
            raise


def status_via_daemon(
    host: str,
    port: int,
    *,
    timeout: float = 5.0,
    token: str | None = None,
    base_url: str | None = None,
    remote_mode: bool = False,
) -> dict[str, Any]:
    timeout = validate_positive_timeout(timeout, "--timeout")
    normalized_base = normalize_daemon_base_url(base_url) if base_url else None
    resolved_base = _resolve_base_url(host, port, normalized_base)
    health_timeout = min(1.5, timeout) if remote_mode else min(1.0, timeout)
    if get_health(host, port, timeout=health_timeout, base_url=normalized_base) is None:
        if remote_mode:
            raise _remote_unreachable_error(resolved_base)
        raise DaemonNotRunningError(
            f"Daemon is not running on {resolved_base}. Run 'knowledge-mcp daemon start' first.",
            code="daemon_not_running",
        )
    return _http_json(
        "GET",
        host,
        port,
        "/api/status",
        timeout=timeout,
        token=token,
        base_url=normalized_base,
        remote_mode=remote_mode,
    )


def sync_via_daemon(
    host: str,
    port: int,
    *,
    rebuild: bool = False,
    force_full_hash: bool = False,
    timeout: float = 300.0,
    wait_timeout: float = 120.0,
    auto_start: bool = True,
    wait: bool = True,
    start_daemon: Callable[[], int] | None = None,
    stderr: TextIO | None = None,
    poll_interval: float = 0.5,
    token: str | None = None,
    base_url: str | None = None,
    remote_mode: bool = False,
) -> dict[str, Any]:
    timeout = validate_positive_timeout(timeout, "--timeout")
    wait_timeout = validate_positive_timeout(wait_timeout, "--wait-timeout")
    normalized_base = normalize_daemon_base_url(base_url) if base_url else None
    effective_auto_start = False if remote_mode else auto_start
    health_timeout = min(1.5, timeout) if remote_mode else min(1.0, timeout)
    deadline = time.monotonic() + wait_timeout

    _ensure_ready(
        host,
        port,
        wait_states=frozenset({"starting"}),
        auto_start=effective_auto_start,
        wait=wait,
        deadline=deadline,
        start_daemon=start_daemon,
        stderr=stderr,
        poll_interval=poll_interval,
        base_url=normalized_base,
        remote_mode=remote_mode,
        health_timeout=health_timeout,
    )
    return _http_json(
        "POST",
        host,
        port,
        "/api/sync",
        payload={"rebuild": bool(rebuild), "force_full_hash": bool(force_full_hash)},
        timeout=timeout,
        timeout_message=(
            f"Sync request timed out after {timeout}s. Do not automatically resend sync; "
            "inspect 'knowledge-mcp status' to check progress."
        ),
        token=token,
        base_url=normalized_base,
        remote_mode=remote_mode,
    )


def login_via_daemon(
    base_url: str,
    *,
    password: str,
    label: str,
    timeout: float = 10.0,
) -> dict[str, Any]:
    timeout = validate_positive_timeout(timeout, "--timeout")
    resolved_base = normalize_daemon_base_url(base_url)
    response = _http_json(
        "POST",
        "",
        0,
        "/api/auth/login",
        payload={"password": password, "mode": "token", "label": label},
        timeout=timeout,
        base_url=resolved_base,
        remote_mode=True,
    )
    token = response.get("token")
    token_id = response.get("token_id")
    if not isinstance(token, str) or not token.strip() or not isinstance(token_id, str) or not token_id.strip():
        raise DaemonApiError("Daemon login response is missing required token fields.", code="invalid_response")
    return response


def _effective_sync_status(summary: dict[str, Any]) -> str:
    raw = summary.get("status")
    if isinstance(raw, str) and raw:
        return raw
    return "partial" if summary.get("failed", 0) > 0 else "completed"


def sync_succeeded(payload: dict[str, Any]) -> bool:
    if not payload:
        return False
    for summary in payload.values():
        if not isinstance(summary, dict):
            return False
        if summary.get("failed", 0) > 0 or _effective_sync_status(summary) != "completed":
            return False
    return True


def format_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def format_find_text(payload: dict[str, Any]) -> str:
    results = payload.get("result", [])
    if not results:
        return "No results found."

    first = results[0]
    if first.get("rerank_applied"):
        rerank_label = "applied"
    elif first.get("rerank_requested"):
        err = first.get("rerank_error")
        rerank_label = f"fallback ({err})" if err else "fallback"
    else:
        rerank_label = "off"

    lines = [f"Found {len(results)} result(s) [rerank: {rerank_label}]"]
    for index, item in enumerate(results, start=1):
        source = item.get("source_path", "")
        start_line = item.get("start_line")
        end_line = item.get("end_line")
        page = item.get("page")
        if start_line is not None and end_line is not None:
            location = f"{source}:L{start_line}-L{end_line}"
        elif page is not None:
            location = f"{source} (page {page})"
        else:
            location = source

        headings = " > ".join(item.get("heading_path") or [])
        score = item.get("score")
        score = 0.0 if score is None else score
        header = f"[{index}] score={score:.4f} | {location}"
        if headings:
            header += f" | {headings}"
        lines.append("")
        lines.append(header)

        code_blocks = item.get("code_blocks") or []
        if code_blocks:
            lines.append(f"    code_blocks: {', '.join(code_blocks)}")
        related_links = item.get("related_links_lines")
        if related_links:
            lines.append(f"    related_links: {related_links}")
        document = (item.get("document") or "").strip()
        if document:
            lines.append(document)
    return "\n".join(lines)


def format_status_text(payload: dict[str, Any]) -> str:
    lines = [
        f"state: {payload.get('state', 'unknown')} (phase: {payload.get('phase', 'unknown')})",
        f"collection: {payload.get('collection')} | status: {payload.get('status')} | point_count: {payload.get('point_count')}",
    ]
    if payload.get("config_source"):
        lines.append(f"config_source: {payload['config_source']}")
    if payload.get("last_error"):
        lines.append(f"last_error: {payload['last_error']}")
    if payload.get("warmup_error"):
        lines.append(f"warmup_error: {payload['warmup_error']}")

    models = payload.get("models")
    if isinstance(models, dict) and models:
        lines.append("models:")
        for model_name, details in models.items():
            if not isinstance(details, dict):
                continue
            lines.append(
                f"  - {model_name}: status={details.get('status')}, "
                f"points={details.get('point_count')}, "
                f"device={details.get('embedding_device')}, "
                f"dtype={details.get('embedding_effective_dtype')}"
            )

    reranker = payload.get("reranker")
    if isinstance(reranker, dict) and reranker:
        lines.append(
            f"reranker: {reranker.get('model')} | loaded={reranker.get('loaded')} | "
            f"device={reranker.get('device')} | dtype={reranker.get('effective_dtype')} | "
            f"last_fallback={reranker.get('last_fallback')}"
        )

    progress = payload.get("progress")
    if isinstance(progress, dict) and any(progress.values()):
        lines.append(f"progress: {json.dumps(progress, ensure_ascii=False)}")
    return "\n".join(lines)


def format_sync_text(payload: dict[str, Any]) -> str:
    if not payload:
        return "No models synced."
    lines = []
    for model_name, summary in payload.items():
        if not isinstance(summary, dict):
            lines.append(f"{model_name}: {summary}")
            continue
        errors = summary.get("error_codes") or []
        suffix = f" | errors={','.join(errors)}" if errors else ""
        status = _effective_sync_status(summary)
        lines.append(
            f"{model_name}: status={status} "
            f"(added={summary.get('added', 0)}, changed={summary.get('changed', 0)}, "
            f"deleted={summary.get('deleted', 0)}, unchanged={summary.get('unchanged', 0)}, "
            f"skipped={summary.get('skipped', 0)}, failed={summary.get('failed', 0)}){suffix}"
        )
    return "\n".join(lines)
