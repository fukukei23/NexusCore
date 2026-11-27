from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

try:
    import resource
except ImportError:
    resource = None  # type: ignore[assignment]

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_MEMORY_LIMIT_MB = int(os.getenv("NEXUS_SANDBOX_MEMORY_MB", "512"))
_CPU_TIME_LIMIT_SEC = int(os.getenv("NEXUS_SANDBOX_CPU_SEC", "30"))

_FORBIDDEN_MODULE_NAMES = {"os", "subprocess", "shutil", "socket", "pathlib"}


def _apply_resource_limits(
    memory_mb: int | None = None, cpu_time_sec: int | None = None
) -> None:
    """サンドボックス実行時のリソース制限を適用する（POSIXのみ）。

    policy 値を引数で受け取り・未指定時は環境変数/既定値にフォールバックする。
    """
    if os.name != "posix":
        return

    if resource is None:
        logger.debug("resource module is not available. Skipping resource limits.")
        return

    effective_memory_mb = memory_mb if memory_mb is not None else _MEMORY_LIMIT_MB
    effective_cpu_sec = cpu_time_sec if cpu_time_sec is not None else _CPU_TIME_LIMIT_SEC

    try:
        memory_limit_bytes = effective_memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory_limit_bytes, memory_limit_bytes))

        resource.setrlimit(resource.RLIMIT_CPU, (effective_cpu_sec, effective_cpu_sec))

        logger.debug(
            f"Applied resource limits: memory={effective_memory_mb}MB, cpu_time={effective_cpu_sec}s"
        )
    except (OSError, ValueError) as e:
        logger.warning(f"Failed to apply resource limits: {e}")


def _check_forbidden_modules(
    code: str, forbidden_modules: Iterable[str] | None = None
) -> None:
    """コード文字列内に危険なモジュールのインポートが含まれていないか検査する。

    forbidden_modules は既定集合（_FORBIDDEN_MODULE_NAMES）との**和集合**で検査する
    （or2#2 指摘・policy が空/欠落でも既定集合を残す=安全側）。
    既知の制限: 文字列部分一致のため、cmd 中の引数（コミットメッセージ等）に
    "import os" という文字列が含まれる場合も誤検知する。
    """
    from nexuscore.core.errors import SandboxSecurityError

    names = set(_FORBIDDEN_MODULE_NAMES)
    if forbidden_modules is not None:
        names |= set(forbidden_modules)
    code_lower = code.lower()
    detected_modules = []

    for module_name in names:
        patterns = [
            f"import {module_name}",
            f"from {module_name} import",
            f"import {module_name} as",
        ]
        for pattern in patterns:
            if pattern in code_lower:
                detected_modules.append(module_name)
                break

    if detected_modules:
        module_list = ", ".join(sorted(set(detected_modules)))
        logger.warning(f"Forbidden module usage detected: {module_list}")
        raise SandboxSecurityError(f"Forbidden module(s) detected in code: {module_list}")


# cmd 要素からパス候補トークンを抽出するための判定（段階2a・cmd内パス検査）
# 先頭が /・~/・~・./・../ のトークン + 裸の .env/.git（cwd 相対で glob 照合させる）
_PATHY_TOKEN_RE = re.compile(r"^(?:/|~/|~$|\.{1,2}/|\.(?:env|git)$)")


def cmd_path_candidates(cmd: list[str], base_dir: str) -> list[str]:
    """cmd要素からパス候補トークンを抽出し・絶対パス化して返す。

    空白区切りトークン単位で判定する（"cat /etc/passwd" の第2トークン等を拾う）。
    相対トークンは base_dir で絶対化し・~ トークンは expanduser する。
    既知の制限: $VAR/path 形式の変数展開は解決しない・`-p/etc` 形式の
    トークン結合（フラグへの直接結合）は検出しない。
    """
    out: list[str] = []
    for element in cmd:
        for token in str(element).split():
            if not _PATHY_TOKEN_RE.match(token):
                continue
            if token.startswith("~"):
                cand: str = os.path.expanduser(token)
            elif token.startswith("/"):
                cand = token
            else:
                cand = os.path.join(base_dir, token)
            out.append(os.path.normpath(cand))
    return out


