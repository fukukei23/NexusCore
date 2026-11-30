"""sandbox_policy.yml 適用（A′案段階1）のテスト。

policy 値接続・forbidden_modules 呼び出し・forbidden_paths 検査の fail-closed 動作を検証する。
"""
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from nexuscore.core.errors import SandboxSecurityError
from nexuscore.core.sandbox._config import (
    _check_forbidden_modules,
    _repo_default_policy_path,
    is_forbidden_path,
    load_sandbox_policy,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = REPO_ROOT / "config" / "sandbox_policy.yml"


# ---------------------------------------------------------------------------
# Task 2: 探索パス（repo config 発見）
# ---------------------------------------------------------------------------

class TestPolicyDiscovery:
    def test_repo_default_policy_path_finds_config(self):
        path = _repo_default_policy_path()
        assert path == str(POLICY_PATH), f"実際: {path}"

    def test_load_policy_without_env_uses_repo_config(self, monkeypatch):
        monkeypatch.delenv("NEXUSCORE_SANDBOX_POLICY", raising=False)
        policy = load_sandbox_policy()
        # repo config の実値が読めている証拠: forbidden_paths に /home の全面禁止が無い
        assert "/home" not in policy["filesystem"]["forbidden_paths"]
        assert "/etc" in policy["filesystem"]["forbidden_paths"]

    def test_env_override_wins(self, monkeypatch, tmp_path):
        custom = tmp_path / "custom_policy.yml"
        custom.write_text(
            "filesystem:\n  forbidden_paths:\n    - '/custom/forbidden'\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("NEXUSCORE_SANDBOX_POLICY", str(custom))
        policy = load_sandbox_policy()
        assert policy["filesystem"]["forbidden_paths"] == ["/custom/forbidden"]


# ---------------------------------------------------------------------------
# Task 3: _check_forbidden_modules 引数化
# ---------------------------------------------------------------------------

class TestCheckForbiddenModules:
    def test_import_os_raises(self):
        with pytest.raises(SandboxSecurityError, match="os"):
            _check_forbidden_modules("x = 1\nimport os\nprint(x)")

    def test_from_import_raises(self):
        with pytest.raises(SandboxSecurityError, match="subprocess"):
            _check_forbidden_modules("from subprocess import run")

    def test_import_as_raises(self):
        with pytest.raises(SandboxSecurityError, match="socket"):
            _check_forbidden_modules("import socket as sk")

    def test_clean_code_passes(self):
        _check_forbidden_modules("print('hello')\nimport json\ndf = json.loads('{}')")

    def test_case_insensitive(self):
        with pytest.raises(SandboxSecurityError):
            _check_forbidden_modules("IMPORT OS")

    def test_custom_list(self):
        with pytest.raises(SandboxSecurityError, match="numpy"):
            _check_forbidden_modules("import numpy", forbidden_modules=["numpy"])
        # os は既定集合との和集合で検知される（2026-11-27 MLR or2#2採用・空リストでも既定集合を残す安全側へ変更）
        with pytest.raises(SandboxSecurityError, match="os"):
            _check_forbidden_modules("import os", forbidden_modules=["numpy"])

    def test_none_uses_default_set(self):
        # 引数 None なら既定集合（os を含む）で検査する=後方互換
        with pytest.raises(SandboxSecurityError):
            _check_forbidden_modules("import os", forbidden_modules=None)


# ---------------------------------------------------------------------------
# Task 4: is_forbidden_path
# ---------------------------------------------------------------------------

FP = ["etc", "/etc", "/home/yn4416/.ssh", "/home/yn4416/.secrets.env", "**/.env"]


class TestIsForbiddenPath:
    def test_prefix_match_directory(self):
        # /etc 配下は全て forbidden
        assert is_forbidden_path("/etc/passwd", {"forbidden_paths": ["/etc"]}) is True
        assert is_forbidden_path("/etc/ssh/ssh_config", {"forbidden_paths": ["/etc"]}) is True

    def test_exact_match_file(self):
        assert is_forbidden_path("/home/yn4416/.secrets.env", {"forbidden_paths": FP}) is True

    def test_glob_match_dotslash_env(self):
        assert is_forbidden_path("/tmp/proj/.env", {"forbidden_paths": FP}) is True
        assert is_forbidden_path("/home/x/deep/nest/.env", {"forbidden_paths": FP}) is True

    def test_project_path_allowed(self):
        # 作業ディレクトリ ~/projects は forbidden でないこと（A′案の核心）
        assert is_forbidden_path("/home/yn4416/projects/NexusCore", {"forbidden_paths": FP}) is False
        assert is_forbidden_path("/tmp/x/out.txt", {"forbidden_paths": FP}) is False

    def test_traversal_normalized(self):
        # /etc/../home/... は正規化で .ssh プレフィックス一致となる
        assert is_forbidden_path("/etc/../home/yn4416/.ssh/id_rsa", {"forbidden_paths": FP}) is True

    def test_empty_policy_false(self):
        assert is_forbidden_path("/etc", {"forbidden_paths": []}) is False
        assert is_forbidden_path("/etc", {}) is False

    def test_empty_string_false(self):
        assert is_forbidden_path("", {"forbidden_paths": FP}) is False


# ---------------------------------------------------------------------------
# Task 5: SandboxExecutor policy 値接続（memory/cpu）
# ---------------------------------------------------------------------------

def _exec_policy() -> dict:
    return {
        "resource_limits": {"cpu_time_seconds": 30, "wall_time_seconds": 60, "memory_mb": 1024},
        "retry_policy": {"max_retries": 1},
        "filesystem": {"forbidden_paths": ["/etc"]},
        "python_runtime": {"forbidden_modules": ["os", "subprocess"]},
    }


@contextmanager
def _sandbox_script(code: str):
    """子プロセス実行用のスクリプトファイルを tmp に書いて yield する（段階2b）。

    script ファイルの中身は cmd 文字列検査の対象外（既知限界・docstring記載）のため、
    socket 等の forbidden_modules 語を含むプローブを安全に実行できる。
    """
    import tempfile

    fd, path = tempfile.mkstemp(suffix=".py")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(code)
    try:
        yield Path(path)
    finally:
        os.unlink(path)


class TestExecutorPolicyWiring:
    def test_executor_reads_policy_limits(self):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        assert ex.memory_mb == 1024
        assert ex.cpu_time_sec == 30

    def test_resource_limits_receive_policy_values(self):
        # preexec_fn は子プロセス内で実行されるため親の captured に反映されない=
        # subprocess.run をモックし・partial に束縛された policy 値を検査する
        from unittest.mock import MagicMock

        from nexuscore.core.sandbox_executor import SandboxExecutor

        mock_result = MagicMock()
        mock_result.stdout = "output"
        mock_result.stderr = ""
        mock_result.returncode = 0

        with patch("nexuscore.core.sandbox_executor.subprocess.run") as mock_run:
            mock_run.return_value = mock_result
            ex = SandboxExecutor(policy=_exec_policy())
            ex.run_in_sandbox([sys.executable, "-c", "print('ok')"], timeout_sec=10)

        pre = mock_run.call_args.kwargs["preexec_fn"]
        assert pre.keywords["memory_mb"] == 1024
        assert pre.keywords["cpu_time_sec"] == 30


# ---------------------------------------------------------------------------
# Task 6: run_in_sandbox 事前検査（fail-closed）
# ---------------------------------------------------------------------------

class TestRunInSandboxValidation:
    def test_reject_forbidden_module_cmd(self):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox([sys.executable, "-c", "import os"], timeout_sec=10)
        assert result.returncode == -1
        assert "Forbidden" in result.stderr
        assert result.exception_type is not None

    def test_reject_forbidden_cwd(self):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox([sys.executable, "-c", "print('x')"], cwd="/etc")
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_reject_forbidden_cwd_relative_path(self, monkeypatch):
        # 相対パスも絶対化してから照合する（GLM#3採用・cwd='etc' のすり抜け防止）
        from nexuscore.core.sandbox_executor import SandboxExecutor

        monkeypatch.chdir("/")
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox([sys.executable, "-c", "print('x')"], cwd="etc")
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_allow_project_cwd_runs(self, tmp_path):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, "-c", "print('ok')"], cwd=str(tmp_path), timeout_sec=15
        )
        assert result.returncode == 0
        assert "ok" in result.stdout

    def test_no_retry_on_security_error(self):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        # セキュリティ違反はリトライしない（time.sleep が呼ばれない）
        ex = SandboxExecutor(policy=_exec_policy())
        with patch("nexuscore.core.sandbox_executor.time.sleep") as mock_sleep:
            result = ex.run_in_sandbox([sys.executable, "-c", "import os"])
        assert result.returncode == -1
        mock_sleep.assert_not_called()

    def test_cwd_none_skips_path_check(self):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        # cwd 未指定時はパス検査をスキップして正常実行できる
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, "-c", "print('nocwd')"], timeout_sec=15
        )
        assert result.returncode == 0
        assert "nocwd" in result.stdout

    def test_module_level_function_rejects_too(self):
        # 簡易インターフェース run_in_sandbox() も同じ検査を通ること
        from nexuscore.core.sandbox_executor import run_in_sandbox as _run

        result = _run([sys.executable, "-c", "import subprocess"], timeout_sec=10)
        assert result.returncode == -1
        assert "Forbidden" in result.stderr


