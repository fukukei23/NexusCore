# Sandbox 段階2a Implementation Plan（承認済み7項目）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 承認済み sandbox隔離段階2a（②cmd内パス検査・①env継承サニタイズ・④symlink辿り・⑥expanduser・⑧setrlimit fail-closed・⑨デッドブランチ掃除・⑦timeout明文化）を TDD で実装し、夜間cron正規実行を壊さないことを検証する。

**Architecture:** `_config.py` に `cmd_path_candidates()`（パス候補抽出）と `build_sandbox_env()`（secret 除去）を新設し、`is_forbidden_path` に realpath 照合を追加、`load_sandbox_policy` に expanduser 正規化を追加、`_apply_resource_limits` に enforce 引数を追加。`sandbox_executor.py` は `_validate_before_run` に cmd パス検査を追加・`_execute_once` で `build_sandbox_env` を通す・policy の `enforce_resource_limits` を partial で渡す・到達不能コードを削除する。yml と default の `redact_env_vars` 乖離も統合する。

**Tech Stack:** Python 3 / pytest / PyYAML / fnmatch / realpath / resource(rlimit)

**前提の実測（2026-11-27〜28 調査済み）:**
- 既存呼び出し元は env を渡さない（`test_runner.py:58-63`・`phase_runner_mixin.py:528/609` 実測）→ env サニタイズは env=None 経路のみで既存フローに影響しない
- crontab 23:43 は `source ~/.secrets.env`（全キーを親に読込）→ 現状、全キーが sandbox 子に漏出している=①の実害裏付け
- `redact_env_vars` 乖離実測: yml=`[OPENAI_API_KEY, GITHUB_TOKEN]` / default=`[GLM_API_KEY, MINIMAX_API_KEY, GITHUB_TOKEN]`
- ベースライン: sandbox関連4ファイル `80 passed, 3 skipped, 2 xpassed`（EXIT=0・2026-11-28 07:2x 実測）
- 夜間cron: 毎日23:43・直近runは45秒で完走（2026-11-27 23:43実測・abort=limits は既存 soft_token_limit 機構・9-11初出18回/54run・sandbox無関係）
- 並行作業分の未コミット（`docs/harness_題庫.md`・`artifacts/coverage_ui_kernel/`・`src/nexuscore/webapp/models.py`・`tests/harness/artifacts/`・`tests/llm/logs/`・`artifacts/harness/`）は触らない・commit は特定ファイル指定のみ

**スコープ（ふくけい承認済み 2026-11-28 07:2x「全部承認・案Bで」）:**
- ✅ 含む: 上記7項目・TDD・redact同期・フルスイート退行確認
- ❌ 含まない（段階2b・バックログ残置承認済み）: network遮断（③）・AST解析等検査迂回の本格対応（⑤）

---

### Task 0: ベースライン（実施済み・記録のみ）

- [x] **Step 0.1: sandbox関連テスト実行**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src .venv/bin/python -m pytest tests/core/test_sandbox_policy_enforcement.py tests/nexuscore/core/test_sandbox_executor.py tests/core/test_sandbox_executor_comprehensive.py tests/core/test_sandbox_executor.py -q`
Expected: `80 passed, 3 skipped, 2 xpassed`（EXIT=0・2026-11-28 07:24 実測済み）

### Task 1: ②cmd内パス検査（TDD・最優先）

**Files:**
- Modify: `src/nexuscore/core/sandbox/_config.py`（`cmd_path_candidates` 新設）
- Modify: `src/nexuscore/core/sandbox_executor.py`（`_validate_before_run` に検査追加）
- Test: `tests/core/test_sandbox_policy_enforcement.py`（追記）

- [ ] **Step 1.1: テスト追記（Task 1分）**

`tests/core/test_sandbox_policy_enforcement.py` 末尾に追記:

```python
# ---------------------------------------------------------------------------
# 段階2a Task 1: cmd内パス検査（3機一致CRITICAL対応）
# ---------------------------------------------------------------------------