def is_forbidden_path(path: str, policy: dict[str, Any]) -> bool:
    """パスが filesystem.forbidden_paths に該当するか判定する。

    ディレクトリプレフィックス（/etc → /etc/passwd を含む）と
    glob パターン（**/.env → 任意階層の .env）の 2 方式で照合する。
    限界（段階1の既知制約）: symlink 辿りは normpath で拾えない=段階2候補。
    """
    patterns = policy.get("forbidden_paths", []) if isinstance(policy, dict) else []
    if not patterns:
        return False

    p = str(path).strip()
    if not p:
        return False
    p_norm = os.path.normpath(p)

    for pat in patterns:
        pat = str(pat)
        if any(ch in pat for ch in "*?["):
            # glob パターン: 正規化パス・生パスの両方で照合
            if fnmatch(p_norm, pat) or fnmatch(p, pat):
                return True
        else:
            # プレフィックス照合: 完全一致 or 「pat + /」で始まる
            prefix = pat.rstrip("/") + "/"
            if p_norm == pat or p_norm.startswith(prefix):
                return True
    return False


def _repo_default_policy_path() -> str:
    """リポジトリ内 config/sandbox_policy.yml の絶対パスを返す（見つからなければ空文字）。"""
    for base in Path(__file__).resolve().parents:
        candidate = base / "config" / "sandbox_policy.yml"
        if candidate.is_file():
            return str(candidate)
    return ""


def load_sandbox_policy(policy_path: str | None = None) -> dict[str, Any]:
    """sandbox_policy.yml を読み込んで辞書として返す。見つからない場合はデフォルト。"""
    default: dict[str, Any] = {
        "resource_limits": {
            "cpu_time_seconds": 30,
            "wall_time_seconds": 60,
            "memory_mb": 1024,
            "disk_write_mb": 100,
        },
        "retry_policy": {
            "max_retries": 1,
            "retryable_errors": ["TimeoutError", "TransientSandboxError"],
        },
        "network": {
            "enabled": False,
            "allowlist": [],
            "denylist": [],
        },
        "filesystem": {
            "allowed_paths": ["/tmp/nexuscore_sandbox"],  # nosec B108 — サンドボックス作業ディレクトリ（意図的な固定パス）
            "read_only_paths": ["/usr/lib"],
            # repo config/sandbox_policy.yml と同値へ同期（or2#2 指摘・default 乖離解消 2026-11-27）
            "forbidden_paths": [
                "/etc",
                "/var",
                "/boot",
                "/proc",
                "/sys",
                "/dev",
                "/home/yn4416/.ssh",
                "/home/yn4416/.gnupg",
                "/home/yn4416/.aws",
                "/home/yn4416/.azure",
                "/home/yn4416/.kube",
                "/home/yn4416/.config",
                "/home/yn4416/.env",
                "/home/yn4416/.secrets.env",
                "**/.env",
                "**/.git",
            ],
        },
        "python_runtime": {
            "forbidden_modules": ["os", "subprocess", "socket", "shutil"],
            "allowed_modules_extra": [],
        },
        "logging": {
            "level": "INFO",
            "redact_env_vars": ["GLM_API_KEY", "MINIMAX_API_KEY", "GITHUB_TOKEN"],
        },
    }

    if yaml is None:
        logger.warning("PyYAML is not installed. Using default sandbox policy.")
        return default

    path = (
        policy_path
        or os.getenv("NEXUSCORE_SANDBOX_POLICY")
        or _repo_default_policy_path()
        or "sandbox_policy.yml"
    )
    policy_file = Path(path)

    if not policy_file.exists():
        logger.debug(f"Sandbox policy file not found: {policy_file}. Using defaults.")
        return default

    try:
        with policy_file.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if isinstance(data, dict):
            for key, value in data.items():
                if isinstance(value, dict) and key in default:
                    default[key].update(value)
                else:
                    default[key] = value
        return default
    except (OSError, ValueError, yaml.YAMLError) as e:
        # yaml.YAMLError: ScannerError 等も捕捉（or2#2 指摘・2026-11-27 実測でタブ混入が ScannerError で伝播した）
        logger.warning(f"Failed to load sandbox policy from {policy_file}: {e}. Using defaults.")
        return default