# ---------------------------------------------------------------------------
# self-inspect 欠落修正（2026-11-27・coverage 91.18%→残欠対応）
# ---------------------------------------------------------------------------

class TestCoverageGaps:
    def test_load_policy_unknown_top_level_key(self, tmp_path):
        # YAML の未知トップレベルキーは default[key] = value でマージされる
        custom = tmp_path / "p.yml"
        custom.write_text("custom_section:\n  foo: bar\n", encoding="utf-8")
        policy = load_sandbox_policy(str(custom))
        assert policy["custom_section"] == {"foo": "bar"}

    def test_load_policy_broken_yaml_returns_default(self, tmp_path):
        # YAML破損（ParserError）時はデフォルトへフォールバック（default は repo config 同期値・or2#2採用）
        broken = tmp_path / "broken.yml"
        broken.write_text("filesystem: [unclosed\n  - bad", encoding="utf-8")
        policy = load_sandbox_policy(str(broken))
        assert policy["filesystem"]["forbidden_paths"][0] == "/etc"
        assert "/home" not in policy["filesystem"]["forbidden_paths"]

    def test_load_policy_scanner_error_returns_default(self, tmp_path):
        # タブ混入（ScannerError）もフォールバックする（or2#2指摘・2026-11-27実測で伝播を確認→YAMLError捕捉へ修正）
        tab = tmp_path / "tab.yml"
        tab.write_text("filesystem:\n\t- tab_indented\n", encoding="utf-8")
        policy = load_sandbox_policy(str(tab))
        assert policy["filesystem"]["forbidden_paths"][0] == "/etc"

    def test_is_forbidden_path_non_dict_policy(self):
        # policy が dict でない場合は patterns 取得前に False（isinstance分岐）
        assert is_forbidden_path("/etc", None) is False
        assert is_forbidden_path("/etc", "not-a-dict") is False

    def test_load_policy_non_dict_value_replaces_default(self, tmp_path):
        # 既知キーでも value が非dictなら default[key] = value で置換される
        custom = tmp_path / "p.yml"
        custom.write_text("logging: simple-string\n", encoding="utf-8")
        policy = load_sandbox_policy(str(custom))
        assert policy["logging"] == "simple-string"

    def test_load_policy_non_dict_data_returns_default(self, tmp_path):
        # YAML トップレベルが非dict（配列等）ならデフォルトをそのまま返す
        custom = tmp_path / "p.yml"
        custom.write_text("- a\n- b\n", encoding="utf-8")
        policy = load_sandbox_policy(str(custom))
        assert policy["filesystem"]["forbidden_paths"][0] == "/etc"
        assert "/home" not in policy["filesystem"]["forbidden_paths"]

    def test_check_forbidden_modules_empty_list(self):
        # 空リスト指定でも既定集合との和集合で検知する（or2#2採用・安全側）
        with pytest.raises(SandboxSecurityError, match="os"):
            _check_forbidden_modules("import os", forbidden_modules=[])

    def test_run_in_sandbox_timeout_no_retry(self):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        policy = _exec_policy()
        policy["resource_limits"]["wall_time_seconds"] = 60
        ex = SandboxExecutor(policy=policy)
        import subprocess as sp

        with patch(
            "nexuscore.core.sandbox_executor.subprocess.run",
            side_effect=sp.TimeoutExpired(cmd="x", timeout=1),
        ):
            result = ex.run_in_sandbox(
                [sys.executable, "-c", "print('x')"], retry_on_errors=False
            )
        assert result.returncode == -1
        assert result.timed_out is True
        assert "Timeout after" in result.stderr

    def test_run_in_sandbox_retry_then_success(self):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        policy = _exec_policy()
        policy["retry_policy"] = {"max_retries": 2}
        ex = SandboxExecutor(policy=policy)

        calls = {"n": 0}

        def _flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("connection refused")
            return MagicMock(returncode=0, stdout="ok", stderr="")

        with patch("nexuscore.core.sandbox_executor.subprocess.run", side_effect=_flaky):
            result = ex.run_in_sandbox([sys.executable, "-c", "print('ok')"])
        assert result.returncode == 0
        assert calls["n"] == 2

    def test_run_in_sandbox_max_retries_exceeded(self):
        # 実測: 最終attemptはループ内のreturn（stderr=例外メッセージ）で出るため
        # "Max retries exceeded" の最終returnは到達不能（防御的残骸・self-inspect 2026-11-27実測）
        from nexuscore.core.sandbox_executor import SandboxExecutor

        policy = _exec_policy()
        policy["retry_policy"] = {"max_retries": 1}
        ex = SandboxExecutor(policy=policy)
        with patch(
            "nexuscore.core.sandbox_executor.subprocess.run",
            side_effect=OSError("connection refused"),
        ):
            result = ex.run_in_sandbox([sys.executable, "-c", "print('x')"])
        assert result.returncode == -1
        assert "connection refused" in result.stderr

    def test_classify_exception_default(self):
        from nexuscore.core.sandbox_executor import SandboxExceptionType, SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        result = ex._classify_exception(Exception("weird-unclassified-thing"))
        assert result == SandboxExceptionType.EXECUTION_ERROR

    def test_log_sandbox_error_import_error_silent(self):
        # logging_service の import 失敗でも例外を出さない（except ImportError: return）
        import builtins

        from nexuscore.core.sandbox_executor import SandboxExceptionType, SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "nexuscore.webapp.logging_service":
                raise ImportError("simulated")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            ex._log_sandbox_error(None, SandboxExceptionType.EXECUTION_ERROR, "msg")
        # 例外が出ないことだけが主張

    def test_executor_default_policy_loads_repo_config(self):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        # policy 未指定時: repo config が読まれ・/home 全面禁止が無いこと
        ex = SandboxExecutor()
        assert "/home" not in ex._filesystem_policy.get("forbidden_paths", [])
        assert "pathlib" in ex._forbidden_modules


