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

# 危険モジュール既定集合（policy との和集合で検査・安全側のため消せない）
# network 系は段階2bで追加（③の文字列検査層・MiniMax r2#4・外部通信コードの捕捉）
_FORBIDDEN_MODULE_NAMES = {
    "os",
    "subprocess",
    "shutil",
    "socket",
    "pathlib",
    "urllib",
    "http",
    "requests",
    "httpx",
    "ftplib",
    "smtplib",
    "imaplib",
    "poplib",
    "telnetlib",
    "websocket",
    "websockets",
    "aiohttp",
    "grpc",
}

# env キー名に含まれていたら secret とみなすヒント語（大文字小文字を区別しない部分一致・①env継承サニタイズ）
# 過剰除去方向が安全側のため意図的に広い照合（例: AWS_SECRET_ACCESS_KEY は SECRET で捕捉）
_SECRET_ENV_HINTS = (
    "API_KEY",
    "APIKEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "PRIVATE_KEY",
    "CREDENTIAL",
)


def _apply_resource_limits(
    memory_mb: int | None = None,
    cpu_time_sec: int | None = None,
    disk_write_mb: int | None = None,
    nproc_limit: int | None = None,
    enforce: bool = False,
) -> None:
    """サンドボックス実行時のリソース制限を適用する（POSIXのみ）。

    policy 値を引数で受け取り・未指定時は環境変数/既定値にフォールバックする。
    disk_write_mb（RLIMIT_FSIZE）と nproc_limit（RLIMIT_NPROC）は段階2bで接続
    （ernie#3提案・yml既存の disk_write_mb は未接続だった）・None なら従来どおりスキップ。
    enforce=True の場合、setrlimit 失敗は例外として再送出する（⑧fail-closed・段階2a）。
    enforce=False の場合は従来どおり警告のみで続行する（制限環境での運用継続用）。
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

        if disk_write_mb is not None:
            fsize_bytes = disk_write_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_bytes, fsize_bytes))

        if nproc_limit is not None:
            resource.setrlimit(resource.RLIMIT_NPROC, (nproc_limit, nproc_limit))

        logger.debug(
            f"Applied resource limits: memory={effective_memory_mb}MB, cpu_time={effective_cpu_sec}s"
        )
    except (OSError, ValueError) as e:
        if enforce:
            raise
        logger.warning(f"Failed to apply resource limits: {e}")


def _apply_network_isolation(enforce: bool = False) -> None:
    """子プロセスを独立したネットワーク namespace へ入れる（③network遮断・段階2b）。

    os.unshare(CLONE_NEWUSER | CLONE_NEWNET) で子の外部接続を
    Network is unreachable（errno 101）にする。loopback は生存するため
    ローカルテストサーバは動き続ける（2026-11-30 実測）。
    uid/gid map を元 uid に書いて子の uid 挙動を変えない（実測 UID_AFTER=元uid）。
    Linux 固有（os.unshare は Linux のみ）・非 Linux または権限不足時は
    enforce=True で例外再送出（fail-closed）・False で警告継続（fail-open・既定）。
    既知の限界: NEWUSER 後は namespace 内でマウント系操作が可能になる
    （ctypes+libc.mount 経由の迂回は⑤と同根の文字列検査限界として既知）。
    """
    if not hasattr(os, "unshare"):
        if enforce:
            raise OSError("os.unshare is not available (network isolation requires Linux)")
        logger.debug("os.unshare not available. Skipping network isolation.")
        return
    try:
        # uid/gid は unshare **前** に取得する（unshare 後はマップ空で 65534(nobody) を
        # 返し・nobody へのマップ書込は EPERM になる・2026-12-01 実測で捕捉）
        uid = os.getuid()
        gid = os.getgid()
        os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNET)
        with open("/proc/self/setgroups", "w", encoding="utf-8") as f:
            f.write("deny")
        with open("/proc/self/gid_map", "w", encoding="utf-8") as f:
            f.write(f"{gid} {gid} 1")
        with open("/proc/self/uid_map", "w", encoding="utf-8") as f:
            f.write(f"{uid} {uid} 1")
        logger.debug("Network isolation applied (NEWUSER|NEWNET + uid/gid map)")
    except OSError as e:
        if enforce:
            raise
        logger.warning(f"Failed to apply network isolation: {e}")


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
    # 二重空白/タブを単一空白へ正規化（段階2b・glm r2#2: "import  os" の部分一致すり抜け防止）
    code_normalized = " ".join(code.split())
    code_lower = code_normalized.lower()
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
    `--flag=/path` 形式は = 以降も検査する（MLR r1 GLM#3採用・2026-11-30）。
    相対トークンは base_dir で絶対化し・~ トークンは expanduser する。
    既知の制限: $VAR/path 形式の変数展開は解決しない・`-p/etc` 形式の
    トークン結合（フラグへの直接結合= = を含まないもの）は検出しない。
    python -c のコード文字列内のパスは対象外（段階2b・⑤検査迂回対策）。
    """
    out: list[str] = []
    for element in cmd:
        for token in str(element).split():
            # --flag=/path 形式も = 以降を検査する（MLR r1 GLM#3採用・段階2aフォローアップ）
            candidates = [token]
            if "=" in token:
                candidates.append(token.split("=", 1)[1])
            for cand_token in candidates:
                if not _PATHY_TOKEN_RE.match(cand_token):
                    continue
                if cand_token.startswith("~"):
                    cand: str = os.path.expanduser(cand_token)
                elif cand_token.startswith("/"):
                    cand = cand_token
                else:
                    cand = os.path.join(base_dir, cand_token)
                out.append(os.path.normpath(cand))
    return out


