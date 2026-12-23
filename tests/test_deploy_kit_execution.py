# SPDX-License-Identifier: Apache-2.0
"""Run the reusable kit steps against a file-backed Wrangler stub (#1018)."""

import hashlib
import json
import shutil
import subprocess
from functools import cache
from pathlib import Path

import pytest

from test_deploy_worker_workflow import (
    KIT_ENV,
    RESTORE,
    ROOT,
    STAGING_ENV,
    UPLOAD,
    _gh_if,
    render,
    step,
)

workflow_step = cache(step)
VERIFY = "Verify the gated kit"
DEPLOY = "Deploy the Worker"
PAGES = "Publish the site to Pages"
OLD = b"<p>previous private page</p>\r\n\n"
NEW = b"<p>replacement private page</p>"
REPO = "example/instance"
TOKEN = "dummy-only-for-tests"  # noqa: S105
KV = ["kv", "key"]
CONFIG = ["--config", "wrangler.deploy.toml"]
TARGET = ["--binding", "KIT", "--remote"]
LIST = [*KV, "list", *TARGET, "--prefix", "kit/v1", *CONFIG]
GET = [*KV, "get", "kit/v1", *TARGET, *CONFIG]
DELETE = [*KV, "delete", "kit/v1", *TARGET, *CONFIG]


def put(path: Path) -> list[str]:
    return [
        *KV,
        "put",
        "--binding",
        "KIT",
        "kit/v1",
        "--path",
        str(path),
        "--remote",
        *CONFIG,
    ]


# A failed upload can leave new bytes in KV if the response was lost.
STUB = """#!/usr/bin/python3
import json, os, sys
from pathlib import Path

root = Path(os.environ["FAKE_KV"])
key = root / "key"
args = sys.argv[1:]
with (root / "calls").open("a") as log:
    print(json.dumps(args), file=log)
assert os.environ["CLOUDFLARE_API_TOKEN"] == "dummy-only-for-tests"
assert os.environ["WRANGLER_SEND_METRICS"] == "false"
op = args[2] if args[0] == "kv" else args[0]
if op == "pages":
    assert args[1] == "deploy"
    assert (Path(args[2]) / "index.html").read_bytes() == b"public"
failure = os.environ.get("FAIL")
if op == failure:
    sys.exit(27)
if op == "list":
    keys = [{"name": "kit/v10"}]
    if key.exists():
        keys.append({"name": "kit/v1"})
    print(os.environ.get("LIST_OUTPUT", json.dumps(keys)))
elif op == "get":
    sys.stdout.buffer.write(key.read_bytes())
elif op == "put":
    source = Path(args[args.index("--path") + 1])
    key.write_bytes(source.read_bytes())
    if failure == "after-put":
        sys.exit(28)
elif op == "delete":
    key.unlink()
elif op not in ("deploy", "pages"):
    sys.exit(29)
"""