class TestCmdPathValidation:
    def test_reject_absolute_etc_token(self):
        # cmd引数に /etc/passwd → 拒否
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, "-c", "print('x')", "/etc/passwd"], timeout_sec=10
        )
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_reject_embedded_path_in_shellish_element(self):
        # 単一要素に空白込みで "/etc/passwd" が埋まっていても第2トークンを拾う
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(["cat /etc/passwd"], timeout_sec=10)
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_reject_tilde_secrets_token(self):
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(["cat", "~/.secrets.env"], timeout_sec=10)
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_reject_bare_dotenv_token_relative_to_cwd(self, tmp_path):
        # 裸の ".env" は cwd で絶対化して **/.env glob に一致させる
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(["cat", ".env"], cwd=str(tmp_path), timeout_sec=10)
        assert result.returncode == -1
        assert "Forbidden" in result.stderr

    def test_night_cron_cmd_shape_passes(self, tmp_path):
        # phase_runner_mixin:528 と同一cmd形・projects配下のテストパスは拒否しない
        ex = SandboxExecutor(policy=_exec_policy())
        test_file = tmp_path / "test_smoke_cron.py"
        test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        result = ex.run_in_sandbox(
            [sys.executable, "-m", "pytest", str(test_file), "-q"],
            cwd=str(tmp_path), timeout_sec=30,
        )
        assert result.returncode in (0, 1, 5)  # pytest rc・-1(SecurityError)ではない
        assert result.exception_type is None
```

- [ ] **Step 1.2: テスト実行して失敗を確認**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src .venv/bin/python -m pytest tests/core/test_sandbox_policy_enforcement.py::TestCmdPathValidation -v`
Expected: FAIL — `test_reject_absolute_etc_token`（検査未実装で /etc/passwd トークンが拒否されず rc が -1 にならない）

- [ ] **Step 1.3: `_config.py` に `cmd_path_candidates` を実装**

import 節に `import re` を追加し、`is_forbidden_path` の直前に追記:

```python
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
```

- [ ] **Step 1.4: `sandbox_executor.py` の `_validate_before_run` に検査を追加**

import 節（`_config` からの import に `cmd_path_candidates` を追加）:

```python
from nexuscore.core.sandbox._config import (
    _apply_resource_limits,
    _check_forbidden_modules,
    cmd_path_candidates,
    is_forbidden_path,
    load_sandbox_policy,
)
```

`_validate_before_run` を以下に置換:

```python
    def _validate_before_run(self, cmd: list[str], cwd: str | Path | None) -> None:
        """実行前のポリシー検査（forbidden_modules・cwd/cmd内 forbidden_paths）。fail-closed。

        cmd は全体を結合して文字列検査する（python -c のインラインコードを捕捉）。
        cmd の各トークンはパス候補として forbidden_paths 照合する（段階2a・cmd内パス検査）。
        cwd は絶対パスへ正規化してから照合する（相対パスの '/etc' すり抜け防止・GLM#3 指摘）。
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
```

- [ ] **Step 1.5: テスト実行して通過を確認**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src .venv/bin/python -m pytest tests/core/test_sandbox_policy_enforcement.py -v`
Expected: 段階1分+新規5件すべて PASS（FAILゼロ）

- [ ] **Step 1.6: Commit**

```bash
cd ~/projects/NexusCore && git add src/nexuscore/core/sandbox/_config.py src/nexuscore/core/sandbox_executor.py tests/core/test_sandbox_policy_enforcement.py && git commit -m "feat(sandbox): cmd内パス検査 fail-closed（段階2a・MLR 3機一致CRITICAL対応）"
```

### Task 2: ①env継承サニタイズ（TDD・redact同期込み）

**Files:**
- Modify: `src/nexuscore/core/sandbox/_config.py`（`build_sandbox_env` 新設・default の redact 同期）
- Modify: `src/nexuscore/core/sandbox_executor.py`（`_execute_once` でフィルタ通し）
- Modify: `config/sandbox_policy.yml`（redact_env_vars を default と同期）
- Test: `tests/core/test_sandbox_policy_enforcement.py`（追記）

- [ ] **Step 2.1: テスト追記（Task 2分）**

```python
# ---------------------------------------------------------------------------
# 段階2a Task 2: env継承サニタイズ（APIキー全見え対策）
# ---------------------------------------------------------------------------

