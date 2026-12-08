"""Check native personal Feishu setup on a fresh profile without Node or npm."""

import json
import os
import platform
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "backend" / "src")]


def main() -> None:
    with TemporaryDirectory(prefix="StaffDeck Feishu QA ") as temporary:
        if os.name == "nt":
            path = str(Path(os.environ["SystemRoot"]) / "System32")
        else:
            path = "/usr/bin:/bin:/usr/sbin:/sbin"
        os.environ.update(
            ULTRARAG_DATA_DIR=temporary,
            ULTRARAG_DOTENV=os.devnull,
            LARK_CLI_BINARY_PATH="",
            LARK_CLI_AUTO_INSTALL="true",
            LARK_CLI_ENABLED="true",
            PATH=path,
        )
        assert shutil.which("node") is None and shutil.which("npm") is None

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.agents import enterprise_router
        from app.db.models import User
        from app.lark_cli import background, provision, runner
        from app.security.auth import get_current_user

        tenant, user = "native-qa", "fresh-user"
        home = runner.user_home_dir(tenant, user)
        binary = provision.ensure_lark_cli()
        version = runner.run_lark_cli(binary, home, ["--version"], timeout_seconds=10)
        assert version.exit_code == 0 and provision.PINNED_VERSION in version.stdout, version.stderr
        print(f"{platform.system()} {platform.machine()}: native lark-cli {provision.PINNED_VERSION}", flush=True)

        application = FastAPI()
        application.include_router(enterprise_router)
        application.dependency_overrides[get_current_user] = lambda: User(
            id=user, tenant_id=tenant, username="qa-user", password_hash="fixture",
        )
        client = TestClient(application)

        def setup():
            response = client.post(
                "/api/enterprise/agents/personal-twin/feishu/setup", params={"tenant_id": tenant},
            )
            if response.status_code != 200:
                raise AssertionError(f"Feishu setup returned HTTP {response.status_code}: {response.json()}")
            return response.json()

        try:
            pending = setup()
            assert pending["status"] == "pending_user" and pending["verification_url"]
            host = urlsplit(pending["verification_url"]).hostname
            assert host and host.endswith((".feishu.cn", ".larksuite.com"))
            assert setup() == pending
            print(f"StaffDeck API received a live setup link from {host}; retry reused the same process.", flush=True)

            # Exercise the completion path without creating a real app or granting its permissions.
            config = home / ".lark-cli" / "config.json"
            config.parent.mkdir(exist_ok=True)
            config.write_text(json.dumps({"appId": "ci-fixture"}), encoding="utf-8")
            assert setup() == {"status": "configured"}
            assert not background._pidfile(home).exists()
            print("Simulated setup completion reaped the native process.", flush=True)
        finally:
            entry = background._REGISTRY.pop(str(home), None)
            if entry:
                background._terminate(entry)


if __name__ == "__main__":
    main()
