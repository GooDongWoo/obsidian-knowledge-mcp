from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from knowledge_mcp.optin_logging import (
    OptInErrorTraceLogger,
    OptInQueryLogger,
    redact_secrets,
)
from knowledge_mcp.runtime_settings import RuntimeSettings, RuntimeSettingsStore


def test_import_isolation_no_heavy_dependencies() -> None:
    forbidden = (
        "torch",
        "onnxruntime",
        "fastembed",
        "sentence_transformers",
        "fastmcp",
        "mcp",
        "pydantic",
        "starlette",
        "httpx2",
    )
    script = (
        "import sys; "
        "import knowledge_mcp.runtime_settings; "
        "import knowledge_mcp.optin_logging; "
        f"loaded = [m for m in {forbidden!r} if m in sys.modules]; "
        "assert not loaded, f'Unexpected heavy imports: {loaded}'"
    )
    env = os.environ.copy()
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_runtime_settings_dataclass_defaults_frozen_slots_and_to_dict() -> None:
    settings = RuntimeSettings()
    assert settings.query_log_enabled is False
    assert settings.error_trace_log_enabled is False
    assert settings.daemon_log_verbose is False
    assert settings.to_dict() == {
        "query_log_enabled": False,
        "error_trace_log_enabled": False,
        "daemon_log_verbose": False,
    }
    assert not hasattr(settings, "__dict__")
    with pytest.raises(AttributeError):
        settings.query_log_enabled = True  # type: ignore[misc]


def test_runtime_settings_store_defaults_and_lazy_file_creation(tmp_path: Path) -> None:
    runtime_dir = tmp_path / ".knowledge"
    store = RuntimeSettingsStore(runtime_dir)
    assert store.get() == RuntimeSettings(query_log_enabled=False, error_trace_log_enabled=False)
    assert not (runtime_dir / "runtime-settings.json").exists()

    custom = RuntimeSettingsStore(
        runtime_dir,
        defaults=RuntimeSettings(query_log_enabled=True, error_trace_log_enabled=False),
    )
    assert custom.get() == RuntimeSettings(query_log_enabled=True, error_trace_log_enabled=False)
    assert not (runtime_dir / "runtime-settings.json").exists()


def test_runtime_settings_store_persistence_and_partial_overlay(tmp_path: Path) -> None:
    runtime_dir = tmp_path / ".knowledge"
    store = RuntimeSettingsStore(runtime_dir)

    updated = store.update(query_log_enabled=True)
    assert updated == RuntimeSettings(query_log_enabled=True, error_trace_log_enabled=False)
    assert store.get() == updated
    settings_file = runtime_dir / "runtime-settings.json"
    assert settings_file.is_file()

    reloaded = RuntimeSettingsStore(runtime_dir)
    assert reloaded.get() == RuntimeSettings(query_log_enabled=True, error_trace_log_enabled=False)

    # Partial JSON file overlays only known boolean keys onto defaults.
    settings_file.write_text(json.dumps({"query_log_enabled": False}), encoding="utf-8")
    overlaid = RuntimeSettingsStore(
        runtime_dir,
        defaults=RuntimeSettings(query_log_enabled=True, error_trace_log_enabled=True),
    )
    assert overlaid.get() == RuntimeSettings(query_log_enabled=False, error_trace_log_enabled=True)


def test_runtime_settings_store_ignores_invalid_existing_file(tmp_path: Path) -> None:
    runtime_dir = tmp_path / ".knowledge"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    settings_file = runtime_dir / "runtime-settings.json"

    settings_file.write_text("{not-valid-json", encoding="utf-8")
    store = RuntimeSettingsStore(runtime_dir)
    assert store.get() == RuntimeSettings(query_log_enabled=False, error_trace_log_enabled=False)

    settings_file.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
    store2 = RuntimeSettingsStore(runtime_dir)
    assert store2.get() == RuntimeSettings(query_log_enabled=False, error_trace_log_enabled=False)

    settings_file.write_text(json.dumps({"query_log_enabled": 1, "error_trace_log_enabled": "true"}), encoding="utf-8")
    store3 = RuntimeSettingsStore(runtime_dir)
    assert store3.get() == RuntimeSettings(query_log_enabled=False, error_trace_log_enabled=False)