# ---------------------------------------------------------------------------
# 段階2a Task 1: cmd内パス検査（3機一致CRITICAL対応）
# ---------------------------------------------------------------------------

class TestCmdPathValidation:
    def test_reject_absolute_etc_token(self):
        # cmd引数に /etc/passwd → 拒否
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, "-c", "print('x')", "/etc/passwd"], timeout_sec=10
        )
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_reject_embedded_path_in_shellish_element(self):
        # 単一要素に空白込みで "/etc/passwd" が埋まっていても第2トークンを拾う
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(["cat /etc/passwd"], timeout_sec=10)
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_reject_tilde_secrets_token(self):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        policy = _exec_policy()
        # ~ トークンは expanduser で絶対化されるため・policy 側も展開済みの絶対パスで照合される
        policy["filesystem"] = {
            "forbidden_paths": ["/etc", os.path.expanduser("~/.secrets.env")],
        }
        ex = SandboxExecutor(policy=policy)
        result = ex.run_in_sandbox(["cat", "~/.secrets.env"], timeout_sec=10)
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_reject_bare_dotenv_token_relative_to_cwd(self, tmp_path):
        # 裸の ".env" は cwd で絶対化して **/.env glob に一致させる
        from nexuscore.core.sandbox_executor import SandboxExecutor

        policy = _exec_policy()
        policy["filesystem"] = {"forbidden_paths": ["/etc", "**/.env"]}
        ex = SandboxExecutor(policy=policy)
        result = ex.run_in_sandbox(["cat", ".env"], cwd=str(tmp_path), timeout_sec=10)
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_night_cron_cmd_shape_passes(self, tmp_path):
        # phase_runner_mixin:528 と同一cmd形・projects配下のテストパスは拒否しない
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        test_file = tmp_path / "test_smoke_cron.py"
        test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        result = ex.run_in_sandbox(
            [sys.executable, "-m", "pytest", str(test_file), "-q"],
            cwd=str(tmp_path), timeout_sec=30,
        )
        assert result.returncode in (0, 1, 5)  # pytest rc・-1(SecurityError)ではない
        assert result.exception_type is None