def is_forbidden_path(path: str, policy: dict[str, Any]) -> bool:
    """パスが filesystem.forbidden_paths に該当するか判定する。

    3方式で照合する: ディレクトリプレフィックス（/etc → /etc/passwd を含む）・
    glob パターン（**/.env → 任意階層の .env）・realpath 照合（symlink の実体・段階2a）。
    symlink は abspath/normpath では解決されないため・存在するリンクは実体パスも照合する
    （realpath は strict=False で不存在パスでも例外を出さない・OSError 時は normpath にフォールバック）。
    """
    patterns = policy.get("forbidden_paths", []) if isinstance(policy, dict) else []
    if not patterns:
        return False

    p = str(path).strip()
    if not p:
        return False
    p_norm = os.path.normpath(p)
    try:
        p_real = os.path.realpath(p)
    except OSError:
        p_real = p_norm

    for pat in patterns:
        # pat 側も正規化する（'//etc'・'/etc/' 等の表記揺れですり抜け防止・MLR r1 ernie#4採用）
        # 注意: os.path.normpath はPOSIX仕様で先頭2重スラッシュ('//etc')を保持するため別途潰す
        pat = str(pat)
        if pat.startswith("/"):
            pat = "/" + os.path.normpath(pat).lstrip("/")
        if any(ch in pat for ch in "*?["):
            # glob パターン: 正規化パス・生パス・実体パスの3面で照合
            if fnmatch(p_norm, pat) or fnmatch(p, pat) or fnmatch(p_real, pat):
                return True
        else:
            # プレフィックス照合: 完全一致 or 「pat + /」で始まる（正規化+実体の2面）
            prefix = pat.rstrip("/") + "/"
            if p_norm == pat or p_norm.startswith(prefix):
                return True
            if p_real == pat or p_real.startswith(prefix):
                return True
    return False


def _repo_default_policy_path() -> str:
    """リポジトリ内 config/sandbox_policy.yml の絶対パスを返す（見つからなければ空文字）。"""
    for base in Path(__file__).resolve().parents:
        candidate = base / "config" / "sandbox_policy.yml"
        if candidate.is_file():
            return str(candidate)
    return ""


def build_sandbox_env(env: dict | None, policy: dict[str, Any]) -> dict:
    """子プロセスへ渡す環境変数を組み立てる（①env継承サニタイズ・段階2a）。

    env=None の場合は親プロセスの環境をコピーした上で secret 系キーを除去する。
    env を明示指定した場合も同様に除去する（sandbox 不変条件: 子に secret を渡さない）。
    除去対象: logging.redact_env_vars の明示リスト + キー名に secret 系ヒント語を
    含むもの（部分一致・キー名のみ判定し値は一切ログに出さない）。
    """
    source = dict(os.environ) if env is None else dict(env)
    # logging が非dict（yml の default[key]=value 置換経路で文字列化しうる）でも
    # AttributeError で全sandbox実行が死なないようガード（MLR r1 GLM#2採用・2026-11-30）
    logging_cfg = policy.get("logging")
    redact_raw = logging_cfg.get("redact_env_vars", []) or [] if isinstance(logging_cfg, dict) else []
    redact_upper = {str(k).upper() for k in redact_raw}
    filtered: dict[str, str] = {}
    removed: list[str] = []
    for key, value in source.items():
        upper = str(key).upper()
        if upper in redact_upper or any(h in upper for h in _SECRET_ENV_HINTS):
            removed.append(str(key))
            continue
        filtered[str(key)] = value
    # src/sitecustomize.py が起動時に .env を load_dotenv する裏口を塞ぐ
    # （子が PYTHONPATH 経由で src を拾うと env フィルタを迂回して secret を再取得する・2026-11-28 実測）
    filtered["NEXUS_SANDBOX_CHILD"] = "1"
    if removed:
        # キー名は列挙しない（DEBUG有効時の環境の秘密構造漏洩防止・MLR r1 ernie#6採用）
        logger.debug(f"Sanitized {len(removed)} env var(s) out of sandbox child")
    return filtered