def test_runtime_settings_store_validation_errors(tmp_path: Path) -> None:
    store = RuntimeSettingsStore(tmp_path / ".knowledge")

    with pytest.raises(ValueError, match="Unknown runtime setting: bogus"):
        store.update(bogus=True)

    for bad_value in (1, 0, "true", "false", None, []):
        with pytest.raises(ValueError, match="query_log_enabled must be a boolean"):
            store.update(query_log_enabled=bad_value)

    assert not (tmp_path / ".knowledge" / "runtime-settings.json").exists()


def test_runtime_settings_store_thread_safety(tmp_path: Path) -> None:
    runtime_dir = tmp_path / ".knowledge"
    store = RuntimeSettingsStore(runtime_dir)

    def toggle(idx: int) -> None:
        store.update(query_log_enabled=(idx % 2 == 0))
        _ = store.get()

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(toggle, range(30)))

    reloaded = RuntimeSettingsStore(runtime_dir)
    assert reloaded.get() == store.get()


def test_runtime_settings_store_persists_daemon_log_verbose(tmp_path: Path) -> None:
    runtime_dir = tmp_path / ".knowledge"
    store = RuntimeSettingsStore(
        runtime_dir,
        defaults=RuntimeSettings(daemon_log_verbose=True),
    )
    assert store.get().daemon_log_verbose is True

    updated = store.update(daemon_log_verbose=False)
    assert updated.daemon_log_verbose is False
    reloaded = RuntimeSettingsStore(
        runtime_dir,
        defaults=RuntimeSettings(daemon_log_verbose=True),
    )
    assert reloaded.get().daemon_log_verbose is False


def test_redact_secrets_patterns() -> None:
    sample = (
        "header Authorization: Bearer kmcp_SuperSecret_123-abc\n"
        "auth2 authorization: Basic dXNlcjpwYXNz\n"
        "standalone Bearer rawToken999!\n"
        "raw token kmcp_A1b2C3_d4E5-f6\n"
        'json {"password": "my-secret-pw", "user": "alice"}\n'
        "single {'password' : 'another-pw', 'ok': 'yes'}\n"
        "normal text stays unchanged"
    )
    redacted = redact_secrets(sample)

    assert "kmcp_SuperSecret_123-abc" not in redacted
    assert "dXNlcjpwYXNz" not in redacted
    assert "rawToken999!" not in redacted
    assert "kmcp_A1b2C3_d4E5-f6" not in redacted
    assert "my-secret-pw" not in redacted
    assert "another-pw" not in redacted
    assert "[REDACTED]" in redacted
    assert '"user": "alice"' in redacted
    assert "normal text stays unchanged" in redacted


def test_redact_secrets_scrubs_cookie_and_session_headers() -> None:
    sample = (
        "Cookie: kmcp_session=v1.payload.sig123; theme=dark\n"
        "Set-Cookie: kmcp_session=v1.newpayload.sig456; HttpOnly; Path=/\n"
        "inline kmcp_session=v1.inline.sig789 end\n"
        "safe line stays visible"
    )
    redacted = redact_secrets(sample)
    assert "sig123" not in redacted
    assert "sig456" not in redacted
    assert "sig789" not in redacted
    assert "v1.payload" not in redacted
    assert "v1.newpayload" not in redacted
    assert "v1.inline" not in redacted
    assert "[REDACTED]" in redacted
    assert "safe line stays visible" in redacted


