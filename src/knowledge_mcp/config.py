from dataclasses import dataclass
from hashlib import sha256
import math
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from .vault_config import VaultConfig, load_vault_config


DEFAULT_DENSE_MODEL = "BAAI/bge-m3"
DEFAULT_RERANKER_MODEL = "BAAI/bge-reranker-v2-m3"
DEFAULT_COLLECTION_NAME = "obsidian_knowledge_v1"

DEFAULT_DAEMON_HOST = "127.0.0.1"
DEFAULT_DAEMON_PORT = 28765
DEFAULT_DAEMON_URL = f"http://{DEFAULT_DAEMON_HOST}:{DEFAULT_DAEMON_PORT}/mcp"
DEFAULT_USER_RUNTIME_DIRNAME = ".obsidian-knowledge-mcp"


def resolve_default_project_root(module_file: Path | None = None) -> Path:
    """Return the repo root for source checkouts, or a stable user dir for installed wheels."""
    source_file = Path(module_file if module_file is not None else __file__).resolve()
    parents = source_file.parents
    if len(parents) > 2:
        repo_candidate = parents[2]
        if (repo_candidate / "pyproject.toml").is_file() and (
            repo_candidate / "src" / "knowledge_mcp"
        ).is_dir():
            return repo_candidate
    return (Path.home() / DEFAULT_USER_RUNTIME_DIRNAME).resolve()


def is_loopback_host(host: str) -> bool:
    """Return True if host refers to a local loopback address."""
    return (host or "").strip().lower() in {"127.0.0.1", "localhost", "::1", "[::1]"}


def is_wildcard_host(host: str) -> bool:
    """Return True if host is an all-interfaces wildcard bind address."""
    return (host or "").strip() in {"0.0.0.0", "::", "[::]"}


def resolve_local_connect_host(bind_host: str) -> str:
    """Resolve a daemon bind host into a host suitable for local client connections."""
    stripped = (bind_host or "").strip()
    if not stripped or is_wildcard_host(stripped):
        return DEFAULT_DAEMON_HOST
    if ":" in stripped and not (stripped.startswith("[") and stripped.endswith("]")):
        return f"[{stripped}]"
    return stripped


def normalize_local_qdrant_url(url: str) -> str:
    """Normalize and validate a local http:// loopback Qdrant URL with an explicit port."""
    if not isinstance(url, str):
        raise ValueError("KNOWLEDGE_QDRANT_URL must be a string")
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("KNOWLEDGE_QDRANT_URL must not be empty")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme != "http":
        raise ValueError(f"KNOWLEDGE_QDRANT_URL must use http:// on a loopback host, got {url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"KNOWLEDGE_QDRANT_URL must not contain credentials: {url!r}")
    if not parsed.hostname or not is_loopback_host(parsed.hostname):
        raise ValueError(
            f"KNOWLEDGE_QDRANT_URL must target a loopback host (127.0.0.1, localhost, ::1), got {url!r}"
        )
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError(
            f"KNOWLEDGE_QDRANT_URL must not include a path, query, or fragment: {url!r}"
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"KNOWLEDGE_QDRANT_URL has an invalid port: {url!r}") from exc
    if port is None or not (1 <= port <= 65535):
        raise ValueError(f"KNOWLEDGE_QDRANT_URL must include a valid port (1-65535): {url!r}")
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}"


def normalize_daemon_base_url(url: str) -> str:
    """Normalize and validate a daemon base URL (without trailing slash or /mcp)."""
    if not isinstance(url, str):
        raise ValueError("Daemon URL must be a string")
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        raise ValueError("Daemon URL must not be empty")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"Daemon URL scheme must be http or https, got {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError(f"Daemon URL must include a hostname: {url!r}")
    _ = parsed.port
    path = parsed.path.rstrip("/")
    if path.endswith("/mcp"):
        path = path[:-4].rstrip("/")
    return f"{scheme}://{parsed.netloc}{path}"


def parse_allowed_hosts(raw: str | None) -> tuple[str, ...]:
    """Parse comma-, semicolon-, or newline-separated host patterns preserving order."""
    if not raw:
        return ()
    seen: set[str] = set()
    hosts: list[str] = []
    for part in re.split(r"[,;\r\n]+", raw):
        host = part.strip()
        if not host or host in seen:
            continue
        seen.add(host)
        hosts.append(host)
    return tuple(hosts)