class Runner:
    def __init__(self, root: Path, config: bytes) -> None:
        self.root = root
        self.workspace = root / "github workspace"
        self.temp = root / "runner temp"
        self.temp.mkdir()
        worker = self.workspace / "engine/worker"
        worker.mkdir(parents=True)
        scripts = worker.parent / ".github/scripts"
        scripts.mkdir(parents=True)
        shutil.copy(ROOT / ".github/scripts/deploy-guard.py", scripts)
        self.config = worker / "wrangler.deploy.toml"
        self.config.write_bytes(config)
        site = self.workspace / "site-out"
        site.mkdir()
        (site / "index.html").write_bytes(b"public")
        self.page = self.workspace / "kit-in/kit.html"
        self.page.parent.mkdir()
        self.page.write_bytes(NEW)
        self.key = root / "key"
        self.state = self.temp / "kit-state"
        self.previous = self.temp / "kit-previous.html"
        tools = root / "bin"
        tools.mkdir()
        for name in ("jq", "python3", "rm", "cat", "sha256sum", "stat"):
            (tools / name).symlink_to(Path("/usr/bin") / name)
        stub = tools / "stub-wrangler"
        stub.write_text(STUB)
        stub.chmod(0o700)

    @property
    def calls(self) -> list[list[str]]:
        log = self.root / "calls"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def run(self, name: str, *, failed: bool = False, **extra: str) -> str:
        action = workflow_step(name)
        values = {
            **STAGING_ENV,
            **KIT_ENV,
            "CLOUDFLARE_API_TOKEN": TOKEN,
            "REPOSITORY": REPO,
            "RUN_ID": "42",
            "PAGES_PROJECT": "links-staging",
        }
        env = {
            "PATH": str(self.root / "bin"),
            "GITHUB_WORKSPACE": str(self.workspace),
            "RUNNER_TEMP": str(self.temp),
            "GITHUB_RUN_ID": "42",
            "GITHUB_RUN_ATTEMPT": "1",
            "FAKE_KV": str(self.root),
        }
        for key, value in action.get("env", {}).items():
            env[key] = values[key] if "${{" in value else value
        env.update(extra)
        # Only the literal pinned command is replaced. The suite guard still
        # rejects any other Wrangler invocation in the Bash command.
        script = action["run"]
        if name != VERIFY:
            prefix = "npx --no-install wrangler "
            assert prefix in script
            script = script.replace(prefix, '"$FAKE_KV/bin/stub-wrangler" ')
        result = subprocess.run(  # noqa: S603 - local workflow, local stub
            ["/bin/bash", "-e", "-c", script],
            cwd=self.workspace / action.get("working-directory", "."),
            env=env,
            timeout=10,
            capture_output=True,
            text=True,
            check=False,
        )
        output = result.stdout + result.stderr
        for private in (
            TOKEN,
            OLD.decode().strip(),
            NEW.decode(),
            KIT_ENV["KIT_KV_ID"],
        ):
            assert private not in output + str(self.calls)
        assert (result.returncode != 0) == failed, output
        if failed and name not in (DEPLOY, PAGES):
            assert "::error::" in output
        return output