def test_query_logger_off_creates_no_file_and_tail_is_empty(tmp_path: Path) -> None:
    runtime_dir = tmp_path / ".knowledge"
    store = RuntimeSettingsStore(runtime_dir)
    logger = OptInQueryLogger(runtime_dir, store)
    try:
        logger.log_query(
            client_label="laptop",
            token_id="tok-1",
            transport="http",
            query="hello world",
            filters={"folder": "Daily"},
            limit=5,
            rerank_requested=False,
            rerank_applied=False,
            result_count=2,
            elapsed_ms=12.5,
        )
        assert not (runtime_dir / "query.jsonl").exists()
        assert logger.tail() == []
    finally:
        logger.close()
        logger.close()  # idempotent


def test_query_logger_on_writes_redacted_jsonl_tail_and_toggle_off(tmp_path: Path) -> None:
    runtime_dir = tmp_path / ".knowledge"
    store = RuntimeSettingsStore(runtime_dir)
    logger = OptInQueryLogger(runtime_dir, store)
    caller_filters = {
        "folder": "Projects",
        "note": "Bearer secret-filter-token",
        "nested": ["kmcp_nested_secret_01", {"password": "pw123"}],
    }
    try:
        store.update(query_log_enabled=True)
        logger.log_query(
            client_label="desktop",
            token_id="tok-abc",
            transport="streamable-http",
            query="search Bearer tok_secret kmcp_querySecret_99",
            filters=caller_filters,
            limit=10,
            rerank_requested=True,
            rerank_applied=False,
            result_count=3,
            elapsed_ms=42.25,
            error_code=None,
        )
        # Caller dict must not be mutated.
        assert caller_filters["note"] == "Bearer secret-filter-token"

        log_path = runtime_dir / "query.jsonl"
        assert log_path.is_file()
        lines = log_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert set(entry.keys()) == {
            "ts",
            "client_label",
            "token_id",
            "transport",
            "query",
            "filters",
            "limit",
            "rerank_requested",
            "rerank_applied",
            "result_count",
            "elapsed_ms",
            "error_code",
        }
        parsed_ts = datetime.fromisoformat(entry["ts"])
        assert parsed_ts.tzinfo == timezone.utc
        assert entry["client_label"] == "desktop"
        assert entry["token_id"] == "tok-abc"
        assert entry["transport"] == "streamable-http"
        assert "tok_secret" not in entry["query"]
        assert "kmcp_querySecret_99" not in entry["query"]
        assert "[REDACTED]" in entry["query"]
        assert "search" in entry["query"]
        assert "secret-filter-token" not in entry["filters"]["note"]
        assert "kmcp_nested_secret_01" not in entry["filters"]["nested"][0]
        assert "pw123" not in json.dumps(entry["filters"])

        # Add more entries and malformed line to test tail(limit).
        for idx in range(3):
            logger.log_query(
                client_label="desktop",
                token_id="tok-abc",
                transport="http",
                query=f"query-{idx}",
                filters={},
                limit=5,
                rerank_requested=False,
                rerank_applied=False,
                result_count=idx,
                elapsed_ms=1.0,
            )
        logger.close()
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write("{corrupt-json-line\n")

        tail_two = logger.tail(limit=2)
        assert [item["query"] for item in tail_two] == ["query-1", "query-2"]
        assert logger.tail(limit=0) == []

        # Toggling back OFF stops writing.
        store.update(query_log_enabled=False)
        logger.log_query(
            client_label="desktop",
            token_id="tok-abc",
            transport="http",
            query="should-not-be-logged",
            filters={},
            limit=5,
            rerank_requested=False,
            rerank_applied=False,
            result_count=0,
            elapsed_ms=0.5,
        )
        assert all(item["query"] != "should-not-be-logged" for item in logger.tail(limit=20))
    finally:
        logger.close()

    # After close(), Windows file lock must be released so unlink succeeds.
    (runtime_dir / "query.jsonl").unlink()
    assert not (runtime_dir / "query.jsonl").exists()