# ---------------------------------------------------------------------------
# 段階2a Task 2: env継承サニタイズ（APIキー全見え対策）
# ---------------------------------------------------------------------------

class TestEnvSanitization:
    @staticmethod
    def _write_probe(tmp_path, body: str):
        # プローブはファイル経由で実行する（-c インラインだと os import が
        # forbidden_modules 検査に遮断されるため・cmd 文字列には os が出ない形にする）
        probe = tmp_path / "_probe_env.py"
        probe.write_text(body, encoding="utf-8")
        return probe

    def test_child_env_has_no_secret_keys(self, monkeypatch, tmp_path):
        # 子プロセスの os.environ に secret 系キーが1つも無いことを直接証明する
        from nexuscore.core.sandbox_executor import SandboxExecutor

        monkeypatch.setenv("FAKE_API_KEY", "x")
        monkeypatch.setenv("GITHUB_TOKEN", "y")
        probe = self._write_probe(
            tmp_path,
            "import os\n"
            "ks=sorted(k for k in os.environ if any(h in k.upper() for h in "
            "('API_KEY','APIKEY','TOKEN','SECRET','PASSWORD','PASSWD','PRIVATE_KEY','CREDENTIAL')))\n"
            "print('LEAKED=' + ','.join(ks))\n",
        )
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox([sys.executable, str(probe)], cwd=str(tmp_path), timeout_sec=15)
        assert result.returncode == 0
        assert result.stdout.strip() == "LEAKED="

    def test_explicit_env_also_sanitized(self, tmp_path):
        # env を明示指定した場合も secret キーは除去する（sandbox 不変条件）
        from nexuscore.core.sandbox_executor import SandboxExecutor

        probe = self._write_probe(
            tmp_path, "import os\nprint('HAS_KEY=' + str('MY_API_KEY' in os.environ))\n"
        )
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, str(probe)],
            cwd=str(tmp_path), env={"MY_API_KEY": "x", "PATH": "/usr/bin:/bin"}, timeout_sec=15,
        )
        assert result.returncode == 0
        assert "HAS_KEY=False" in result.stdout

    def test_pythonpath_survives_for_pytest(self, monkeypatch, tmp_path):
        # PYTHONPATH は pytest 子に必須（crontab が export PYTHONPATH=src している実測）
        from nexuscore.core.sandbox_executor import SandboxExecutor

        monkeypatch.setenv("PYTHONPATH", "/x/y")
        probe = self._write_probe(
            tmp_path, "import os\nprint('PP=' + str(os.environ.get('PYTHONPATH')))\n"
        )
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox([sys.executable, str(probe)], cwd=str(tmp_path), timeout_sec=15)
        assert result.returncode == 0
        assert "PP=/x/y" in result.stdout

    def test_build_env_injects_sandbox_child_marker(self):
        # sitecustomize 裏口ガード用フラグを子へ注入する
        from nexuscore.core.sandbox._config import build_sandbox_env

        env = build_sandbox_env(None, _exec_policy())
        assert env["NEXUS_SANDBOX_CHILD"] == "1"

    def test_child_skips_dotenv_even_with_absolute_pythonpath(self, monkeypatch, tmp_path):
        # sitecustomize 裏口の回帰テスト: 親が PYTHONPATH を絶対パス化しても
        # 子は .env を load_dotenv しない（NEXUS_SANDBOX_CHILD=1 で起動フックを停止・2026-11-28 実測）
        from nexuscore.core.sandbox_executor import SandboxExecutor

        repo_src = str(REPO_ROOT / "src")
        monkeypatch.setenv("PYTHONPATH", repo_src)
        probe = self._write_probe(
            tmp_path,
            "import os\n"
            "ks=sorted(k for k in os.environ if any(h in k.upper() for h in "
            "('API_KEY','APIKEY','TOKEN','SECRET','PASSWORD','PASSWD','PRIVATE_KEY','CREDENTIAL')))\n"
            "print('LEAKED=' + ','.join(ks))\n",
        )
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox([sys.executable, str(probe)], cwd=str(tmp_path), timeout_sec=15)
        assert result.returncode == 0
        assert result.stdout.strip() == "LEAKED="

    def test_redact_list_synced_between_yml_and_default(self):
        # 乖離解消の固定テスト: yml 読込結果の redact_env_vars は4キー集合と一致する
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor()
        keys = set(ex.policy.get("logging", {}).get("redact_env_vars", []))
        assert keys == {"OPENAI_API_KEY", "GITHUB_TOKEN", "GLM_API_KEY", "MINIMAX_API_KEY"}