class TestEnvSanitization:
    def test_child_env_has_no_secret_keys(self, monkeypatch):
        # 子プロセスの os.environ に secret 系キーが1つも無いことを直接証明する
        monkeypatch.setenv("FAKE_API_KEY", "x")
        monkeypatch.setenv("GITHUB_TOKEN", "y")
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, "-c",
             "import os; ks=sorted(k for k in os.environ if any(h in k.upper() for h in "
             "('API_KEY','APIKEY','TOKEN','SECRET','PASSWORD','PASSWD','PRIVATE_KEY','CREDENTIAL'))); "
             "print('LEAKED=' + ','.join(ks))"],
            timeout_sec=15,
        )
        assert result.returncode == 0
        assert result.stdout.strip() == "LEAKED="

    def test_explicit_env_also_sanitized(self):
        # env を明示指定した場合も secret キーは除去する（sandbox 不変条件）
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, "-c", "import os; print('HAS_KEY=' + str('MY_API_KEY' in os.environ))"],
            env={"MY_API_KEY": "x", "PATH": "/usr/bin:/bin"}, timeout_sec=15,
        )
        assert result.returncode == 0
        assert "HAS_KEY=False" in result.stdout

    def test_pythonpath_survives_for_pytest(self, monkeypatch):
        # PYTHONPATH は pytest 子に必須（crontab が export PYTHONPATH=src している実測）
        monkeypatch.setenv("PYTHONPATH", "/x/y")
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox(
            [sys.executable, "-c", "import os; print('PP=' + str(os.environ.get('PYTHONPATH')))"],
            timeout_sec=15,
        )
        assert result.returncode == 0
        assert "PP=/x/y" in result.stdout

    def test_redact_list_synced_between_yml_and_default(self):
        # 乖離解消の固定テスト: yml 読込結果の redact_env_vars は4キー集合と一致する
        ex = SandboxExecutor()
        keys = set(ex.policy.get("logging", {}).get("redact_env_vars", []))
        assert keys == {"OPENAI_API_KEY", "GITHUB_TOKEN", "GLM_API_KEY", "MINIMAX_API_KEY"}
```

- [ ] **Step 2.2: テスト実行して失敗を確認**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src .venv/bin/python -m pytest tests/core/test_sandbox_policy_enforcement.py::TestEnvSanitization -v`
Expected: FAIL — `test_child_env_has_no_secret_keys`（現状 env=None で全継承され FAKE_API_KEY が子に見える）

- [ ] **Step 2.3: `_config.py` に `build_sandbox_env` を実装**

import 節の後・`_FORBIDDEN_MODULE_NAMES` の直後に定数を追加:

```python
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
```

`load_sandbox_policy` の前に関数を追記:

```python
def build_sandbox_env(env: dict | None, policy: dict[str, Any]) -> dict:
    """子プロセスへ渡す環境変数を組み立てる（①env継承サニタイズ）。

    env=None の場合は親プロセスの環境をコピーした上で secret 系キーを除去する。
    env を明示指定した場合も同様に除去する（sandbox 不変条件: 子に secret を渡さない）。
    除去対象: logging.redact_env_vars の明示リスト + キー名に secret 系ヒント語を
    含むもの（部分一致・キー名のみ判定し値は一切ログに出さない）。
    """
    source = dict(os.environ) if env is None else dict(env)
    redact_raw = policy.get("logging", {}).get("redact_env_vars", []) or []
    redact_upper = {str(k).upper() for k in redact_raw}
    filtered: dict[str, str] = {}
    removed: list[str] = []
    for key, value in source.items():
        upper = str(key).upper()
        if upper in redact_upper or any(h in upper for h in _SECRET_ENV_HINTS):
            removed.append(str(key))
            continue
        filtered[str(key)] = value
    if removed:
        logger.debug(f"Sanitized {len(removed)} env var(s) out of sandbox child: {sorted(removed)}")
    return filtered
```

default の `logging.redact_env_vars` を4キーに同期（乖離解消）:

