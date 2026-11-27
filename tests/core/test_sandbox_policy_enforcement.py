"""sandbox_policy.yml 適用（A′案段階1）のテスト。

policy 値接続・forbidden_modules 呼び出し・forbidden_paths 検査の fail-closed 動作を検証する。
"""
from pathlib import Path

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
        # os はカスタムリスト外なので通る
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
