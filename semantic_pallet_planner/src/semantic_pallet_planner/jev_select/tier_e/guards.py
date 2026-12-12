"""Shared runtime isolation guards and safe environment telemetry for Tier-E/P runs."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import platform
import sys
from typing import Any, Iterator, Mapping

_CREDENTIAL_PREFIXES = (".env", "credentials", "typesafe_api_key")
_CREDENTIAL_NAMES = frozenset({".netrc", "deepseek_api.md"})
_CREDENTIAL_SUFFIXES = (".pem", ".key")
_SENSITIVE_ENV_TOKENS = ("api_key", "apikey", "token", "secret", "credential", "password", "authorization")
_READONLY_PLATFORM_PROBES: tuple[tuple[str, ...], ...] = (
    ("uname", "-p"),
    ("file", "-b", sys.executable),
    ("file", "-b", str(Path(sys.executable).resolve())),
)

_ACTIVE_GUARDS: list[tuple["GuardPolicy", dict[str, int]]] = []
_HOOK_INSTALLED = False


@dataclass(frozen=True)
class GuardPolicy:
    """Declarative runtime isolation policy enforced via sys.addaudithook."""

    block_pool1: bool = True
    block_raw: bool = False
    block_credentials: bool = True
    block_network: bool = True
    block_subprocess: bool = True
    allowed_subprocesses: tuple[tuple[str, ...], ...] = ()


def _new_counters() -> dict[str, int]:
    return {
        "blocked_network": 0,
        "blocked_subprocess": 0,
        "blocked_pool1": 0,
        "blocked_raw": 0,
        "blocked_credentials": 0,
    }


def _inspect_path(raw_path: object) -> tuple[tuple[str, ...], tuple[str, ...]]:
    path = Path(os.fsdecode(raw_path))
    parts = [part.lower() for part in path.parts]
    names = [path.name.lower()]
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        resolved = None
    if resolved is not None:
        parts.extend(part.lower() for part in resolved.parts)
        names.append(resolved.name.lower())
    return tuple(parts), tuple(names)


def _check_policy(policy: GuardPolicy, counters: dict[str, int], event: str, args: tuple[Any, ...]) -> None:
    if policy.block_network and event.startswith("socket."):
        counters["blocked_network"] += 1
        raise PermissionError(f"Isolation guard blocked network event: {event}")
    if policy.block_subprocess and event in {"os.system", "subprocess.Popen"}:
        cmd = tuple(str(x) for x in args[1]) if event == "subprocess.Popen" and len(args) > 1 and isinstance(args[1], (list, tuple)) else ()
        if event == "os.system" or cmd not in policy.allowed_subprocesses:
            counters["blocked_subprocess"] += 1
            raise PermissionError(f"Isolation guard blocked subprocess event: {event}")
    if event not in {"open", "os.listdir", "os.scandir"} or not args:
        return
    if not isinstance(args[0], (str, bytes, os.PathLike)):
        return
    parts, names = _inspect_path(args[0])
    if policy.block_pool1 and any(part.startswith("pool1") for part in parts):
        counters["blocked_pool1"] += 1
        raise PermissionError("Isolation guard blocked Pool 1 holdout access")
    if policy.block_raw and "raw" in parts:
        counters["blocked_raw"] += 1
        raise PermissionError("Isolation guard blocked raw corpus access")
    if policy.block_credentials and any(
        name.startswith(_CREDENTIAL_PREFIXES)
        or name in _CREDENTIAL_NAMES
        or name.endswith(_CREDENTIAL_SUFFIXES)
        for name in names
    ):
        counters["blocked_credentials"] += 1
        raise PermissionError("Isolation guard blocked credential file access")


def _audit_dispatcher(event: str, args: tuple[Any, ...]) -> None:
    for policy, counters in list(_ACTIVE_GUARDS):
        _check_policy(policy, counters, event, args)


@contextmanager
def isolation_guard(policy: GuardPolicy | None = None) -> Iterator[dict[str, int]]:
    """Enforce read-only / holdout / credential isolation without monkey-patching stdlib."""
    global _HOOK_INSTALLED
    if not _HOOK_INSTALLED:
        sys.addaudithook(_audit_dispatcher)
        _HOOK_INSTALLED = True
    active = policy or GuardPolicy()
    counters = _new_counters()
    entry = (active, counters)
    _ACTIVE_GUARDS.append(entry)
    try:
        yield counters
    finally:
        _ACTIVE_GUARDS.remove(entry)


def pool1_isolation_guard(*, allow_network: bool = False, allow_raw: bool = True) -> Iterator[dict[str, int]]:
    """Keep Pool 1 permanent holdout and credential files untouched during development runs."""
    return isolation_guard(
        GuardPolicy(
            block_pool1=True,
            block_raw=not allow_raw,
            block_credentials=True,
            block_network=not allow_network,
            block_subprocess=not allow_network,
            allowed_subprocesses=_READONLY_PLATFORM_PROBES,
        )
    )


def offline_archive_guard() -> Iterator[dict[str, int]]:
    """Strict offline audit guard: zero sockets, subprocesses, raw corpus, Pool 1, or credentials."""
    return isolation_guard(
        GuardPolicy(
            block_pool1=True,
            block_raw=True,
            block_credentials=True,
            block_network=True,
            block_subprocess=True,
        )
    )


def is_sensitive_env_key(key: str) -> bool:
    """Return True when an environment variable name could hold a secret or token."""
    lowered = key.lower()
    return any(tok in lowered for tok in _SENSITIVE_ENV_TOKENS)


def safe_env_snapshot(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of non-sensitive environment variables without mutating os.environ."""
    source = os.environ if environ is None else environ
    return {k: v for k, v in source.items() if not is_sensitive_env_key(k)}


def read_git_head(repo: Path) -> str:
    """Resolve current Git HEAD commit SHA by reading .git metadata directly (no subprocess)."""
    git_dir = repo / ".git"
    if git_dir.is_file():
        pointer = git_dir.read_text(encoding="utf-8").strip()
        if pointer.startswith("gitdir:"):
            git_dir = (repo / pointer.split(":", 1)[1].strip()).resolve()
    head_file = git_dir / "HEAD"
    if not head_file.is_file():
        return "UNKNOWN"
    content = head_file.read_text(encoding="utf-8").strip()
    if not content.startswith("ref:"):
        return content
    ref_name = content.split(":", 1)[1].strip()
    search_dirs = [git_dir]
    commondir_file = git_dir / "commondir"
    if commondir_file.is_file():
        search_dirs.append((git_dir / commondir_file.read_text(encoding="utf-8").strip()).resolve())
    for base in search_dirs:
        ref_file = base / ref_name
        if ref_file.is_file():
            return ref_file.read_text(encoding="utf-8").strip()
    for base in search_dirs:
        packed = base / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8").splitlines():
                if line and not line.startswith("#") and line.endswith(f" {ref_name}"):
                    return line.split()[0]
    return "UNKNOWN"


def collect_runtime_env(repo: Path | None = None) -> dict[str, Any]:
    """Collect cross-machine informational runtime metadata without spawning subprocesses."""
    system_name = platform.system()
    release = platform.release()
    info: dict[str, Any] = {
        "os": system_name,
        "platform": f"{system_name}-{release}" if release else system_name,
        "machine": platform.machine(),
        "python_version": platform.python_version(),
    }
    if repo is not None:
        info["git_head"] = read_git_head(repo)
    return info
