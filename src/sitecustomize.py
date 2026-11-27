# FILE: src/sitecustomize.py
import os
from pathlib import Path

# sandbox 子プロセスでは .env を読み込まない（env継承サニタイズの裏口対策・段階2a①）
# build_sandbox_env が子へ NEXUS_SANDBOX_CHILD=1 を注入する・通常の開発プロセスは従来どおり読む
if os.environ.get("NEXUS_SANDBOX_CHILD") != "1":
    try:
        from dotenv import load_dotenv

        proj_root = Path(__file__).resolve().parents[1]
        load_dotenv(dotenv_path=proj_root / ".env", override=False)
    except ImportError:
        pass