```python
        "logging": {
            "level": "INFO",
            # yml と同値へ同期（redact 乖離解消・2026-11-28）
            "redact_env_vars": ["OPENAI_API_KEY", "GITHUB_TOKEN", "GLM_API_KEY", "MINIMAX_API_KEY"],
        },
```

- [ ] **Step 2.4: `sandbox_executor.py` の `_execute_once` でフィルタを通す**

import 節に `build_sandbox_env` を追加し・`_execute_once` 内の subprocess.run 呼出を置換:

```python
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout_sec,
                cwd=cwd, env=build_sandbox_env(env, self.policy), preexec_fn=preexec_fn,
            )
```

- [ ] **Step 2.5: `config/sandbox_policy.yml` の redact_env_vars を同期**

`logging:` セクションを以下に置換:

```yaml
logging:
  level: "INFO"
  redact_env_vars:
    # build_sandbox_env で実際に除去する明示リスト+secret系キー名パターン照合（段階2a・①）
    # default 側と同値を維持する（乖離防止・or2#2 同型事故の再発防止）
    - "OPENAI_API_KEY"
    - "GITHUB_TOKEN"
    - "GLM_API_KEY"
    - "MINIMAX_API_KEY"
```

- [ ] **Step 2.6: テスト実行して通過を確認**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src .venv/bin/python -m pytest tests/core/test_sandbox_policy_enforcement.py -q`
Expected: 全 PASS（FAILゼロ）

- [ ] **Step 2.7: Commit**

```bash
cd ~/projects/NexusCore && git add src/nexuscore/core/sandbox/_config.py src/nexuscore/core/sandbox_executor.py config/sandbox_policy.yml tests/core/test_sandbox_policy_enforcement.py && git commit -m "feat(sandbox): env継承サニタイズ fail-closed（段階2a・secret系キー除去+redact同期）"
```

### Task 3: ④symlink辿り（TDD）

**Files:**
- Modify: `src/nexuscore/core/sandbox/_config.py`（`is_forbidden_path` に realpath 照合追加）
- Test: `tests/core/test_sandbox_policy_enforcement.py`（追記）

- [ ] **Step 3.1: テスト追記（Task 3分）**

```python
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
        link = tmp_path / "evil"
        link.symlink_to("/etc")
        ex = SandboxExecutor(policy=_exec_policy())
        result = ex.run_in_sandbox([sys.executable, "-c", "print('x')"], cwd=str(link))
        assert result.returncode == -1
        assert "Forbidden" in result.stderr
```

（テストファイルの import 節に `import os` が無ければ追加）

- [ ] **Step 3.2: テスト実行して失敗を確認**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src .venv/bin/python -m pytest tests/core/test_sandbox_policy_enforcement.py::TestSymlinkTraversal -v`
Expected: FAIL — `test_symlink_to_forbidden_dir_detected`（normpath では symlink の実体 /etc が見えない）

- [ ] **Step 3.3: `is_forbidden_path` に realpath 照合を追加**

関数を以下に置換（normpath 照合は既存どおり維持+realpath を追加照合）:

```python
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
        pat = str(pat)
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
```

- [ ] **Step 3.4: テスト実行して通過を確認**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src .venv/bin/python -m pytest tests/core/test_sandbox_policy_enforcement.py -q`
Expected: 全 PASS（FAILゼロ）

- [ ] **Step 3.5: Commit**

```bash
cd ~/projects/NexusCore && git add src/nexuscore/core/sandbox/_config.py tests/core/test_sandbox_policy_enforcement.py && git commit -m "feat(sandbox): forbidden_paths に realpath 照合追加（段階2a・symlink辿り対応）"
```

### Task 4: ⑥expanduser動的生成（TDD）

**Files:**
- Modify: `src/nexuscore/core/sandbox/_config.py`（`load_sandbox_policy` に expanduser 正規化）
- Modify: `config/sandbox_policy.yml`（/home/yn4416/* → ~/ 形式）
- Test: `tests/core/test_sandbox_policy_enforcement.py`（追記）

- [ ] **Step 4.1: テスト追記（Task 4分）**

```python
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
```

- [ ] **Step 4.2: テスト実行して失敗を確認**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src .venv/bin/python -m pytest tests/core/test_sandbox_policy_enforcement.py::TestExpanduserPolicy -v`
Expected: FAIL — `test_repo_yml_has_no_hardcoded_home`（yml に /home/yn4416 が16箇所ハードコードされている）