def load_sandbox_policy(policy_path: str | None = None) -> dict[str, Any]:
    """sandbox_policy.yml を読み込んで辞書として返す。見つからない場合はデフォルト。"""
    default: dict[str, Any] = {
        "resource_limits": {
            "cpu_time_seconds": 30,
            "wall_time_seconds": 60,
            "memory_mb": 1024,
            "disk_write_mb": 100,
            # RLIMIT_NPROC 上限（段階2b・ernie#3提案・LLM生成テストの subprocess 連鎖を制限）
            "nproc_limit": 64,
            "enforce_resource_limits": True,
        },
        "retry_policy": {
            # retryable_errors は段階2bで廃止（2026-12-01判定・MLR 5機41指摘確定）:
            # timeout はリトライしない（即 return）・TransientSandboxError は raise 経路ゼロ。
            # policy に書き戻すと乖離検知 warning が出る（接続実装時はその限りでない）
            "max_retries": 1,
        },
        "network": {
            "enabled": False,
            # true で unshare 失敗時に例外（fail-closed）・false は警告継続（fail-open・段階2b）
            "enforce": False,
            "allowlist": [],
            "denylist": [],
        },
        "filesystem": {
            # 検査方式（段階2b接口・ymlコメント「deny_by_default 相当の接口検討」対応）
            # deny_by_default は未実装・指定時は警告（将来接続の接口）
            "mode": "deny_list",
            "allowed_paths": ["/tmp/nexuscore_sandbox"],  # nosec B108 — サンドボックス作業ディレクトリ（意図的な固定パス）
            "read_only_paths": ["/usr/lib"],
            # repo config/sandbox_policy.yml と同値（~/ 形式・load時に expanduser で解決・段階2a⑥）
            "forbidden_paths": [
                "/etc",
                "/var",
                "/boot",
                "/proc",
                "/sys",
                "/dev",
                "~/.ssh",
                "~/.gnupg",
                "~/.aws",
                "~/.azure",
                "~/.kube",
                "~/.config",
                "~/.env",
                "~/.secrets.env",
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
            # yml と同値へ同期（redact 乖離解消・2026-11-28）
            "redact_env_vars": ["OPENAI_API_KEY", "GITHUB_TOKEN", "GLM_API_KEY", "MINIMAX_API_KEY"],
        },
    }

    # default の ~/ 形式をここで展開する（ファイル不在・YAML破損・PyYAML不在の
    # 早期 return 経路でも展開済みになるように・段階2a⑥・test_default_policy_expands_tilde）
    fs = default["filesystem"]
    fs["forbidden_paths"] = [os.path.expanduser(str(p)) for p in fs["forbidden_paths"]]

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
        # ~/ 形式の forbidden_paths を環境ごとのホームに展開（⑥expanduser・段階2a）
        # glob パターン（**/.env 等）は expanduser しても変化しないため一括適用で安全
        fs = default.get("filesystem")
        if isinstance(fs, dict) and isinstance(fs.get("forbidden_paths"), list):
            fs["forbidden_paths"] = [os.path.expanduser(str(p)) for p in fs["forbidden_paths"]]
        # allowlist接口（段階2b）: deny_by_default は未実装・指定時に警告して deny_list 挙動で続行
        if isinstance(fs, dict) and fs.get("mode") == "deny_by_default":
            logger.warning(
                "filesystem.mode=deny_by_default is not implemented yet "
                "(段階2b接口). Falling back to deny_list behavior."
            )
        # 乖離検知（段階2b・glm#3採用）: policy=実装と乖離したら即検知する構造。
        # retryable_errors はコードから未接続（timeout は即 return）のため、
        # policy に書かれていると「設定が動く」誤認を生む=デッドコード警告
        retry_policy = default.get("retry_policy")
        if isinstance(retry_policy, dict) and retry_policy.get("retryable_errors"):
            logger.warning(
                "retry_policy.retryable_errors is not connected to code behavior "
                "(dead config・段階2b判定 2026-12-01: timeout はリトライしない). "
                "Remove it or implement the connection."
            )
        return default
    except (OSError, ValueError, yaml.YAMLError) as e:
        # yaml.YAMLError: ScannerError 等も捕捉（or2#2 指摘・2026-11-27 実測でタブ混入が ScannerError で伝播した）
        logger.warning(f"Failed to load sandbox policy from {policy_file}: {e}. Using defaults.")
        return default
