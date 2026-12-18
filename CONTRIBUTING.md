# Contributing to Obsidian Knowledge MCP

Thank you for your interest in contributing to **Obsidian Knowledge MCP**! This guide covers local development setup, testing expectations, and how to submit changes.

---

## 1. Local Development Setup

### Prerequisites
- **Python**: 3.11 or higher (CI tests Python 3.11, 3.12, and 3.13 on Windows and Ubuntu).
- **Qdrant 1.19.1** *(optional for unit tests; required only for live integration tests or running the server)*: native binary from [Qdrant GitHub Releases](https://github.com/qdrant/qdrant/releases/tag/v1.19.1).

### Setup Steps
1. **Clone the repository**:
   ```bash
   git clone https://github.com/GooDongWoo/obsidian-knowledge-mcp.git
   cd obsidian-knowledge-mcp
   ```

2. **Create and activate a virtual environment**:
   - **Windows (PowerShell)**:
     ```powershell
     python -m venv .venv
     .\.venv\Scripts\Activate.ps1
     ```
   - **Linux / macOS (bash)**:
     ```bash
     python3 -m venv .venv
     source .venv/bin/activate
     ```

3. **Install PyTorch** (install PyTorch *before* installing this package so CPU runners do not download unnecessary CUDA wheels):
   - **CPU-only (Linux / Windows)**:
     ```bash
     python -m pip install torch --index-url https://download.pytorch.org/whl/cpu
     ```
   - **CUDA 12.8 GPU (Windows / Linux)**:
     ```bash
     python -m pip install torch==2.11.0+cu128 --index-url https://download.pytorch.org/whl/cu128
     ```
   - **macOS (Apple Silicon / Intel)**:
     ```bash
     python -m pip install torch
     ```

4. **Install the package in editable mode with dev dependencies**:
   ```bash
   python -m pip install -e ".[dev]"
   ```
   On Windows with Python 3.13 and CUDA, you can optionally reproduce the pinned environment using:
   ```powershell
   python -m pip install -c constraints/fastmcp4-windows-py313.txt -e ".[dev]"
   ```

---

## 2. Running Tests

Run the full offline unit test suite (no live Qdrant server or Hugging Face model downloads required):

```bash
pytest -q -m "not qdrant"
```

### Opt-In Integration & Model Tests
- Tests marked `@pytest.mark.qdrant` (`tests/test_qdrant_integration.py` and live-Qdrant cases in `tests/test_indexer.py` and `tests/test_precision_integration.py`) require a local Qdrant server or `KNOWLEDGE_TEST_QDRANT_URL` on loopback. Run them with `pytest -q -m qdrant` (or run `pytest -q` for the full suite with Qdrant running).
- Tests marked `@pytest.mark.real_models` are skipped unless `KNOWLEDGE_RUN_REAL_MODELS=1` is explicitly set.

---

## 3. Testing Guidelines

- **No live network or personal Vault dependencies**: Unit tests must pass offline without Hugging Face downloads, external APIs, or access to a real Obsidian Vault.
- **Deterministic fakes and isolation**: Use `tmp_path`, `monkeypatch`, and deterministic fake embedders/rerankers/clients. Do not depend on ambient `KNOWLEDGE_*` environment variables or a local `.env` file (`tests/conftest.py` enforces this via `isolated_knowledge_env`).
- **Privacy invariants**: Any changes to logging, SQLite persistence, or HTTP responses must preserve payload-free defaults (never log or store raw query text, note contents, host paths, or tracebacks by default).

---

## 4. Pull Request Expectations

1. **Keep PRs focused**: Prefer small, cohesive changes with a clear explanation of the problem and solution.
2. **Add or update tests**: Include unit tests covering new behavior or bug fixes, and verify the offline suite passes locally before opening a PR.
3. **Update docs when behavior changes**: Keep `README.md`, `docs/`, `.env*.example`, and `.knowledge.yaml.example` in sync with configuration, CLI, or API changes.
4. **Never commit secrets or local files**: Ensure `.env`, `.env.remote-*`, `.env.sub`, `.knowledge.yaml`, `.knowledge/`, tokens, and personal Vault content are never committed.

---

## 5. Reporting Bugs & Requesting Features

- **Bug reports & feature requests**: Use the repository's GitHub Issue templates (`.github/ISSUE_TEMPLATE/`). Include your OS, Python version, node role (`main` or `sub`), and redacted `knowledge-mcp status` output when applicable.
- **Security vulnerabilities**: Do **not** open a public issue. Follow the private disclosure instructions in [SECURITY.md](SECURITY.md).