@pytest.fixture(scope="module")
def rendered_config(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    worker = tmp_path_factory.mktemp("render")
    result = render(worker, {**STAGING_ENV, **KIT_ENV})
    assert result.returncode == 0, result.stdout + result.stderr
    return (worker / "wrangler.deploy.toml").read_bytes()


@pytest.fixture
def runner(tmp_path: Path, rendered_config: bytes) -> Runner:
    return Runner(tmp_path, rendered_config)


def test_success_keeps_the_new_page(runner: Runner) -> None:
    runner.key.write_bytes(OLD)
    runner.run(VERIFY)
    runner.run(UPLOAD)
    runner.run(DEPLOY)
    runner.run(PAGES)
    assert not _gh_if(workflow_step(RESTORE)["if"])
    assert runner.key.read_bytes() == NEW


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("failure", ["deploy", "after-put", "pages"])
def test_restore_after_failure(runner: Runner, existing: bool, failure: str) -> None:
    if existing:
        runner.key.write_bytes(OLD)
    (runner.page.parent / "other.json").write_text("{}")
    runner.run(VERIFY)
    upload_failed = failure == "after-put"
    runner.run(UPLOAD, failed=upload_failed, FAIL=failure)
    expected = [LIST, GET] if existing else [LIST]
    expected.append(put(runner.page))
    assert runner.calls == expected
    assert runner.key.read_bytes() == NEW
    assert runner.state.read_text().strip() == ("present" if existing else "absent")
    assert runner.state.stat().st_mode & 0o077 == 0
    if existing:
        assert runner.previous.read_bytes() == OLD
        assert runner.previous.stat().st_mode & 0o077 == 0
    else:
        assert not runner.previous.exists()
    if not upload_failed:
        runner.run(DEPLOY, failed=failure == "deploy", FAIL=failure)
        owner = hashlib.sha256(REPO.encode()).hexdigest()[:16]
        expected.append(
            [
                "deploy",
                *CONFIG,
                "--name",
                KIT_ENV["WORKER_NAME"],
                "--message",
                f"ra-owner={owner} run=42",
            ]
        )
    if failure == "pages":
        assert runner.calls == expected
        assert runner.key.read_bytes() == NEW
        runner.run(PAGES, failed=True, FAIL=failure)
        expected.append(
            [
                "pages",
                "deploy",
                "../../site-out",
                "--project-name",
                "links-staging",
                "--branch",
                "staging",
                "--commit-dirty=true",
            ]
        )
    assert _gh_if(
        workflow_step(RESTORE)["if"],
        job_failed=True,
        kit_outcome="failure" if upload_failed else "success",
    )
    runner.run(RESTORE)
    if existing:
        assert runner.calls == [*expected, put(runner.previous)]
        assert runner.key.read_bytes() == OLD
    else:
        assert runner.calls == [*expected, LIST, DELETE]
        assert not runner.key.exists()


@pytest.mark.parametrize(
    "bad",
    ["", "[", "{}", "null", "[{}]", '[{"name":1}]', "[] []", '[{"name":"other"}]'],
)
@pytest.mark.parametrize("name", [UPLOAD, RESTORE])
def test_bad_key_list_never_means_absent(runner: Runner, bad: str, name: str) -> None:
    if name == RESTORE:
        runner.run(UPLOAD)
    else:
        runner.key.write_bytes(OLD)
    before = runner.calls
    runner.run(name, failed=True, LIST_OUTPUT=bad)
    assert runner.calls == [*before, LIST]
    if name == UPLOAD:
        runner.run(RESTORE, failed=True)
        assert runner.calls == [LIST]
    assert runner.key.read_bytes() == (OLD if name == UPLOAD else NEW)


@pytest.mark.parametrize("failure", ["list", "get"])
def test_failed_snapshot_never_reuses_stale_state(runner: Runner, failure: str) -> None:
    runner.key.write_bytes(OLD)
    runner.state.write_text("absent\n")
    runner.previous.write_bytes(NEW)
    runner.run(UPLOAD, failed=True, FAIL=failure)
    assert not runner.state.exists()
    runner.run(RESTORE, failed=True)
    assert runner.calls == ([LIST, GET] if failure == "get" else [LIST])
    assert runner.key.read_bytes() == OLD


@pytest.mark.parametrize("failure", ["list", "delete", "put"])
def test_restore_failure_is_visible(runner: Runner, failure: str) -> None:
    if failure == "put":
        runner.key.write_bytes(OLD)
    runner.run(UPLOAD)
    before = runner.calls
    output = runner.run(RESTORE, failed=True, FAIL=failure)
    assert "page restored" not in output and "page removed" not in output
    attempted = {
        "put": [put(runner.previous)],
        "list": [LIST],
        "delete": [LIST, DELETE],
    }
    assert runner.calls == [*before, *attempted[failure]]
    assert runner.key.read_bytes() == NEW


@pytest.mark.parametrize(
    "kind", ["missing", "link", "directory", "parent-link", "hardlink", "empty"]
)
@pytest.mark.parametrize("name", [VERIFY, UPLOAD])
def test_artifact_is_confined(runner: Runner, kind: str, name: str) -> None:
    if kind == "parent-link":
        outside = runner.page.parent.rename(runner.root / "outside")
        runner.page.parent.symlink_to(outside)
    else:
        outside = runner.page.rename(runner.root / "outside")
        if kind == "directory":
            runner.page.mkdir()
        elif kind == "link":
            runner.page.symlink_to(outside)
        elif kind == "hardlink":
            runner.page.hardlink_to(outside)
        elif kind == "empty":
            runner.page.touch()
    runner.run(name, failed=True)
    assert runner.calls == []


@pytest.mark.parametrize("name", [UPLOAD, RESTORE])
def test_changed_binding_stops_before_kv(runner: Runner, name: str) -> None:
    if name == RESTORE:
        runner.run(UPLOAD)
    before = runner.calls
    config = runner.config.read_text()
    runner.config.write_text(config.replace(KIT_ENV["KIT_KV_ID"], "f" * 32))
    runner.run(name, failed=True)
    assert runner.calls == before


@pytest.mark.parametrize(
    "kind",
    ["missing", "link", "invalid-state", "empty", "changed", "config", "attempt"],
)
def test_broken_snapshot_never_replaces_the_page(runner: Runner, kind: str) -> None:
    runner.key.write_bytes(OLD)
    runner.run(UPLOAD)
    before = runner.calls
    extra = {}
    if kind == "attempt":
        extra["GITHUB_RUN_ATTEMPT"] = "2"
    elif kind == "config":
        runner.config.write_text(runner.config.read_text() + "\n# edited\n")
    elif kind == "changed":
        runner.previous.write_bytes(b"different")
    elif kind == "empty":
        runner.previous.write_bytes(b"")
    elif kind == "invalid-state":
        runner.state.write_text("unknown\n")
    else:
        outside = runner.previous.rename(runner.root / "outside")
        if kind == "link":
            runner.previous.symlink_to(outside)
    runner.run(RESTORE, failed=True, **extra)
    assert runner.calls == before
    assert runner.key.read_bytes() == NEW


def test_failed_upload_without_a_write_needs_no_deletion(runner: Runner) -> None:
    runner.run(UPLOAD, failed=True, FAIL="put")
    runner.run(RESTORE)
    assert runner.calls == [LIST, put(runner.page), LIST]
    assert not runner.key.exists()


@pytest.mark.parametrize("name", [UPLOAD, RESTORE])
@pytest.mark.parametrize(
    "change",
    [
        {"ENVIRONMENT": "production"},
        {"KIT_KV_NAMESPACE_ID": "d" * 32},
        {"PRODUCTION_KIT_KV_ID": ""},
        {"PRODUCTION_KIT_KV_ID": KIT_ENV["KIT_KV_ID"]},
        {"PUB_KV_ID": ""},
        {"PUB_KV_ID": KIT_ENV["KIT_KV_ID"]},
        {"PUB_KV_INPUT": KIT_ENV["KIT_KV_ID"]},
        {"LIVE_KV_ID": KIT_ENV["KIT_KV_ID"]},
        {"CLOUDFLARE_ACCOUNT_ID": "a" * 32},
        {"WORKER_NAME": KIT_ENV["PRODUCTION_WORKER_NAME"]},
    ],
)
def test_target_drift_stops_before_kv(
    runner: Runner, name: str, change: dict[str, str]
) -> None:
    if name == RESTORE:
        runner.run(UPLOAD)
    before = runner.calls
    runner.run(name, failed=True, **change)
    assert runner.calls == before


@pytest.mark.parametrize(
    "public", [KIT_ENV["KIT_KV_ID"], "e" * 32, KIT_ENV["PUB_KV_ID"]]
)
def test_rendered_public_binding(runner: Runner, public: str) -> None:
    with runner.config.open("a") as config:
        config.write(f'\n[[kv_namespaces]]\nbinding = "PUB"\nid = "{public}"\n')
    matches = public == KIT_ENV["PUB_KV_ID"]
    runner.run(UPLOAD, failed=not matches, PUB_KV_INPUT=KIT_ENV["PUB_KV_ID"])
    assert runner.calls == ([LIST, put(runner.page)] if matches else [])


def test_production_requires_staging_before_kv(runner: Runner) -> None:
    production = KIT_ENV["PRODUCTION_KIT_KV_ID"]
    runner.config.write_text(
        runner.config.read_text().replace(KIT_ENV["KIT_KV_ID"], production)
    )
    runner.run(
        UPLOAD,
        failed=True,
        ENVIRONMENT="production",
        DOPPLER_CONFIG="prd",
        WORKER_NAME=KIT_ENV["PRODUCTION_WORKER_NAME"],
        KIT_KV_ID=production,
        KIT_KV_NAMESPACE_ID=production,
        STAGING_KIT_KV_ID="",
    )
    assert runner.calls == []