# ---------------------------------------------------------------------------
# 段階2a Task 3: symlink辿り（realpath 照合）
# ---------------------------------------------------------------------------

class TestSymlinkTraversal:
    def test_symlink_to_forbidden_dir_detected(self, tmp_path):
        link = tmp_path / "evil"
        link.symlink_to("/etc")
        assert is_forbidden_path(str(link), {"forbidden_paths": ["/etc"]}) is True

    def test_symlink_to_secrets_file_detected(self, tmp_path):
        link = tmp_path / "s.env"
        link.symlink_to(os.path.expanduser("~/.secrets.env"))
        assert is_forbidden_path(str(link), {"forbidden_paths": FP}) is True

    def test_real_file_in_project_not_flagged(self, tmp_path):
        f = tmp_path / "normal.txt"
        f.write_text("x", encoding="utf-8")
        assert is_forbidden_path(str(f), {"forbidden_paths": FP}) is False

    def test_executor_rejects_cwd_symlink_to_etc(self, tmp_path):
        # abspath は symlink を解決しないため・realpath 照合で初めて拒否される
        from nexuscore.core.sandbox_executor import SandboxExecutor

        link = tmp_path / "evil"
        link.symlink_to("/etc")
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox([sys.executable, "-c", "print('x')"], cwd=str(link))
        assert result.returncode == -1
        assert "Forbidden" in result.stderr


# ---------------------------------------------------------------------------
# 段階2a Task 4: expanduser 動的生成（/home/yn4416 ハードコード排除）
# ---------------------------------------------------------------------------

class TestExpanduserPolicy:
    def test_repo_yml_has_no_hardcoded_home(self):
        text = POLICY_PATH.read_text(encoding="utf-8")
        assert "/home/yn4416" not in text

    def test_loaded_policy_expands_tilde(self):
        policy = load_sandbox_policy()
        fps = policy["filesystem"]["forbidden_paths"]
        assert os.path.expanduser("~/.ssh") in fps
        assert not any(p.startswith("~/") for p in fps)

    def test_default_policy_expands_tilde(self, monkeypatch):
        monkeypatch.setenv("NEXUSCORE_SANDBOX_POLICY", "/nonexistent/nope.yml")
        policy = load_sandbox_policy()
        assert os.path.expanduser("~/.ssh") in policy["filesystem"]["forbidden_paths"]


# ---------------------------------------------------------------------------
# 段階2a Task 5: setrlimit 失敗時 fail-closed（enforce_resource_limits）
# ---------------------------------------------------------------------------

class TestEnforceResourceLimits:
    def _policy_with(self, enforce: bool) -> dict:
        p = _exec_policy()
        p["resource_limits"] = {
            "cpu_time_seconds": 30, "wall_time_seconds": 60,
            "memory_mb": 1024, "enforce_resource_limits": enforce,
        }
        return p

    def test_setrlimit_failure_fails_closed(self):
        import nexuscore.core.sandbox._config as cfg

        def boom(*args, **kwargs):
            raise OSError("rlimit denied")

        with patch.object(cfg.resource, "setrlimit", boom):
            from nexuscore.core.sandbox_executor import SandboxExecutor

            ex = SandboxExecutor(policy=self._policy_with(enforce=True))
            result = ex.run_in_sandbox([sys.executable, "-c", "print('x')"], timeout_sec=15)
        assert result.returncode == -1
        assert result.stdout == ""

    def test_setrlimit_failure_warns_only_when_not_enforced(self):
        import nexuscore.core.sandbox._config as cfg

        def boom(*args, **kwargs):
            raise OSError("rlimit denied")

        with patch.object(cfg.resource, "setrlimit", boom):
            from nexuscore.core.sandbox_executor import SandboxExecutor

            ex = SandboxExecutor(policy=self._policy_with(enforce=False))
            result = ex.run_in_sandbox([sys.executable, "-c", "print('warned')"], timeout_sec=15)
        assert result.returncode == 0
        assert "warned" in result.stdout

    def test_policy_defaults_enforce_true(self):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy={})
        assert ex.enforce_resource_limits is True