- [ ] **Step 4.3: `config/sandbox_policy.yml` の forbidden_paths を ~/ 形式へ**

`forbidden_paths:` リストを以下に置換:

```yaml
  forbidden_paths:
    - "/etc"
    - "/var"
    - "/boot"
    - "/proc"
    - "/sys"
    - "/dev"
    - "~/.ssh"                # 段階2a・⑥: expanduser で動的解決（ハードコード排除）
    - "~/.gnupg"
    - "~/.aws"
    - "~/.azure"
    - "~/.kube"
    - "~/.config"
    - "~/.env"
    - "~/.secrets.env"
    - "**/.env"
    - "**/.git"
```

- [ ] **Step 4.4: `_config.py` の default も ~/ 形式へ+load で expanduser**

default の `forbidden_paths` を yml と同値の ~/ 形式に置換し・`load_sandbox_policy` のマージ処理後に正規化を追加:

```python
        "filesystem": {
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
```

マージ for ループの直後（`return default` の直前）に追記:

```python
        # ~/ 形式の forbidden_paths を環境ごとのホームに展開（⑥expanduser・段階2a）
        # glob パターン（**/.env 等）は expanduser しても変化しないため一括適用で安全
        fs = default.get("filesystem")
        if isinstance(fs, dict) and isinstance(fs.get("forbidden_paths"), list):
            fs["forbidden_paths"] = [os.path.expanduser(str(p)) for p in fs["forbidden_paths"]]
```

- [ ] **Step 4.5: テスト実行して通過を確認**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src .venv/bin/python -m pytest tests/core/test_sandbox_policy_enforcement.py -q`
Expected: 全 PASS（FAILゼロ）

- [ ] **Step 4.6: Commit**

```bash
cd ~/projects/NexusCore && git add src/nexuscore/core/sandbox/_config.py config/sandbox_policy.yml tests/core/test_sandbox_policy_enforcement.py && git commit -m "feat(sandbox): forbidden_paths を ~/ 形式へ移行+load時 expanduser（段階2a・⑥）"
```

### Task 5: ⑧setrlimit失敗時 fail-closed（TDD）

**Files:**
- Modify: `src/nexuscore/core/sandbox/_config.py`（`_apply_resource_limits` に enforce 引数・default にフラグ追加）
- Modify: `src/nexuscore/core/sandbox_executor.py`（policy フラグ保持+partial へ渡す）
- Modify: `config/sandbox_policy.yml`（enforce_resource_limits 追加）
- Test: `tests/core/test_policy_enforcement.py`（追記）

- [ ] **Step 5.1: テスト追記（Task 5分）**

```python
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
            ex = SandboxExecutor(policy=self._policy_with(enforce=True))
            result = ex.run_in_sandbox([sys.executable, "-c", "print('x')"], timeout_sec=15)
        assert result.returncode == -1
        assert result.stdout == ""

    def test_setrlimit_failure_warns_only_when_not_enforced(self):
        import nexuscore.core.sandbox._config as cfg

        def boom(*args, **kwargs):
            raise OSError("rlimit denied")

        with patch.object(cfg.resource, "setrlimit", boom):
            ex = SandboxExecutor(policy=self._policy_with(enforce=False))
            result = ex.run_in_sandbox([sys.executable, "-c", "print('warned')"], timeout_sec=15)
        assert result.returncode == 0
        assert "warned" in result.stdout

    def test_policy_defaults_enforce_true(self):
        ex = SandboxExecutor(policy={})
        assert ex.enforce_resource_limits is True
```

- [ ] **Step 5.2: テスト実行して失敗を確認**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src .venv/bin/python -m pytest tests/core/test_sandbox_policy_enforcement.py::TestEnforceResourceLimits -v`
Expected: FAIL — `AttributeError: 'SandboxExecutor' object has no attribute 'enforce_resource_limits'`

