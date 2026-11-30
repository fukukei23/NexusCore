from __future__ import annotations

import enum
import functools
import logging
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nexuscore.core.sandbox._config import (
    _apply_network_isolation,
    _apply_resource_limits,
    _check_forbidden_modules,
    build_sandbox_env,
    cmd_path_candidates,
    is_forbidden_path,
    load_sandbox_policy,
)

logger = logging.getLogger(__name__)


class SandboxExceptionType(enum.Enum):
    """サンドボックス実行時の例外種別"""

    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    INVALID_OUTPUT = "invalid_output"
    EXECUTION_ERROR = "execution_error"
    NETWORK_ERROR = "network_error"


@dataclass
class SandboxResult:
    """サンドボックス実行結果"""

    stdout: str
    stderr: str
    returncode: int
    timed_out: bool = False
    exception_type: SandboxExceptionType | None = None
    execution_time_sec: float = 0.0


class SandboxExecutor:
    """サンドボックス実行エグゼキューター（タイムアウト制御、リトライ戦略、例外分類）。"""

    def __init__(
        self,
        default_timeout_sec: int = 300,
        max_retries: int = 3,
        retry_delay_sec: float = 1.0,
        policy: dict[str, Any] | None = None,
    ):
        self.policy = policy or load_sandbox_policy()

        resource_limits = self.policy.get("resource_limits", {})
        retry_policy = self.policy.get("retry_policy", {})

        self.default_timeout_sec = resource_limits.get("wall_time_seconds", default_timeout_sec)
        self.max_retries = retry_policy.get("max_retries", max_retries)
        self.retry_delay_sec = retry_delay_sec
        self.memory_mb = resource_limits.get("memory_mb")
        self.cpu_time_sec = resource_limits.get("cpu_time_seconds")
        self.disk_write_mb = resource_limits.get("disk_write_mb")
        self.nproc_limit = resource_limits.get("nproc_limit")
        self._filesystem_policy = self.policy.get("filesystem", {})
        self._forbidden_modules = list(
            self.policy.get("python_runtime", {}).get("forbidden_modules", [])
        )
        self.enforce_resource_limits = bool(
            resource_limits.get("enforce_resource_limits", True)
        )
        network_policy = self.policy.get("network", {})
        self.network_enabled = bool(network_policy.get("enabled", False))
        self.network_enforce = bool(network_policy.get("enforce", False))

    def run_in_sandbox(
        self,
        cmd: list[str],
        timeout_sec: int | None = None,
        cwd: str | Path | None = None,
        env: dict | None = None,
        retry_on_errors: bool = True,
    ) -> SandboxResult:
        """サンドボックスでコマンドを実行。"""
        from nexuscore.core.errors import SandboxSecurityError

        timeout = timeout_sec or self.default_timeout_sec

        # 事前ポリシー検査（fail-closed・リトライなし=既存 SandboxSecurityError 挙動に準拠）
        try:
            self._validate_before_run(cmd, cwd)
        except SandboxSecurityError as e:
            self._log_sandbox_error(
                None,
                SandboxExceptionType.EXECUTION_ERROR,
                f"Sandbox security violation: {str(e)[:200]}",
                {"cmd": cmd},
            )
            return SandboxResult(
                stdout="", stderr=str(e), returncode=-1,
                exception_type=SandboxExceptionType.EXECUTION_ERROR,
            )

        for attempt in range(self.max_retries + 1):
            try:
                result = self._execute_once(cmd, timeout, cwd, env)
                return result

            except subprocess.TimeoutExpired:
                # timeout はリトライしない（即 return・不変契約）
                # 段階2b判定（2026-12-01・MLR 5機41指摘の確定）: policy retryable_errors は廃止。
                # 根拠: sandbox子timeout起因abort=54run実測0件（リトライの利益観察ゼロ）+
                # リトライは wall_time 増+副作用重複+DoS 増幅のリスクのみ（B案明確支持ゼロ機）。
                # 外因性 transient timeout の実在観察時は限定リトライ（B-lite）を再検討する
                exception_type = SandboxExceptionType.TIMEOUT
                self._log_sandbox_error(
                    None, exception_type, "Sandbox timed out", {"cmd": cmd, "timeout": timeout}
                )
                return SandboxResult(
                    stdout="", stderr=f"Timeout after {timeout} seconds",
                    returncode=-1, timed_out=True, exception_type=exception_type,
                )

            except Exception as e:  # noqa: BLE001 — sandbox error classification after specific TimeoutExpired catch
                exception_type = self._classify_exception(e)

                from nexuscore.core.errors import SandboxSecurityError

                if isinstance(e, SandboxSecurityError):
                    self._log_sandbox_error(
                        None, SandboxExceptionType.EXECUTION_ERROR,
                        f"Sandbox security violation: {str(e)[:200]}", {"cmd": cmd},
                    )
                    return SandboxResult(
                        stdout="", stderr=str(e), returncode=-1,
                        exception_type=SandboxExceptionType.EXECUTION_ERROR,
                    )

                self._log_sandbox_error(
                    None, exception_type, f"Sandbox execution error: {str(e)[:200]}", {"cmd": cmd}
                )

                if exception_type == SandboxExceptionType.EXECUTION_ERROR:
                    return SandboxResult(
                        stdout="", stderr=str(e), returncode=-1, exception_type=exception_type,
                    )

                if retry_on_errors and attempt < self.max_retries:
                    delay = self.retry_delay_sec * (2**attempt)
                    logger.warning(
                        f"Sandbox execution failed (attempt {attempt + 1}/{self.max_retries + 1}): {e}. "
                        f"Retrying in {delay:.1f}s..."
                    )
                    time.sleep(delay)
                    continue

                return SandboxResult(
                    stdout="", stderr=str(e), returncode=-1, exception_type=exception_type,
                )

    def _validate_before_run(self, cmd: list[str], cwd: str | Path | None) -> None:
        """実行前のポリシー検査（forbidden_modules・cwd/cmd内 forbidden_paths）。fail-closed。

        cmd は全体を結合して文字列検査する（python -c のインラインコードを捕捉）。
        cmd の各トークンはパス候補として forbidden_paths 照合する（段階2a・cmd内パス検査）。
        cwd は絶対パスへ正規化してから照合する（相対パスの '/etc' すり抜け防止・GLM#3 指摘）。

        既知の限界（MLR r1 2026-11-30記録・段階2b候補）:
        ①検査後の symlink 差し替え（TOCTOU）は事前検査では防げない
        ②子が `env -u NEXUS_SANDBOX_CHILD` や dotenv 明示読込で裏口ガードを迂回しうる
          （NEXUS_SANDBOX_CHILD ガードは正規子プロセスの受動的 env 継承を止める用途・
           悪意あるコードからの完全隔離ではない=本sandboxは文字列検査基盤）
        """
        import os

        from nexuscore.core.errors import SandboxSecurityError

        joined_cmd = " ".join(str(c) for c in cmd)
        _check_forbidden_modules(joined_cmd, forbidden_modules=self._forbidden_modules)

        base_dir = os.path.abspath(str(cwd)) if cwd is not None else os.getcwd()
        for cand in cmd_path_candidates(cmd, base_dir):
            if is_forbidden_path(cand, self._filesystem_policy):
                logger.warning(f"Forbidden sandbox cmd path detected: {cand}")
                raise SandboxSecurityError(f"Forbidden sandbox cmd path: {cand}")

        if cwd is not None and is_forbidden_path(os.path.abspath(str(cwd)), self._filesystem_policy):
            logger.warning(f"Forbidden sandbox cwd detected: {cwd}")
            raise SandboxSecurityError(f"Forbidden sandbox cwd: {cwd}")

    def _execute_once(
        self,
        cmd: list[str],
        timeout_sec: int,
        cwd: str | Path | None,
        env: dict | None,
    ) -> SandboxResult:
        """1回の実行（リトライなし）。"""
        import os

        start_time = time.time()

        preexec_fn = None
        if os.name == "posix":
            # policy 値（memory_mb・cpu_time_sec）を渡す・preexec_fn は引数なし callable である必要があるため partial
            rlimits = functools.partial(
                _apply_resource_limits,
                memory_mb=self.memory_mb,
                cpu_time_sec=self.cpu_time_sec,
                disk_write_mb=self.disk_write_mb,
                nproc_limit=self.nproc_limit,
                enforce=self.enforce_resource_limits,
            )
            if self.network_enabled:
                # ③network遮断（段階2b）: network 有効時のみ子を netns へ隔離する
                # 既定（enabled=False）は rlimit partial のまま=既存フローと完全同一
                net = functools.partial(
                    _apply_network_isolation, enforce=self.network_enforce
                )

                def preexec_fn() -> None:
                    rlimits()
                    net()

            else:
                preexec_fn = rlimits

        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_sec,
            cwd=cwd, env=build_sandbox_env(env, self.policy), preexec_fn=preexec_fn,
        )

        execution_time = time.time() - start_time

        return SandboxResult(
            stdout=result.stdout, stderr=result.stderr,
            returncode=result.returncode, timed_out=False,
            execution_time_sec=execution_time,
        )

    def _log_sandbox_error(
        self,
        run_db_id: int | None,
        error_type: SandboxExceptionType,
        message: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """サンドボックスエラーを ExecutionLog に記録する。"""
        try:
            from nexuscore.webapp.logging_service import log_execution_event
        except ImportError:
            return
        except Exception:  # noqa: BLE001 — モジュール初期化エラー等の追加キャッチ
            return

        base_payload: dict[str, Any] = {"error_type": error_type.value}
        if payload:
            base_payload.update(payload)

        log_execution_event(
            run_id=run_db_id, source="SANDBOX", level="ERROR",
            message=message, payload=base_payload,
        )

    def _classify_exception(self, exception: Exception) -> SandboxExceptionType:
        """例外を分類。"""
        error_msg = str(exception).lower()

        if any(
            keyword in error_msg
            for keyword in ["rate limit", "rate_limit", "429", "too many requests"]
        ):
            return SandboxExceptionType.RATE_LIMIT

        if any(keyword in error_msg for keyword in ["connection", "network", "timeout", "dns"]):
            return SandboxExceptionType.NETWORK_ERROR

        return SandboxExceptionType.EXECUTION_ERROR


_default_executor = SandboxExecutor()


def run_in_sandbox(
    cmd: list[str],
    timeout_sec: int = 300,
    cwd: str | Path | None = None,
    env: dict | None = None,
    retry_on_errors: bool = True,
) -> SandboxResult:
    """サンドボックスでコマンドを実行（簡易インターフェース）。"""
    return _default_executor.run_in_sandbox(
        cmd=cmd, timeout_sec=timeout_sec, cwd=cwd, env=env, retry_on_errors=retry_on_errors,
    )
