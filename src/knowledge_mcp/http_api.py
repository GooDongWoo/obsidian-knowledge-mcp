"""Lightweight JSON HTTP endpoints sharing the daemon's domain application."""

from __future__ import annotations

import json
from typing import Any

from fastmcp.exceptions import ToolError
from pydantic import ValidationError
from starlette.responses import JSONResponse

from .auth import current_auth_identity
from .state import run_blocking


_FIND_ALLOWED_KEYS = frozenset({
    "query",
    "document_type",
    "file_type",
    "created_from",
    "created_to",
    "modified_from",
    "modified_to",
    "include_private",
    "limit",
    "embedding_model",
    "rerank",
})
_SYNC_ALLOWED_KEYS = frozenset({"rebuild", "force_full_hash"})


def _current_client_label() -> str:
    identity = current_auth_identity.get()
    return identity.label if identity is not None else "local"


def _error(code: str, message: str, status_code: int) -> JSONResponse:
    return JSONResponse({"code": code, "error": message}, status_code=status_code)


def _unavailable_response(runtime: Any, application: Any) -> JSONResponse:
    state = runtime.status.get("state")
    if state == "indexing":
        return _error("daemon_indexing", "Index is indexing; retry shortly.", 503)
    if state == "starting" and not runtime.stopping:
        return _error("daemon_starting", "Server is starting; retry shortly.", 503)
    return _error("daemon_unavailable", "Initialization failed or server is stopping; inspect knowledge-index-status.", 503)


async def _parse_json_object(request, *, allow_empty: bool = False) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    raw = await request.body()
    if allow_empty and not raw.strip():
        return {}, None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, _error("invalid_request", "Request body must be valid UTF-8 JSON.", 400)
    if not isinstance(parsed, dict):
        return None, _error("invalid_request", "Request body must be a JSON object.", 400)
    return parsed, None


def register_http_api(application: Any, runtime: Any) -> None:
    """Register /api/find, /api/status, and /api/sync on the FastMCP HTTP app."""

    @application.mcp.custom_route("/api/status", methods=["GET"])
    async def api_status(request):
        return JSONResponse(await application.status())

    @application.mcp.custom_route("/api/find", methods=["POST"])
    async def api_find(request):
        payload, err = await _parse_json_object(request, allow_empty=False)
        if err is not None:
            return err

        extra = set(payload) - _FIND_ALLOWED_KEYS
        if extra:
            return _error("invalid_request", f"Unsupported search field(s): {', '.join(sorted(extra))}.", 400)

        state = runtime.status.get("state")
        if state == "indexing" or runtime.stopping or application.store is None:
            return _unavailable_response(runtime, application)

        if "query" not in payload:
            return _error("validation_error", "Field 'query' is required.", 422)

        try:
            results = await application.find(**payload, transport="http")
        except ValidationError:
            return _error("validation_error", "Invalid search parameters.", 422)
        except ToolError:
            return _unavailable_response(runtime, application)
        except Exception as exc:
            error_logger = getattr(application, "error_logger", None)
            if error_logger is not None and not getattr(exc, "_kmcp_error_logged", False):
                try:
                    await run_blocking(
                        error_logger.log_exception,
                        "api_find",
                        exc=exc,
                        client_label=_current_client_label(),
                        path="/api/find",
                    )
                except Exception:
                    pass
            return _error("search_failed", "Search failed; inspect knowledge-index-status.", 500)

        return JSONResponse({"result": results})

    @application.mcp.custom_route("/api/sync", methods=["POST"])
    async def api_sync(request):
        payload, err = await _parse_json_object(request, allow_empty=True)
        if err is not None:
            return err

        extra = set(payload) - _SYNC_ALLOWED_KEYS
        if extra:
            return _error("invalid_request", f"Unsupported sync field(s): {', '.join(sorted(extra))}.", 400)

        rebuild = payload.get("rebuild", False)
        force_full_hash = payload.get("force_full_hash", False)
        if type(rebuild) is not bool or type(force_full_hash) is not bool:
            return _error("invalid_request", "Fields 'rebuild' and 'force_full_hash' must be booleans.", 400)

        if runtime.stopping:
            return _error("daemon_unavailable", "Initialization failed or server is stopping; inspect knowledge-index-status.", 503)

        try:
            result = await runtime.sync(rebuild=rebuild, force_full_hash=force_full_hash)
        except ToolError:
            if runtime.stopping or application.store is None:
                return _error("daemon_unavailable", "Initialization failed or server is stopping; inspect knowledge-index-status.", 503)
            return _error("sync_failed", "Index sync failed; inspect knowledge-index-status.", 500)
        except Exception as exc:
            error_logger = getattr(application, "error_logger", None)
            if error_logger is not None:
                try:
                    await run_blocking(
                        error_logger.log_exception,
                        "api_sync",
                        exc=exc,
                        client_label=_current_client_label(),
                        path="/api/sync",
                    )
                except Exception:
                    pass
            return _error("sync_failed", "Index sync failed; inspect knowledge-index-status.", 500)

        return JSONResponse(result)