- [ ] **Step 5.3: `_apply_resource_limits` に enforce 引数を追加**

`_config.py` の関数を以下に置換:

```python
def _apply_resource_limits(
    memory_mb: int | None = None, cpu_time_sec: int | None = None, enforce: bool = False
) -> None:
    """サンドボックス実行時のリソース制限を適用する（POSIXのみ）。

    policy 値を引数で受け取り・未指定時は環境変数/既定値にフォールバックする。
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

        logger.debug(
            f"Applied resource limits: memory={effective_memory_mb}MB, cpu_time={effective_cpu_sec}s"
        )
    except (OSError, ValueError) as e:
        if enforce:
            raise
        logger.warning(f"Failed to apply resource limits: {e}")
```

default の `resource_limits` に `"enforce_resource_limits": True,` を1行追加。

- [ ] **Step 5.4: `sandbox_executor.py` でフラグを保持+partial に渡す**

`__init__` の `self._forbidden_modules = ...` の後に追記:

```python
        self.enforce_resource_limits = bool(
            resource_limits.get("enforce_resource_limits", True)
        )
```

`_execute_once` の partial に enforce を追加:

```python
                preexec_fn = functools.partial(
                    _apply_resource_limits,
                    memory_mb=self.memory_mb,
                    cpu_time_sec=self.cpu_time_sec,
                    enforce=self.enforce_resource_limits,
                )
```

`config/sandbox_policy.yml` の `resource_limits:` に1行追加:

```yaml
  enforce_resource_limits: true # setrlimit 失敗時に例外で実行を止める（⑧fail-closed・段階2a）
```

- [ ] **Step 5.5: テスト実行して通過を確認**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src .venv/bin/python -m pytest tests/core/test_sandbox_policy_enforcement.py -q`
Expected: 全 PASS（FAILゼロ）

- [ ] **Step 5.6: Commit**

```bash
cd ~/projects/NexusCore && git add src/nexuscore/core/sandbox/_config.py src/nexuscore/core/sandbox_executor.py config/sandbox_policy.yml tests/core/test_sandbox_policy_enforcement.py && git commit -m "feat(sandbox): setrlimit 失敗時 fail-closed（enforce_resource_limits・段階2a・⑧）"
```

### Task 6: ⑨デッドブランチ掃除+⑦timeout明文化（挙動変更なし）

**Files:**
- Modify: `src/nexuscore/core/sandbox_executor.py`
- Test: `tests/core/test_sandbox_policy_enforcement.py`（挙動固定テスト1件追記）

- [ ] **Step 6.1: 挙動固定テスト追記**

```python
# ---------------------------------------------------------------------------
# 段階2a Task 6: timeout リトライ不能構造の明文化（挙動固定・⑦）
# ---------------------------------------------------------------------------

class TestTimeoutNoRetry:
    def test_timeout_returns_immediately_without_retry(self):
        # timeout はリトライしない（⑦明文化・挙動は段階1から変更しない）
        ex = SandboxExecutor(policy=_exec_policy())
        with patch("nexuscore.core.sandbox_executor.time.sleep") as mock_sleep:
            result = ex.run_in_sandbox(
                [sys.executable, "-c", "import time; time.sleep(30)"], timeout_sec=1
            )
        assert result.timed_out is True
        assert result.returncode == -1
        assert result.exception_type == SandboxExceptionType.TIMEOUT
        mock_sleep.assert_not_called()
```

（import 節に `from nexuscore.core.sandbox_executor import SandboxExceptionType` が無ければ追加）

- [ ] **Step 6.2: テスト実行して通過を確認（現行挙動の固定）**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src .venv/bin/python -m pytest tests/core/test_sandbox_policy_enforcement.py::TestTimeoutNoRetry -v`
Expected: PASS（現行挙動が既にこのとおり・掃除後に壊れないことを担保）

- [ ] **Step 6.3: TimeoutExpired ハンドラの二重 return を統合**

`run_in_sandbox` の `except subprocess.TimeoutExpired` ブロックを以下に置換:

```python
            except subprocess.TimeoutExpired:
                # timeout はリトライしない（即 return・⑦明文化・段階1からの挙動変更なし）
                # policy retryable_errors は現状未接続（timeout リトライの接続は段階2b候補）
                exception_type = SandboxExceptionType.TIMEOUT
                self._log_sandbox_error(
                    None, exception_type, "Sandbox timed out", {"cmd": cmd, "timeout": timeout}
                )
                return SandboxResult(
                    stdout="", stderr=f"Timeout after {timeout} seconds",
                    returncode=-1, timed_out=True, exception_type=exception_type,
                )
```

- [ ] **Step 6.4: 到達不能コードの削除**

1. `run_in_sandbox` 末尾の到達不能 return を削除（for ループ内の全分岐が return/continue するため到達しない）:

```python
        # 削除対象（到達不能）:
        # return SandboxResult(
        #     stdout="", stderr=f"Max retries exceeded: {last_exception}",
        #     returncode=-1, exception_type=SandboxExceptionType.EXECUTION_ERROR,
        # )
```

削除に伴い `last_exception: Exception | None = None`（冒頭）と各 `last_exception = e` 代入も未使用になるため削除する。

2. `_classify_exception` の到達不能 TIMEOUT 分岐を削除（直前の network キーワード集合に "timeout" が含まれるため到達しない）:

```python
        if any(keyword in error_msg for keyword in ["connection", "network", "timeout", "dns"]):
            return SandboxExceptionType.NETWORK_ERROR

        return SandboxExceptionType.EXECUTION_ERROR
```

- [ ] **Step 6.5: sandboxテスト全体で退行ゼロを確認**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src .venv/bin/python -m pytest tests/core/test_sandbox_policy_enforcement.py tests/nexuscore/core/test_sandbox_executor.py tests/core/test_sandbox_executor_comprehensive.py tests/core/test_sandbox_executor.py -q`
Expected: 全 PASS（80+新規 passed・FAIL ゼロ）

- [ ] **Step 6.6: Commit**

```bash
cd ~/projects/NexusCore && git add src/nexuscore/core/sandbox_executor.py tests/core/test_sandbox_policy_enforcement.py && git commit -m "refactor(sandbox): デッドブランチ削除+timeout即return明文化（段階2a・⑨⑦・挙動変更なし）"
```

### Task 7: yml整合確認・フルスイート・ruff・本番経路スモーク・変更履歴

**Files:**
- Modify: `docs/変更履歴.md`

- [ ] **Step 7.1: YAML 構文+値の最終確認**

Run: `cd ~/projects/NexusCore && .venv/bin/python -c "import yaml; d=yaml.safe_load(open('config/sandbox_policy.yml')); print(d['filesystem']['forbidden_paths']); print(d['resource_limits']['enforce_resource_limits']); print(d['logging']['redact_env_vars'])"`
Expected: `~/.ssh` 等の ~/ 形式リスト・`True`・4キーリスト

- [ ] **Step 7.2: フルスイート実行（退行確認）**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src timeout 600 .venv/bin/python -m pytest tests/ -q 2>&1 | tail -5; echo "EXIT=$?"`
Expected: 退行なし（ベースライン 6 failed と同一の失敗集合・新規失敗ゼロ）

- [ ] **Step 7.3: ruff 実行**

Run: `cd ~/projects/NexusCore && .venv/bin/ruff check src/nexuscore/core/sandbox/ src/nexuscore/core/sandbox_executor.py tests/core/test_sandbox_policy_enforcement.py`
Expected: `All checks passed`

- [ ] **Step 7.4: 本番経路スモーク（env遮断の直接証明込み）**

