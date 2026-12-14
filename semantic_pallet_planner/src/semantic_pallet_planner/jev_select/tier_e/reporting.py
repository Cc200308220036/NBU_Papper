"""Standardized Tier-E/P artifact persistence, desensitization, and denominator summaries."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from ..contracts import JevSelectError

PRIVATE_TEXT_PATTERN = re.compile(
    r"(?:file://|(?<!\w)/(?:Users|home|private|tmp|var|Volumes|opt|mnt|root|etc)/"
    r"|[A-Z]:\\|\bBearer\s+\S+|\bsk-[\w-]{12,}|\bTYPESAFE_API_KEY\b)",
    re.I,
)
SENSITIVE_KEY_TOKENS = (
    "authorization",
    "api_key",
    "apikey",
    "x-api-key",
    "secret",
    "password",
    "access_token",
    "auth_token",
    "bearer_token",
    "credential",
)
MONITOR_STATUSES = ("STABLE", "UNSTABLE", "UNASSESSABLE", "ERROR", "DISABLED")


def is_sensitive_key(key: str) -> bool:
    """Return True if a JSON key name indicates a secret or auth header."""
    lowered = key.lower()
    return any(tok in lowered for tok in SENSITIVE_KEY_TOKENS)


def redact_mapping(value: Any) -> Any:
    """Deep-copy a JSON-compatible object while redacting sensitive key values."""
    if isinstance(value, dict):
        return {
            k: ("[REDACTED]" if is_sensitive_key(str(k)) else redact_mapping(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_mapping(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_mapping(item) for item in value)
    return value


def find_private_text_leaks(text: str) -> list[str]:
    """Return all matched local paths or credential patterns in serialized output text."""
    return [match.group(0) for match in PRIVATE_TEXT_PATTERN.finditer(text)]


def assert_desensitized_text(text: str, *, context: str = "artifact") -> None:
    """Reject outputs containing machine-local absolute paths or secret tokens."""
    leaks = find_private_text_leaks(text)
    if leaks:
        raise JevSelectError("desensitization_failed", f"{context}: {leaks[0]}")


def write_text(path: Path, text: str, *, check_desensitized: bool = True) -> dict[str, Any]:
    """Write UTF-8 text after optional desensitization check and return digest receipt."""
    if check_desensitized:
        assert_desensitized_text(text, context=path.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = text.encode("utf-8")
    path.write_bytes(encoded)
    return {
        "file": path.name,
        "utf8_bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
    }


def write_json(path: Path, payload: Any, *, check_desensitized: bool = True) -> dict[str, Any]:
    """Write pretty deterministic UTF-8 JSON with redaction and optional leak check."""
    sanitized = redact_mapping(payload)
    text = json.dumps(sanitized, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
    return write_text(path, text, check_desensitized=check_desensitized)


def render_exp_card(
    *,
    title: str,
    hypothesis: str,
    inputs: str,
    arms: Sequence[str],
    budget: str,
    decision_rule: str,
    exposure_tag: str = "EXPOSED_EXPLORATION",
    extra_notes: Sequence[str] = (),
) -> str:
    """Render the standard concise (<= 1 page) Tier-E exp_card.md."""
    lines = [
        f"# {title}",
        "",
        f"- **暴露与范围标签**：`{exposure_tag}`",
        f"- **检验假设**：{hypothesis}",
        f"- **输入与基线**：{inputs}",
        f"- **对照组设置**：{'; '.join(arms)}",
        f"- **最大预算与停批条件**：{budget}",
        f"- **预注册判据**：{decision_rule}",
    ]
    for note in extra_notes:
        lines.append(f"- **补充边界**：{note}")
    return "\n".join(lines) + "\n"


def write_tier_e_bundle(
    output_dir: Path,
    *,
    exp_card: str,
    config: dict[str, Any],
    results: Any,
    metrics: dict[str, Any],
    summary: str | None = None,
    check_desensitized: bool = True,
) -> dict[str, dict[str, Any]]:
    """Persist the minimal 5-item Tier-E delivery bundle without copying code_snapshot/."""
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "raw").mkdir(exist_ok=True)
    receipts: dict[str, dict[str, Any]] = {
        "exp_card.md": write_text(output_dir / "exp_card.md", exp_card, check_desensitized=check_desensitized),
        "config.json": write_json(output_dir / "config.json", config, check_desensitized=check_desensitized),
        "results.json": write_json(output_dir / "results.json", results, check_desensitized=check_desensitized),
        "metrics.json": write_json(output_dir / "metrics.json", metrics, check_desensitized=check_desensitized),
    }
    if summary is not None:
        receipts["summary.md"] = write_text(
            output_dir / "summary.md", summary, check_desensitized=check_desensitized
        )
    return receipts


def summarize_denominator(
    records: Sequence[Mapping[str, Any]],
    *,
    status_key: str = "status",
    monitor_key: str = "stability_status",
) -> dict[str, Any]:
    """Summarize full-denominator slot statuses and post-selection stability counts."""
    status_counts = Counter(str(row.get(status_key, "UNKNOWN")) for row in records)
    monitor_counts = {name: 0 for name in MONITOR_STATUSES}
    other_monitor: Counter[str] = Counter()
    for row in records:
        mon = row.get(monitor_key)
        if mon is None:
            continue
        mon_str = str(mon)
        if mon_str in monitor_counts:
            monitor_counts[mon_str] += 1
        else:
            other_monitor[mon_str] += 1
    result: dict[str, Any] = {
        "planned_total": len(records),
        "status_counts": dict(sorted(status_counts.items())),
        "monitor_counts": monitor_counts,
    }
    if other_monitor:
        result["other_monitor_counts"] = dict(sorted(other_monitor.items()))
    return result