# ---------------------------------------------------------------------------
# 段階2a Task 6: timeout リトライ不能構造の明文化（挙動固定・⑦）
# ---------------------------------------------------------------------------

class TestTimeoutNoRetry:
    def test_timeout_returns_immediately_without_retry(self):
        # timeout はリトライしない（⑦明文化・挙動は段階1から変更しない）
        from nexuscore.core.sandbox_executor import SandboxExceptionType, SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        with patch("nexuscore.core.sandbox_executor.time.sleep") as mock_sleep:
            result = ex.run_in_sandbox(
                [sys.executable, "-c", "import time; time.sleep(30)"], timeout_sec=1
            )
        assert result.timed_out is True
        assert result.returncode == -1
        assert result.exception_type == SandboxExceptionType.TIMEOUT
        mock_sleep.assert_not_called()


# ---------------------------------------------------------------------------
# MLR r1 採用修正の固定テスト（2026-11-30）
# ---------------------------------------------------------------------------

class TestMlrR1Fixes:
    def test_logging_non_dict_policy_does_not_crash(self):
        # GLM#2: policy logging が非dict（文字列置換経路）でも AttributeError で死なない
        from nexuscore.core.sandbox._config import build_sandbox_env

        env = build_sandbox_env(None, {"logging": "simple-string"})
        assert env["NEXUS_SANDBOX_CHILD"] == "1"

    def test_flag_joined_path_detected(self):
        # GLM#3: --report=/etc/passwd の = 以降も検査する
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, "-c", "print('x')", "--report=/etc/passwd"], timeout_sec=10
        )
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_pat_double_slash_normalized(self):
        # ernie#4: pat 側の '//etc'・'/etc/' 表記揺れでも一致する
        assert is_forbidden_path("/etc/passwd", {"forbidden_paths": ["//etc"]}) is True
        assert is_forbidden_path("/etc/passwd", {"forbidden_paths": ["/etc/"]}) is True


# ---------------------------------------------------------------------------
# 段階2b Task 1: 検査文字列正規化（二重空白/タブ入り import のすり抜け捕捉・glm r2#2）
# ---------------------------------------------------------------------------

class TestForbiddenModuleNormalization:
    def test_reject_double_space_import(self):
        # "import  os"（二重空白）は部分一致をすり抜ける（glm r2#2）→ 正規化で捕捉
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, "-c", "import  os"], timeout_sec=10
        )
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_reject_tab_import(self):
        # "import\tos"（タブ）もすり抜け → 正規化で捕捉
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, "-c", "import\tos"], timeout_sec=10
        )
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_reject_mixed_whitespace_from_import(self):
        # "from  os  import path" 形式（空白混在）も捕捉
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, "-c", "from  os  import path"], timeout_sec=10
        )
        assert result.returncode == -1
        assert "Forbidden" in result.stderr


# ---------------------------------------------------------------------------
# 段階2b Task 2: network系モジュール既定集合追加（③文字列検査層・MiniMax r2#4）
# ---------------------------------------------------------------------------

class TestNetworkModuleForbidden:
    def test_default_forbidden_set_includes_network_modules(self):
        # 既定集合にnetwork系が含まれる（③の文字列検査層・policyが空でも消せない和集合）
        from nexuscore.core.sandbox._config import _FORBIDDEN_MODULE_NAMES

        for mod in ("urllib", "http", "requests", "httpx", "ftplib", "smtplib"):
            assert mod in _FORBIDDEN_MODULE_NAMES, f"{mod} が既定集合に無い"

    def test_reject_import_requests(self):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, "-c", "import requests"], timeout_sec=10
        )
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_reject_import_urllib(self):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, "-c", "import urllib.request"], timeout_sec=10
        )
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_reject_import_smtplib(self):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, "-c", "import smtplib"], timeout_sec=10
        )
        assert result.returncode == -1
        assert "Forbidden" in result.stderr


# ---------------------------------------------------------------------------
# 段階2b Task 3: ③network遮断（unshare NEWUSER|NEWNET・2026-11-30実測済み手法）
# ---------------------------------------------------------------------------

_NET_PROBE_BLOCKED = (
    "import socket\n"
    "try:\n"
    "    socket.create_connection(('93.184.216.34', 80), timeout=3)\n"
    "    print('CONNECT_OK')\n"
    "except OSError as e:\n"
    "    print('CONNECT_NG', e.errno)\n"
)