Run: `cd ~/projects/NexusCore && PYTHONPATH=src .venv/bin/python -c "
import os, pathlib, sys, tempfile
os.environ['SMOKE_API_KEY'] = 'dummy'
os.environ['PYTHONPATH'] = os.environ.get('PYTHONPATH', '')
from nexuscore.core.sandbox_executor import SandboxExecutor
ex = SandboxExecutor()
with tempfile.TemporaryDirectory() as td:
    tdir = pathlib.Path(td)
    probe = tdir / '_probe_env.py'
    probe.write_text(
        'import os,sys\nks=sorted(k for k in os.environ if any(h in k.upper() for h in (\"API_KEY\",\"TOKEN\",\"SECRET\",\"PASSWORD\",\"CREDENTIAL\")))\n'
        'print(\"CHILD_SECRETS=\" + \",\".join(ks))\n'
        'print(\"CHILD_HAS_PYTHONPATH=\" + str(\"PYTHONPATH\" in os.environ))\n',
        encoding='utf-8',
    )
    r = ex.run_in_sandbox([sys.executable, str(probe)], cwd=str(tdir), timeout_sec=30)
    print('rc=', r.returncode, 'timed_out=', r.timed_out)
    print(r.stdout.strip())
    r2 = ex.run_in_sandbox([sys.executable, '-c', \"print('x')\", '/etc/passwd'], timeout_sec=10)
    print('etc_arg_rc=', r2.returncode)
"; echo "EXIT=$?"`
Expected: `rc= 0`・`CHILD_SECRETS=`（空=SandboxExecutor経由でもsecret遮断）・`CHILD_HAS_PYTHONPATH=True`・`etc_arg_rc= -1`（cmd内パス検査が本番policyで機能）

- [ ] **Step 7.5: 変更履歴追記**

`docs/変更履歴.md` の Unreleased に追記:

```markdown
### Security - 2026-11-28

- **sandbox隔離段階2a（承認済み7項目）** — 段階1（2026-11-27）に続く MLR 5機29指摘の採用分実装。
  - cmd内パス検査: cmd トークンをパス候補として forbidden_paths 照合（`cat /etc/passwd` 等の引数内パスを拒否・MLR 3機一致CRITICAL）
  - env継承サニタイズ: 子プロセスへ渡す環境変数から secret 系キー（`*_API_KEY`・`*_TOKEN`・`*_SECRET`・`*_PASSWORD` 等のキー名パターン+redact_env_vars 明示リスト）を除去（従来は親の全環境変数が子に丸見え）
  - symlink辿り: forbidden_paths 照合に realpath 追加（symlink 経由の forbidden 到達を拒否）
  - forbidden_paths を ~/ 形式へ移行し load 時に expanduser（/home/yn4416 ハードコード排除）
  - `enforce_resource_limits: true` 新設: setrlimit 失敗時に例外で実行停止（従来は警告のみで続行）
  - デッドブランチ削除（到達不能 return・`_classify_exception` の TIMEOUT 分岐）+timeout 即 return の明文化（挙動変更なし）
  - `redact_env_vars` の yml/default 乖離を統合（or2#2 同型事故の再発防止）
```

- [ ] **Step 7.6: Commit**

```bash
cd ~/projects/NexusCore && git add docs/変更履歴.md docs/superpowers/plans/2026-11-28-sandbox-stage2a.md && git commit -m "docs: sandbox隔離段階2aの変更履歴追記+実装plan"
```

---

## Self-Review 結果

1. **Spec 網羅**: 承認済み7項目 → Task 1（②cmd内パス検査）・Task 2（①env+redact同期）・Task 3（④symlink）・Task 4（⑥expanduser）・Task 5（⑧setrlimit enforce）・Task 6（⑨デッドブランチ+⑦timeout明文化）・Task 7（検証+記録）で対応。段階2b（③⑤）はスコープ外明記
2. **プレースホルダ**: 全ステップに完全なコード・コマンド・期待結果を記載（TBD/TODOなし）
3. **型整合**: `cmd_path_candidates(cmd, base_dir)` と Task 1 の呼出・`build_sandbox_env(env, policy)` と Task 2 の呼出・`_apply_resource_limits(..., enforce=)` と Task 5 の partial・`enforce_resource_limits` 属性名を Task 5 テストと __init__ で統一
4. **既知の限界（正直な申告）**: `$VAR/path` 形式・`-p/etc` 形式のトークン結合は未検出（cmd_path_candidates のdocstringに明記）・envサニタイズはキー名パターン照合のため知られていないキー名のsecretは名前がヒント語を含む場合のみ捕捉・timeout の retryable_errors 接続は段階2b候補のまま