def test_query_logger_rotation(tmp_path: Path) -> None:
    runtime_dir = tmp_path / ".knowledge"
    store = RuntimeSettingsStore(runtime_dir)
    store.update(query_log_enabled=True)
    logger = OptInQueryLogger(runtime_dir, store, max_bytes=300, backup_count=2)
    try:
        for idx in range(12):
            logger.log_query(
                client_label="client",
                token_id="tok",
                transport="http",
                query=f"rotation-query-{idx}-" + ("x" * 40),
                filters={},
                limit=5,
                rerank_requested=False,
                rerank_applied=False,
                result_count=1,
                elapsed_ms=2.0,
            )
    finally:
        logger.close()

    assert (runtime_dir / "query.jsonl").is_file()
    assert (runtime_dir / "query.jsonl.1").is_file()


def test_error_trace_logger_off_and_on_with_redaction_and_close(tmp_path: Path) -> None:
    runtime_dir = tmp_path / ".knowledge"
    store = RuntimeSettingsStore(runtime_dir)
    logger = OptInErrorTraceLogger(runtime_dir, store)
    try:
        try:
            raise RuntimeError("boom")
        except RuntimeError as exc:
            logger.log_exception("search", exc=exc, client_label="laptop", path="/mcp")
        assert not (runtime_dir / "error-trace.log").exists()
        assert logger.tail() == []

        store.update(error_trace_log_enabled=True)
        try:
            raise ValueError(
                'failed Authorization: Bearer secret123 token=kmcp_secretABC {"password": "pw"}'
            )
        except ValueError as exc:
            logger.log_exception(
                "http_request",
                exc=exc,
                client_label="laptop",
                path="/mcp?token=Bearer mysecret",
            )

        # Also test exc=None inside an active except block.
        try:
            raise KeyError("missing-key-kmcp_inlineToken_77")
        except KeyError:
            logger.log_exception("fallback_op", client_label=None, path=None)

        log_path = runtime_dir / "error-trace.log"
        assert log_path.is_file()
        content = log_path.read_text(encoding="utf-8")
        assert "operation=http_request" in content
        assert "client_label=laptop" in content
        assert "ValueError" in content
        assert "KeyError" in content
        assert "secret123" not in content
        assert "kmcp_secretABC" not in content
        assert "mysecret" not in content
        assert "kmcp_inlineToken_77" not in content
        assert '"pw"' not in content
        assert "[REDACTED]" in content

        lines = logger.tail(limit=3)
        assert len(lines) == 3
        assert logger.tail(limit=0) == []

        # Toggle back OFF stops writing.
        store.update(error_trace_log_enabled=False)
        try:
            raise RuntimeError("after-disable-marker")
        except RuntimeError as exc:
            logger.log_exception("disabled_op", exc=exc)
        assert "after-disable-marker" not in log_path.read_text(encoding="utf-8")
    finally:
        logger.close()
        logger.close()  # idempotent

    # Windows file lock check: unlinking after close() must succeed cleanly.
    (runtime_dir / "error-trace.log").unlink()
    assert not (runtime_dir / "error-trace.log").exists()


def test_error_trace_logger_rotation(tmp_path: Path) -> None:
    runtime_dir = tmp_path / ".knowledge"
    store = RuntimeSettingsStore(runtime_dir)
    store.update(error_trace_log_enabled=True)
    logger = OptInErrorTraceLogger(runtime_dir, store, max_bytes=350, backup_count=2)
    try:
        for idx in range(8):
            try:
                raise RuntimeError(f"err-{idx}-" + ("z" * 80))
            except RuntimeError as exc:
                logger.log_exception("rotate_op", exc=exc, client_label="c", path="/p")
    finally:
        logger.close()

    assert (runtime_dir / "error-trace.log").is_file()
    assert (runtime_dir / "error-trace.log.1").is_file()