class TestNetworkIsolation:
    def test_default_policy_has_network_off(self):
        from nexuscore.core.sandbox._config import load_sandbox_policy

        policy = load_sandbox_policy()
        assert policy["network"]["enabled"] is False
        assert policy["network"]["enforce"] is False

    def test_executor_reads_network_policy(self):
        from nexuscore.core.sandbox_executor import SandboxExecutor

        policy = _exec_policy()
        policy["network"] = {"enabled": True, "enforce": True}
        ex = SandboxExecutor(policy=policy)
        assert ex.network_enabled is True
        assert ex.network_enforce is True

    def test_network_isolation_enforce_raises_on_failure(self):
        # unshare 失敗時・enforce=True は例外（fail-closed）
        from unittest.mock import patch

        from nexuscore.core.sandbox import _config

        with patch.object(_config.os, "unshare", side_effect=OSError("boom")):
            with pytest.raises(OSError):
                _config._apply_network_isolation(enforce=True)

    def test_network_isolation_failopen_continues_on_failure(self):
        # unshare 失敗時・enforce=False は例外を握って続行（fail-open・既定）
        from unittest.mock import patch

        from nexuscore.core.sandbox import _config

        with patch.object(_config.os, "unshare", side_effect=OSError("boom")):
            _config._apply_network_isolation(enforce=False)  # 例外が出ないこと

    def test_network_enabled_blocks_external_connect(self):
        # ③本体: enabled=True で子の外部接続が遮断される（errno 101=Network unreachable
        # =「親のネット切れ」とは区別できる・2026-11-30 実測手法）
        if not hasattr(os, "unshare"):
            pytest.skip("os.unshare unavailable (non-Linux)")
        from nexuscore.core.sandbox_executor import SandboxExecutor

        with _sandbox_script(_NET_PROBE_BLOCKED) as script:
            policy = _exec_policy()
            policy["network"] = {"enabled": True, "enforce": False}
            ex = SandboxExecutor(policy=policy)
            result = ex.run_in_sandbox([sys.executable, str(script)], timeout_sec=30)
        assert "CONNECT_NG 101" in result.stdout, f"stdout={result.stdout!r}"

    def test_loopback_alive_when_network_enabled(self):
        # NEWNET 内でも loopback は生きる（ローカルテストサーバ互換）
        if not hasattr(os, "unshare"):
            pytest.skip("os.unshare unavailable (non-Linux)")
        from nexuscore.core.sandbox_executor import SandboxExecutor

        probe = (
            "import socket\n"
            "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "s.bind(('127.0.0.1', 0))\n"
            "s.close()\n"
            "print('BIND_OK')\n"
        )
        with _sandbox_script(probe) as script:
            policy = _exec_policy()
            policy["network"] = {"enabled": True, "enforce": False}
            ex = SandboxExecutor(policy=policy)
            result = ex.run_in_sandbox([sys.executable, str(script)], timeout_sec=30)
        assert "BIND_OK" in result.stdout, f"stdout={result.stdout!r}"

    def test_uid_preserved_with_network_enabled(self):
        # uid/gid map を元 uid に書くため子の uid 挙動は変わらない（2026-11-30 実測）
        if not hasattr(os, "unshare"):
            pytest.skip("os.unshare unavailable (non-Linux)")
        from nexuscore.core.sandbox_executor import SandboxExecutor

        probe = "import os\nprint('UID', os.getuid())\n"
        with _sandbox_script(probe) as script:
            policy = _exec_policy()
            policy["network"] = {"enabled": True, "enforce": False}
            ex = SandboxExecutor(policy=policy)
            result = ex.run_in_sandbox([sys.executable, str(script)], timeout_sec=30)
        assert f"UID {os.getuid()}" in result.stdout, f"stdout={result.stdout!r}"


# ---------------------------------------------------------------------------
# 段階2b Task 4: rlimit拡張（RLIMIT_FSIZE=disk_write_mb接続・RLIMIT_NPROC追加・ernie#3提案）
# ---------------------------------------------------------------------------