def _parse_bool_env(name: str, default: bool) -> bool:
    """Parse a boolean environment variable using common truthy/falsy tokens."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean (true/false/1/0/yes/no/on/off), got {raw!r}")


def _parse_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def _load_dotenv_path(candidate: Path, *, override: bool) -> Path:
    try:
        import dotenv
        dotenv.load_dotenv(dotenv_path=candidate, override=override)
    except ImportError:
        for line in candidate.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip("'\"")
            if override or key not in os.environ:
                os.environ[key] = val
    return candidate


def _load_env_file(
    project_dir: Path | None = None,
    *,
    env_file: Path | str | None = None,
    override: bool = False,
) -> Path | None:
    """Load variables from an explicit env file or discovered .env file into os.environ."""
    explicit: Path | str | None = env_file
    if explicit is None:
        env_var = (os.environ.get("KNOWLEDGE_ENV_FILE") or "").strip()
        if env_var:
            explicit = env_var

    if explicit is not None:
        raw_text = str(explicit).strip()
        if not raw_text:
            raise ValueError(f"Explicit env file not found: {explicit!r}")
        raw_path = Path(raw_text).expanduser()
        if raw_path.is_absolute():
            candidate = raw_path.resolve()
        else:
            cwd_candidate = (Path.cwd() / raw_path).resolve()
            if cwd_candidate.is_file():
                candidate = cwd_candidate
            elif project_dir is not None:
                proj_candidate = (Path(project_dir) / raw_path).resolve()
                candidate = proj_candidate if proj_candidate.is_file() else cwd_candidate
            else:
                candidate = cwd_candidate
        if not candidate.is_file():
            raise ValueError(f"Explicit env file not found: {candidate}")
        return _load_dotenv_path(candidate, override=override)

    candidates: list[Path] = []
    env_project = os.environ.get("KNOWLEDGE_PROJECT_ROOT")
    if env_project:
        candidates.append(Path(env_project).expanduser().resolve() / ".env")
    package_project = resolve_default_project_root()
    if project_dir and project_dir.resolve() != package_project.resolve():
        candidates.append(project_dir.resolve() / ".env")
    candidates.append(Path.cwd().resolve() / ".env")
    candidates.append(package_project.resolve() / ".env")

    seen: set[Path] = set()
    for candidate in candidates:
        candidate = candidate.resolve()
        if candidate in seen:
            continue
        seen.add(candidate)
        if candidate.is_file():
            return _load_dotenv_path(candidate, override=override)
    return None


@dataclass(frozen=True, slots=True)
class Settings:
    DEFAULT_QDRANT_URL = "http://127.0.0.1:26333"
    DEFAULT_DENSE_MODEL = DEFAULT_DENSE_MODEL
    DEFAULT_RERANKER_MODEL = DEFAULT_RERANKER_MODEL
    DEFAULT_COLLECTION_NAME = DEFAULT_COLLECTION_NAME
    vault_root: Path | None
    runtime_dir: Path
    qdrant_url: str
    collection_name: str
    dense_model: str
    client_name: str
    project_root: Path | None = None
    reranker_model: str = DEFAULT_RERANKER_MODEL
    embedding_batch_size: int = 8
    reranker_batch_size: int = 8
    cpu_threads: int = 4
    cuda_memory_fraction: float | None = None

    qdrant_executable: str | None = None
    qdrant_native_storage: Path | None = None
    inference_precision: str = "auto"
    daemon_idle_timeout_minutes: int = 0
    config_path: Path | None = None
    vault_config: VaultConfig | None = None
    node_role: str = "main"
    daemon_bind_host: str = DEFAULT_DAEMON_HOST
    daemon_port: int = DEFAULT_DAEMON_PORT
    remote_daemon_url: str | None = None
    allowed_hosts: tuple[str, ...] = ()
    api_token: str | None = None
    bind_retry_seconds: float = 60.0
    bind_retry_interval: float = 2.0
    query_log_enabled: bool = False
    error_trace_log_enabled: bool = False
    daemon_log_verbose: bool = False
    env_file: Path | None = None

    def __post_init__(self) -> None:
        normalized_role = self.node_role.strip().lower() if isinstance(self.node_role, str) else ""
        if normalized_role not in ("main", "sub"):
            raise ValueError("node_role must be 'main' or 'sub'")
        object.__setattr__(self, "node_role", normalized_role)

        if not isinstance(self.daemon_bind_host, str) or not self.daemon_bind_host.strip():
            raise ValueError("daemon_bind_host must be a non-empty string")
        object.__setattr__(self, "daemon_bind_host", self.daemon_bind_host.strip())

        if type(self.daemon_port) is not int or not (1 <= self.daemon_port <= 65535):
            raise ValueError("daemon_port must be an integer between 1 and 65535")

        if self.remote_daemon_url is not None:
            if isinstance(self.remote_daemon_url, str) and not self.remote_daemon_url.strip():
                object.__setattr__(self, "remote_daemon_url", None)
            else:
                object.__setattr__(
                    self,
                    "remote_daemon_url",
                    normalize_daemon_base_url(self.remote_daemon_url),
                )
        if self.node_role == "sub" and not self.remote_daemon_url:
            raise ValueError("KNOWLEDGE_REMOTE_DAEMON_URL must be configured when node_role is 'sub'")

        if isinstance(self.allowed_hosts, str):
            object.__setattr__(self, "allowed_hosts", parse_allowed_hosts(self.allowed_hosts))
        else:
            seen_hosts: set[str] = set()
            cleaned_hosts: list[str] = []
            for item in self.allowed_hosts:
                if not isinstance(item, str):
                    raise ValueError("allowed_hosts entries must be strings")
                stripped = item.strip()
                if not stripped or stripped in seen_hosts:
                    continue
                seen_hosts.add(stripped)
                cleaned_hosts.append(stripped)
            object.__setattr__(self, "allowed_hosts", tuple(cleaned_hosts))

        if self.api_token is not None:
            if not isinstance(self.api_token, str):
                raise ValueError("api_token must be a string or None")
            object.__setattr__(self, "api_token", self.api_token.strip() or None)

        if (isinstance(self.bind_retry_seconds, bool)
                or not isinstance(self.bind_retry_seconds, (int, float))
                or not math.isfinite(self.bind_retry_seconds)
                or self.bind_retry_seconds < 0):
            raise ValueError("bind_retry_seconds must be a finite non-negative number")
        object.__setattr__(self, "bind_retry_seconds", float(self.bind_retry_seconds))

        if (isinstance(self.bind_retry_interval, bool)
                or not isinstance(self.bind_retry_interval, (int, float))
                or not math.isfinite(self.bind_retry_interval)
                or self.bind_retry_interval <= 0):
            raise ValueError("bind_retry_interval must be a finite positive number")
        object.__setattr__(self, "bind_retry_interval", float(self.bind_retry_interval))

        if type(self.query_log_enabled) is not bool:
            raise ValueError("query_log_enabled must be a bool")
        if type(self.error_trace_log_enabled) is not bool:
            raise ValueError("error_trace_log_enabled must be a bool")
        if type(self.daemon_log_verbose) is not bool:
            raise ValueError("daemon_log_verbose must be a bool")

        if self.env_file is not None:
            object.__setattr__(self, "env_file", Path(self.env_file))

        if not isinstance(self.dense_model, str) or not self.dense_model.strip():
            raise ValueError("dense_model must be a non-empty string")
        object.__setattr__(self, "dense_model", self.dense_model.strip())

        if not isinstance(self.reranker_model, str) or not self.reranker_model.strip():
            raise ValueError("reranker_model must be a non-empty string")
        object.__setattr__(self, "reranker_model", self.reranker_model.strip())

        object.__setattr__(self, "qdrant_url", normalize_local_qdrant_url(self.qdrant_url))

        if self.inference_precision not in ("auto", "float32"):
            raise ValueError("inference_precision must be auto or float32")
        if type(self.daemon_idle_timeout_minutes) is not int or self.daemon_idle_timeout_minutes < 0:
            raise ValueError("daemon_idle_timeout_minutes must be a non-negative integer")
        if self.node_role == "main" and self.vault_root is None:
            raise ValueError("vault_root is required when node_role is 'main'")
        if self.project_root is None:
            object.__setattr__(self, "project_root", resolve_default_project_root())
        if self.vault_root is not None and self.project_root.resolve() == self.vault_root.resolve():
            raise ValueError("project_root must be outside the Vault root")
        if self.qdrant_native_storage is not None:
            value = Path(self.qdrant_native_storage).expanduser()
            if not value.is_absolute():
                raise ValueError("qdrant_native_storage must be an absolute path")
            object.__setattr__(self, "qdrant_native_storage", value.resolve())
        for name in ("embedding_batch_size", "reranker_batch_size", "cpu_threads"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
            if "batch_size" in name and value > 256:
                raise ValueError(f"{name} must be between 1 and 256")
        if self.cuda_memory_fraction is not None:
            if (isinstance(self.cuda_memory_fraction, bool)
                    or not isinstance(self.cuda_memory_fraction, (int, float))
                    or not 0 < self.cuda_memory_fraction <= 1):
                raise ValueError("cuda_memory_fraction must be greater than 0 and at most 1")
            object.__setattr__(self, "cuda_memory_fraction", float(self.cuda_memory_fraction))
        if self.config_path is not None:
            candidate = Path(self.config_path).expanduser()
            if not candidate.is_absolute():
                candidate = self.project_root / candidate
            object.__setattr__(self, "config_path", candidate.resolve())
        if self.vault_config is None:
            if self.node_role == "sub":
                object.__setattr__(self, "vault_config", VaultConfig.default())
            else:
                object.__setattr__(
                    self,
                    "vault_config",
                    load_vault_config(self.project_root, config_path=self.config_path),
                )
        elif not isinstance(self.vault_config, VaultConfig):
            raise ValueError("vault_config must be a VaultConfig instance")

    @property
    def project_dir(self) -> Path:
        return self.project_root

    @property
    def qdrant_storage_dir(self) -> Path:
        if self.qdrant_native_storage is not None:
            return self.qdrant_native_storage
        # Short paths avoid Windows Gridstore failures under deep checkouts.
        identity = os.path.normcase(str(self.project_root.resolve()))
        return Path.home() / ".knowledge-qdrant" / sha256(identity.encode()).hexdigest()[:12]

    @property
    def is_remote_mode(self) -> bool:
        return self.node_role == "sub"

    @property
    def effective_daemon_base_url(self) -> str:
        if self.is_remote_mode:
            assert self.remote_daemon_url is not None
            return self.remote_daemon_url
        return f"http://{resolve_local_connect_host(self.daemon_bind_host)}:{self.daemon_port}"

    @property
    def effective_mcp_url(self) -> str:
        return f"{self.effective_daemon_base_url}/mcp"

    @property
    def effective_allowed_hosts(self) -> list[str]:
        if "*" in self.allowed_hosts:
            return ["*"]
        candidates = ["127.0.0.1", "localhost", "[::1]"]
        if not is_wildcard_host(self.daemon_bind_host):
            candidates.append(self.daemon_bind_host)
        candidates.extend(self.allowed_hosts)
        seen: set[str] = set()
        result: list[str] = []
        for host in candidates:
            if host not in seen:
                seen.add(host)
                result.append(host)
        return result

    @classmethod
    def from_paths(
        cls,
        *,
        vault_root: Path,
        project_root: Path,
        config_path: Path | None = None,
    ) -> "Settings":
        vault_root = Path(vault_root).resolve()
        project_root = Path(project_root).resolve()
        return cls(
            vault_root=vault_root,
            runtime_dir=project_root / ".knowledge",
            qdrant_url=cls.DEFAULT_QDRANT_URL,
            collection_name=cls.DEFAULT_COLLECTION_NAME,
            dense_model=cls.DEFAULT_DENSE_MODEL,
            client_name="test",
            project_root=project_root,
            reranker_model=cls.DEFAULT_RERANKER_MODEL,
            config_path=config_path,
        )

    @classmethod
    def from_env(
        cls,
        client_name: str,
        *,
        load_vault_config: bool = True,
        env_file: Path | str | None = None,
    ) -> "Settings":
        package_project = resolve_default_project_root()
        if env_file is not None:
            loaded_env_file = _load_env_file(package_project, env_file=env_file, override=True)
        else:
            loaded_env_file = _load_env_file(package_project)

        node_role = (os.environ.get("KNOWLEDGE_NODE_ROLE") or "main").strip().lower()
        if node_role not in ("main", "sub"):
            raise ValueError("node_role must be 'main' or 'sub'")

        raw_vault = (os.environ.get("KNOWLEDGE_VAULT_ROOT") or "").strip()
        if node_role == "main" and not raw_vault:
            raise ValueError(
                "KNOWLEDGE_VAULT_ROOT must be configured in environment or .env file"
            )
        vault_root = Path(raw_vault).expanduser().resolve() if raw_vault else None
        project_root = Path(os.environ.get("KNOWLEDGE_PROJECT_ROOT") or package_project).expanduser().resolve()
        qdrant_url = normalize_local_qdrant_url(os.environ.get("KNOWLEDGE_QDRANT_URL", cls.DEFAULT_QDRANT_URL))
        dense_model = os.environ.get("KNOWLEDGE_DENSE_MODEL", cls.DEFAULT_DENSE_MODEL)
        if not isinstance(dense_model, str) or not dense_model.strip():
            raise ValueError("KNOWLEDGE_DENSE_MODEL must be a non-empty string")
        dense_model = dense_model.strip()
        reranker_model = os.environ.get("KNOWLEDGE_RERANKER_MODEL", cls.DEFAULT_RERANKER_MODEL)
        if not isinstance(reranker_model, str) or not reranker_model.strip():
            raise ValueError("KNOWLEDGE_RERANKER_MODEL must be a non-empty string")
        reranker_model = reranker_model.strip()
        raw_config_path = os.environ.get("KNOWLEDGE_CONFIG_PATH")

        daemon_bind_host = (
            (os.environ.get("KNOWLEDGE_DAEMON_BIND_HOST") or "").strip()
            or (os.environ.get("KNOWLEDGE_DAEMON_HOST") or "").strip()
            or DEFAULT_DAEMON_HOST
        )
        raw_port = os.environ.get("KNOWLEDGE_DAEMON_PORT")
        if raw_port is None or not raw_port.strip():
            daemon_port = DEFAULT_DAEMON_PORT
        else:
            try:
                daemon_port = int(raw_port.strip())
            except ValueError as exc:
                raise ValueError(f"KNOWLEDGE_DAEMON_PORT must be an integer, got {raw_port!r}") from exc

        remote_daemon_url = (os.environ.get("KNOWLEDGE_REMOTE_DAEMON_URL") or "").strip() or None
        allowed_hosts = parse_allowed_hosts(os.environ.get("KNOWLEDGE_ALLOWED_HOSTS"))
        api_token = (os.environ.get("KNOWLEDGE_API_TOKEN") or "").strip() or None
        bind_retry_seconds = _parse_float_env("KNOWLEDGE_BIND_RETRY_SECONDS", 60.0)
        bind_retry_interval = _parse_float_env("KNOWLEDGE_BIND_RETRY_INTERVAL", 2.0)
        query_log_enabled = _parse_bool_env("KNOWLEDGE_QUERY_LOG_ENABLED", False)
        error_trace_log_enabled = _parse_bool_env("KNOWLEDGE_ERROR_TRACE_LOG_ENABLED", False)
        daemon_log_verbose = _parse_bool_env("KNOWLEDGE_DAEMON_LOG_VERBOSE", False)

        return cls(
            vault_root=vault_root,
            runtime_dir=project_root / ".knowledge",
            qdrant_url=qdrant_url,
            collection_name=os.environ.get("KNOWLEDGE_COLLECTION", cls.DEFAULT_COLLECTION_NAME),
            dense_model=dense_model,
            client_name=client_name,
            project_root=project_root,
            reranker_model=reranker_model,
            qdrant_executable=os.environ.get("KNOWLEDGE_QDRANT_EXECUTABLE") or None,
            qdrant_native_storage=Path(os.environ["KNOWLEDGE_QDRANT_NATIVE_STORAGE"])
                if os.environ.get("KNOWLEDGE_QDRANT_NATIVE_STORAGE") else None,
            embedding_batch_size=int(os.environ.get("KNOWLEDGE_EMBEDDING_BATCH_SIZE", "8")),
            reranker_batch_size=int(os.environ.get("KNOWLEDGE_RERANKER_BATCH_SIZE", "8")),
            cpu_threads=int(os.environ.get("KNOWLEDGE_CPU_THREADS", "4")),
            cuda_memory_fraction=float(os.environ["KNOWLEDGE_CUDA_MEMORY_FRACTION"])
                if os.environ.get("KNOWLEDGE_CUDA_MEMORY_FRACTION") else None,
            inference_precision=os.environ.get("KNOWLEDGE_INFERENCE_PRECISION", "auto"),
            daemon_idle_timeout_minutes=int(os.environ.get("KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES", "0")),
            config_path=Path(raw_config_path) if (load_vault_config and node_role == "main" and raw_config_path) else None,
            vault_config=None if (load_vault_config and node_role == "main") else VaultConfig.default(),
            node_role=node_role,
            daemon_bind_host=daemon_bind_host,
            daemon_port=daemon_port,
            remote_daemon_url=remote_daemon_url,
            allowed_hosts=allowed_hosts,
            api_token=api_token,
            bind_retry_seconds=bind_retry_seconds,
            bind_retry_interval=bind_retry_interval,
            query_log_enabled=query_log_enabled,
            error_trace_log_enabled=error_trace_log_enabled,
            daemon_log_verbose=daemon_log_verbose,
            env_file=loaded_env_file,
        )