class TestRlimitExtension:
    def test_default_policy_has_nproc_limit(self):
        from nexuscore.core.sandbox._config import load_sandbox_policy

        policy = load_sandbox_policy()
        assert policy["resource_limits"].get("nproc_limit") is not None
        assert policy["resource_limits"].get("disk_write_mb") is not None

    def test_preexec_receives_disk_and_nproc(self):
        # partial に disk_write_mb・nproc_limit が束縛される
        from unittest.mock import MagicMock

        from nexuscore.core.sandbox_executor import SandboxExecutor

        mock_result = MagicMock()
        mock_result.stdout = "output"
        mock_result.stderr = ""
        mock_result.returncode = 0

        with patch("nexuscore.core.sandbox_executor.subprocess.run") as mock_run:
            mock_run.return_value = mock_result
            policy = _exec_policy()
            policy["resource_limits"] = {
                "cpu_time_seconds": 30,
                "memory_mb": 1024,
                "disk_write_mb": 100,
                "nproc_limit": 64,
            }
            ex = SandboxExecutor(policy=policy)
            ex.run_in_sandbox([sys.executable, "-c", "print('ok')"], timeout_sec=10)

        pre = mock_run.call_args.kwargs["preexec_fn"]
        assert pre.keywords["disk_write_mb"] == 100
        assert pre.keywords["nproc_limit"] == 64

    def test_fsize_limit_kills_oversize_write(self):
        # disk_write_mb=1 で 2MB 書込 → SIGXFSZ で子が死ぬ（rc=負値シグナル）
        if sys.platform != "linux":
            pytest.skip("RLIMIT_FSIZE requires Linux")
        from nexuscore.core.sandbox_executor import SandboxExecutor

        probe = (
            "import os\n"
            "with open('/tmp/nexuscore_fsize_probe.bin', 'wb') as f:\n"
            "    f.write(b'x' * (2 * 1024 * 1024))\n"
            "print('WRITE_OK')\n"
        )
        with _sandbox_script(probe) as script:
            policy = _exec_policy()
            policy["resource_limits"] = {"disk_write_mb": 1, "nproc_limit": 64}
            ex = SandboxExecutor(policy=policy)
            result = ex.run_in_sandbox([sys.executable, str(script)], timeout_sec=30)
        assert "WRITE_OK" not in result.stdout
        assert result.returncode != 0

    def test_nproc_limit_visible_in_child(self):
        # 子内で RLIMIT_NPROC が設定されていることを確認
        if sys.platform != "linux":
            pytest.skip("RLIMIT_NPROC requires Linux")
        from nexuscore.core.sandbox_executor import SandboxExecutor

        probe = (
            "import resource\n"
            "soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)\n"
            "print('NPROC', soft)\n"
        )
        with _sandbox_script(probe) as script:
            policy = _exec_policy()
            policy["resource_limits"] = {"disk_write_mb": 100, "nproc_limit": 64}
            ex = SandboxExecutor(policy=policy)
            result = ex.run_in_sandbox([sys.executable, str(script)], timeout_sec=30)
        assert "NPROC 64" in result.stdout, f"stdout={result.stdout!r}"


# ---------------------------------------------------------------------------
# 段階2b Task 5: allowlist接口（filesystem.mode・deny_by_default 未実装警告の接口）
# ---------------------------------------------------------------------------

class TestAllowlistInterface:
    def test_default_policy_mode_is_deny_list(self):
        from nexuscore.core.sandbox._config import load_sandbox_policy

        policy = load_sandbox_policy()
        assert policy["filesystem"]["mode"] == "deny_list"

    def test_deny_by_default_mode_warns_unimplemented(self, tmp_path, caplog):
        # filesystem.mode=deny_by_default は未実装→読み込み時に警告（将来接続の接口）
        import logging

        from nexuscore.core.sandbox._config import load_sandbox_policy

        yml = tmp_path / "sandbox_policy.yml"
        yml.write_text(
            "filesystem:\n"
            "  mode: deny_by_default\n"
            "  forbidden_paths:\n"
            "    - '/etc'\n",
            encoding="utf-8",
        )
        with caplog.at_level(logging.WARNING, logger="nexuscore.core.sandbox._config"):
            load_sandbox_policy(str(yml))
        assert any("deny_by_default" in r.message for r in caplog.records)

    def test_unknown_mode_does_not_crash(self, tmp_path):
        from nexuscore.core.sandbox._config import load_sandbox_policy

        yml = tmp_path / "sandbox_policy.yml"
        yml.write_text(
            "filesystem:\n"
            "  mode: some_future_mode\n"
            "  forbidden_paths:\n"
            "    - '/etc'\n",
            encoding="utf-8",
        )
        policy = load_sandbox_policy(str(yml))
        assert policy["filesystem"]["mode"] == "some_future_mode"


# ---------------------------------------------------------------------------
# 段階2b Task 6: timeout整理（retryable_errors廃止・乖離検知warning・単一情報源化）
# MLR 5機41指摘の確定（2026-12-01・B案明確支持ゼロ・A案+乖離検知で恒久対応）
# ---------------------------------------------------------------------------

class TestRetryPolicyAlignment:
    def test_default_policy_has_no_retryable_errors(self):
        from nexuscore.core.sandbox._config import load_sandbox_policy

        policy = load_sandbox_policy()
        assert "retryable_errors" not in policy["retry_policy"]

    def test_repo_yml_has_no_retryable_errors(self):
        from nexuscore.core.sandbox._config import load_sandbox_policy

        policy = load_sandbox_policy()
        assert "retryable_errors" not in policy["retry_policy"]

    def test_retryable_errors_triggers_drift_warning(self, tmp_path, caplog):
        # 乖離検知（glm#3採用）: policy に retryable_errors が書かれたら
        # 未接続デッドコード警告（policy=実装と乖離したら即検知の構造）
        import logging

        from nexuscore.core.sandbox._config import load_sandbox_policy

        yml = tmp_path / "sandbox_policy.yml"
        yml.write_text(
            "retry_policy:\n"
            "  max_retries: 1\n"
            "  retryable_errors:\n"
            "    - 'TimeoutError'\n",
            encoding="utf-8",
        )
        with caplog.at_level(logging.WARNING, logger="nexuscore.core.sandbox._config"):
            load_sandbox_policy(str(yml))
        assert any("retryable_errors" in r.message for r in caplog.records)
