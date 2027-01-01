from __future__ import annotations

import asyncio
import http.server
import os
import shlex
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tests.utilities.paths import REPO_ROOT
from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


BOOTSTRAP = REPO_ROOT / "scripts" / "cloud_bootstrap.sh"
VERIFY = REPO_ROOT / "scripts" / "cloud_verify.sh"

CLOUD_ENV = {
    "BENCHBOX_EPHEMERAL_CLONE": "1",
    "BENCHBOX_GIT_NAME": "Joe Harris",
    "BENCHBOX_GIT_EMAIL": "joeharris76@gmail.com",
}


def _run(script: Path, *args: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    skip_without_posix_shell()
    command = " ".join(shlex.quote(part) for part in ["sh", script.as_posix(), *args])
    return run_posix_shell(command, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", check=False)


def _clone(tmp_path: Path) -> Path:
    repo = tmp_path / "clone"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Seed", "-c", "user.email=seed@example.com"]
        + ["commit", "-q", "--allow-empty", "-m", "seed"],
        check=True,
    )
    return repo


def _env(**overrides: str | None) -> dict[str, str]:
    env = {**os.environ, **CLOUD_ENV}
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def _local_identity(repo: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "config", "--local", "--get-regexp", r"^user\."],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout


def test_bootstrap_refuses_without_ephemeral_declaration(tmp_path: Path) -> None:
    repo = _clone(tmp_path)

    result = _run(BOOTSTRAP, cwd=repo, env=_env(BENCHBOX_EPHEMERAL_CLONE=None))

    assert result.returncode == 1
    assert "BENCHBOX_EPHEMERAL_CLONE=1 is not set" in result.stderr
    assert _local_identity(repo) == ""


def test_bootstrap_refuses_a_clone_with_linked_worktrees(tmp_path: Path) -> None:
    repo = _clone(tmp_path)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(tmp_path / "linked")], check=True)

    result = _run(BOOTSTRAP, cwd=repo, env=_env())

    assert result.returncode == 1
    assert "2 registered worktrees" in result.stderr
    assert _local_identity(repo) == ""


@pytest.mark.parametrize("missing", ["BENCHBOX_GIT_NAME", "BENCHBOX_GIT_EMAIL"])
def test_bootstrap_refuses_without_a_human_author(tmp_path: Path, missing: str) -> None:
    repo = _clone(tmp_path)

    result = _run(BOOTSTRAP, cwd=repo, env=_env(**{missing: None}))

    assert result.returncode == 1
    assert "BENCHBOX_GIT_NAME and BENCHBOX_GIT_EMAIL" in result.stderr
    assert _local_identity(repo) == ""


def _path_with_node(tmp_path: Path, version: str) -> str:
    bin_dir = tmp_path / "node-bin"
    bin_dir.mkdir()
    for name, body in {"node": f"echo {version}\n", "uv": "exit 0\n"}.items():
        stub = bin_dir / name
        stub.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        stub.chmod(0o755)
    return f"{bin_dir}{os.pathsep}{os.environ['PATH']}"


@pytest.mark.parametrize("version", ["v22.22.0", "v22.22.1", "v23.11.0", "v24.14.0", "v25.9.0"])
def test_bootstrap_refuses_a_node_too_old_for_the_markdownlint_hook(tmp_path: Path, version: str) -> None:
    repo = _clone(tmp_path)

    result = _run(BOOTSTRAP, cwd=repo, env=_env(PATH=_path_with_node(tmp_path, version)))

    assert result.returncode == 1
    assert f"node {version[1:]} cannot install the markdownlint hook" in result.stderr
    assert _local_identity(repo) == ""


@pytest.mark.parametrize("version", ["v22.22.2", "v22.23.0", "v24.15.0", "v26.0.0"])
def test_bootstrap_accepts_a_node_the_markdownlint_hook_supports(tmp_path: Path, version: str) -> None:
    repo = _clone(tmp_path)

    result = _run(BOOTSTRAP, cwd=repo, env=_env(PATH=_path_with_node(tmp_path, version)))

    assert "cannot install the markdownlint hook" not in result.stderr


def _shallow_feature_clone(tmp_path: Path, *, publish_develop: bool = True) -> tuple[Path, str]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "develop", str(seed)], check=True)
    for message in ("first", "second", "third"):
        subprocess.run(
            ["git", "-C", str(seed), "-c", "user.name=Seed", "-c", "user.email=seed@example.com"]
            + ["commit", "-q", "--allow-empty", "-m", message],
            check=True,
        )
    first = _git(seed, "rev-parse", "HEAD~2")
    subprocess.run(["git", "-C", str(seed), "remote", "add", "origin", str(origin)], check=True)
    if publish_develop:
        subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "develop"], check=True)
    subprocess.run(
        ["git", "-C", str(seed), "-c", "user.name=Seed", "-c", "user.email=seed@example.com"]
        + ["commit", "-q", "--allow-empty", "-m", "feature work beyond develop"],
        check=True,
    )
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "HEAD:refs/heads/feat/change"], check=True)
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", "--single-branch", "--branch", "feat/change"]
        + [f"file://{origin.as_posix()}", str(clone)],
        check=True,
    )
    return clone, first


def _bootstrap_tools(tmp_path: Path) -> str:
    bin_dir = tmp_path / "bootstrap-bin"
    bin_dir.mkdir()
    for name, body in {"node": "echo v24.15.0\n", "uv": "exit 0\n", "make": "exit 0\n"}.items():
        stub = bin_dir / name
        stub.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        stub.chmod(0o755)
    return f"{bin_dir}{os.pathsep}{os.environ['PATH']}"


def _marker(repo: Path) -> str:
    return (Path(_git(repo, "rev-parse", "--absolute-git-dir")) / "benchbox-cloud-bootstrap").read_text(
        encoding="utf-8"
    )


def test_bootstrap_fetches_the_full_history_of_a_shallow_clone(tmp_path: Path) -> None:
    repo, first = _shallow_feature_clone(tmp_path)

    result = _run(BOOTSTRAP, cwd=repo, env=_env(PATH=_bootstrap_tools(tmp_path)))

    assert result.returncode == 0, result.stderr
    assert _git(repo, "rev-parse", "--is-shallow-repository") == "false"
    assert _git(repo, "cat-file", "-t", first) == "commit"
    assert "history=full" in _marker(repo)


def test_bootstrap_warns_and_continues_when_the_full_history_cannot_be_fetched(tmp_path: Path) -> None:
    repo, _ = _shallow_feature_clone(tmp_path, publish_develop=False)

    result = _run(BOOTSTRAP, cwd=repo, env=_env(PATH=_bootstrap_tools(tmp_path)))

    assert result.returncode == 0, result.stderr
    assert "the full history could not be fetched" in result.stderr
    assert "history=shallow" in _marker(repo)


def test_verify_rejects_an_unknown_level(tmp_path: Path) -> None:
    repo = _clone(tmp_path)

    result = _run(VERIFY, "everything", cwd=repo, env=_env())

    assert result.returncode == 2
    assert "LEVEL must be static or tests" in result.stderr


def _clone_with_origin(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    repo = _clone(tmp_path)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "HEAD:refs/heads/develop"], check=True)
    return repo


def _stub_tools(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    make_log = tmp_path / "make.log"
    stubs = {
        "make": f"printf '%s\\n' \"$*\" >>{shlex.quote(make_log.as_posix())}\n",
        "uv": (
            '[ "$1" = run ] && shift\n'
            '[ "$1" = -- ] && shift\n'
            f'[ "$1" = python ] && shift && exec {shlex.quote(sys.executable)} "$@"\n'
            'exec "$@"\n'
        ),
    }
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        stub.chmod(0o755)
    return bin_dir, make_log


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def test_verify_passes_the_merge_base_as_a_full_commit_sha(tmp_path: Path) -> None:
    repo = _clone_with_origin(tmp_path)
    bin_dir, make_log = _stub_tools(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    _git(
        repo,
        "-c",
        "user.name=Seed",
        "-c",
        "user.email=seed@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "ahead",
    )
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/develop")
    _git(repo, "reset", "-q", "--hard", base)
    env = _env(
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", CLOUD_VERIFY_LOG_DIR=str(tmp_path / "logs"), BASE_REF=None
    )

    result = _run(VERIFY, "static", cwd=repo, env=env)

    assert result.returncode == 0, result.stderr
    calls = make_log.read_text(encoding="utf-8").splitlines()
    assert f"comment-policy-check BASE_REF={base}" in calls
    assert f"duplicate-check-delta BASE_REF={base}" in calls


@pytest.mark.parametrize("status", [0, 17])
def test_verify_filters_both_streams_without_losing_step_results(tmp_path: Path, status: int) -> None:
    repo = _clone_with_origin(tmp_path)
    bin_dir, _ = _stub_tools(tmp_path)
    log_dir = tmp_path / "logs"
    (bin_dir / "make").write_text(
        '#!/bin/sh\nprintf "%s\\n" "$TS_AUTHKEY" "$REVIEW_CLOUD_GATEWAY_TOKEN" "$TYPESAFE_API_KEY"\n'
        'echo "Authorization: Bearer fake-bearer-value" >&2\n'
        'printf "access_token=%s %s\\n" "Bearer" "secondary-bearer-value" >&2\n'
        'echo "password=$MULTIWORD_PASSWORD" >&2\n'
        'printf "%s\\n" "$PGPASSWORD" "$JSON_CREDENTIALS" >&2\n'
        'echo "connect postgres://demo:userinfo-value@127.0.0.1/db" >&2\n'
        'echo "[$SHORT_SECRET] token=$SHORT_SECRET" >&2\n'
        'echo "FAILED tests/test_demo.py::test_failure1[false-1]" >&2\n'
        'echo "FAILED tests/test_demo.py::TestGetAccessToken::test_url[https://example.test/-false]" >&2\n'
        'echo "child_umask=$(umask)" >&2\n'
        'echo "parallelism=false retries=1" >&2\n'
        'echo "1 failed, 2 passed" >&2\n'
        f"exit {status}\n",
        encoding="utf-8",
    )
    env = _env(
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        CLOUD_VERIFY_LOG_DIR=str(log_dir),
        BASE_REF=None,
        TS_AUTHKEY="z!9+",
        SHORT_SECRET="fail",
        REQUIRE_AUTH="false",
        AUTH_KEY="1",
        PGPASSWORD="database-value",
        MULTIWORD_PASSWORD="fictional two-word passphrase",
        JSON_CREDENTIALS='{"host":"https://example.test","key":"synthetic-json-private-value"}',
        TOKENIZERS_PARALLELISM="false",
        AUTH_RETRIES="1",
        REVIEW_CLOUD_GATEWAY_TOKEN="first-part\nsecond-part",
        TYPESAFE_API_KEY="fake.api+key",
    )
    result = subprocess.run(
        ["sh", "-c", 'umask 022; exec sh "$@"', "sh", str(VERIFY), "static"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == int(status != 0)
    assert f"typecheck\t{status}\t" in result.stdout
    filtered = (log_dir / "typecheck.log").read_text(encoding="utf-8")
    assert "FAILED tests/test_demo.py::test_failure1[false-1]" in filtered
    assert "FAILED tests/test_demo.py::TestGetAccessToken::test_url[https://example.test/-false]" in filtered
    assert "child_umask=0022" in filtered
    assert (log_dir / "typecheck.log").stat().st_mode & 0o777 == 0o600
    assert "parallelism=false retries=1" in filtered
    assert "1 failed, 2 passed" in filtered
    assert "[<redacted>] <redacted>" in filtered
    output = result.stdout + result.stderr + "".join(p.read_text(encoding="utf-8") for p in log_dir.iterdir())
    for value in (
        "z!9+",
        "first-part",
        "second-part",
        "fake.api+key",
        "fake-bearer-value",
        "secondary-bearer-value",
        "two-word passphrase",
        "database-value",
        "synthetic-json-private-value",
        "userinfo-value",
    ):
        assert value not in output


def test_verify_does_not_run_an_unlogged_step(tmp_path: Path) -> None:
    repo = _clone_with_origin(tmp_path)
    bin_dir, make_log = _stub_tools(tmp_path)
    log_dir = tmp_path / "logs"
    (log_dir / "typecheck.log").mkdir(parents=True)
    env = _env(PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", CLOUD_VERIFY_LOG_DIR=str(log_dir), BASE_REF=None)
    result = _run(VERIFY, "static", cwd=repo, env=env)
    assert result.returncode == 1
    assert "typecheck" not in make_log.read_text(encoding="utf-8")


def test_verify_refuses_a_base_ref_that_is_not_a_commit(tmp_path: Path) -> None:
    repo = _clone_with_origin(tmp_path)
    bin_dir, make_log = _stub_tools(tmp_path)
    env = _env(
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        CLOUD_VERIFY_LOG_DIR=str(tmp_path / "logs"),
        BASE_REF="origin/no-such-branch",
    )

    result = _run(VERIFY, "static", cwd=repo, env=env)

    assert result.returncode == 1
    assert "cannot find a merge base between BASE_REF origin/no-such-branch" in result.stderr
    assert not make_log.exists()


GATEWAY = REPO_ROOT / "scripts" / "cloud_gateway.sh"
POLICY_FILE = ".github/review.yml"

FAKE_KEY = "tskey-auth-FAKEKEY0000"
FAKE_TOKEN = "fake-cloud-token-0000"
FAKE_URL = "https://gateway-fake.example.invalid:4000"
FAKE_OMP = "#!/bin/sh\necho omp/1.2.3\n"
FAKE_OMP_URL = "https://downloads.example.invalid/omp"

STUB_TAILSCALED = """#!{python}
import os, sys, time
sock = [a.split("=", 1)[1] for a in sys.argv if a.startswith("--socket=")][0]
with open(os.environ["STUB_DIR"] + "/tailscaled.log", "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
if os.environ.get("STUB_DAEMON_LOG"):
    sys.stdout.write(os.environ["STUB_DAEMON_LOG"])
    sys.exit(1)
open(sock, "w").close()
time.sleep(600)
"""

STUB_TAILSCALE = """#!/bin/sh
printf '%s\\n' "$*" >>"$STUB_DIR/tailscale.log"
case " $* " in
  *" status "*)
    if [ -f "$STUB_DIR/joined" ]; then echo '{"BackendState": "Running"}'; else echo '{"BackendState": "NeedsLogin"}'; fi
    ;;
  *" up "*)
    for arg in "$@"; do
      case "$arg" in --auth-key=file:*) keyfile=${arg#--auth-key=file:} ;; esac
    done
    [ "$(cat "$keyfile")" = "$FAKE_KEY" ] && echo key-ok >>"$STUB_DIR/tailscale.log"
    [ "${STUB_JOIN_FAILS:-0}" = 1 ] && exit 1
    touch "$STUB_DIR/joined"
    ;;
esac
"""

STUB_CURL = """#!/bin/sh
printf '%s\\n' "$*" >>"$STUB_DIR/curl.log"
out=""
url=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out=$2; shift ;;
    -K) cat >/dev/null; shift ;;
    http*) url=$1 ;;
  esac
  shift
done
case "$url" in
  */healthz) printf '%s' "${STUB_HEALTH:-200}" ;;
  */v1/models) printf '%s' "${STUB_MODELS:-200}" ;;
  *) printf '%s' "$STUB_OMP_CONTENT" >"$out" ;;
esac
"""

STUB_UNAME = """#!/bin/sh
case "$1" in -m) echo x86_64 ;; *) echo Linux ;; esac
"""

STUB_THESEUS = """#!{python}
import hashlib
import os
import platform
import sys
import urllib.request
from pathlib import Path

import yaml

stub_dir = Path(os.environ["STUB_DIR"])
(stub_dir / "theseus.env").write_text("\\n".join(f"{{k}}={{v}}" for k, v in os.environ.items()), encoding="utf-8")
args = sys.argv[1:]
if args[:1] != ["install-omp"]:
    sys.exit(2)
pin = yaml.safe_load(Path(args[args.index("--policy") + 1]).read_text(encoding="utf-8"))["omp"]
systems = {{"darwin": "darwin", "linux": "linux"}}
machines = {{"arm64": "arm64", "aarch64": "arm64", "x86_64": "x64", "amd64": "x64"}}
target = f"{{systems.get(platform.system().lower())}}-{{machines.get(platform.machine().lower())}}"
build = pin["builds"].get(target)
if build is None:
    print(f"no omp build is pinned for {{target}}", file=sys.stderr)
    sys.exit(1)
destination = Path(os.environ["THESEUS_OMP_CACHE"]) / pin["version"] / target / "omp"
if destination.is_file() and hashlib.sha256(destination.read_bytes()).hexdigest() == build["sha256"]:
    print(destination)
    sys.exit(0)
mirror = os.environ["THESEUS_OMP_DOWNLOAD_MIRROR"]
data = urllib.request.urlopen(mirror + "/omp").read()
if hashlib.sha256(data).hexdigest() != build["sha256"]:
    print("the downloaded omp does not match the pinned sha256", file=sys.stderr)
    sys.exit(1)
destination.parent.mkdir(parents=True, exist_ok=True)
destination.write_bytes(data)
destination.chmod(0o755)
print(destination)
"""

STUB_BOOTSTRAP = (
    "import os\nimport sys\n\n\ndef main(argv):\n    print(os.environ['FAKE_THESEUS'])\n    return 0\n\n\n"
    "if __name__ == '__main__':\n    raise SystemExit(main(sys.argv[1:]))\n"
)

STUB_MAKE = "#!/bin/sh\nexit 0\n"
STUB_NODE = "#!/bin/sh\necho v24.15.0\n"
STUB_UV = """#!/bin/sh
env >"$STUB_DIR/uv.env"
case " $* " in *" --no-project "*) ;; *) exit 0 ;; esac
while [ $# -gt 0 ] && [ "$1" != -- ]; do shift; done
[ $# -gt 0 ] || exit 0
shift
[ "$1" = python ] && shift
exec {python} "$@"
"""


def _current_platform() -> str:
    import platform

    systems = {"darwin": "darwin", "linux": "linux"}
    machines = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x64", "amd64": "x64"}
    system = systems.get(platform.system().lower(), platform.system().lower())
    machine = machines.get(platform.machine().lower(), platform.machine().lower())
    return f"{system}-{machine}"


def _policy_text(url: str = FAKE_OMP_URL, content: str = FAKE_OMP) -> str:
    if not (REPO_ROOT / "scripts" / "theseus_cli.py").exists():
        pytest.skip("Theseus launcher is not in this checkout (release tree)")
    import hashlib

    import yaml

    digest = hashlib.sha256(content.encode()).hexdigest()
    pin = {"version": "1.2.3", "builds": {_current_platform(): {"url": url, "sha256": digest}}}
    return yaml.safe_dump({"omp": pin})


def _git_in(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Seed", "-c", "user.email=seed@example.com", *args], check=True
    )


def _gateway_clone(tmp_path: Path, *, develop_policy: str | None = None, branch_policy: str | None = None) -> Path:
    if not (REPO_ROOT / "scripts" / "theseus_cli.py").exists():
        pytest.skip("Theseus launcher is not in this checkout (release tree)")
    repo = _clone(tmp_path)
    policy = repo / POLICY_FILE
    policy.parent.mkdir(parents=True)
    policy.write_text(_policy_text() if develop_policy is None else develop_policy, encoding="utf-8")
    launcher = repo / "scripts" / "theseus_cli.py"
    launcher.parent.mkdir(parents=True)
    launcher.write_text((REPO_ROOT / "scripts" / "theseus_cli.py").read_text(encoding="utf-8"), encoding="utf-8")
    first_stage = repo / "_project" / "scripts" / "theseus_bootstrap.py"
    first_stage.parent.mkdir(parents=True)
    first_stage.write_text(STUB_BOOTSTRAP, encoding="utf-8")
    _git_in(repo, "add", POLICY_FILE, "scripts/theseus_cli.py", "_project/scripts/theseus_bootstrap.py")
    _git_in(repo, "commit", "-q", "-m", "policy")
    origin = tmp_path / "gateway-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    _git_in(repo, "remote", "add", "origin", str(origin))
    _git_in(repo, "push", "-q", "origin", "HEAD:refs/heads/develop")
    _git_in(repo, "fetch", "-q", "origin", "develop")
    if branch_policy is not None:
        policy.write_text(branch_policy, encoding="utf-8")
        _git_in(repo, "commit", "-q", "-am", "branch policy")
    return repo


def _gateway_stubs(tmp_path: Path) -> tuple[str, Path]:
    stub_dir = tmp_path / "stubs"
    bin_dir = stub_dir / "bin"
    bin_dir.mkdir(parents=True)
    bodies = {
        "tailscaled": STUB_TAILSCALED.format(python=sys.executable),
        "tailscale": STUB_TAILSCALE,
        "curl": STUB_CURL,
        "uname": STUB_UNAME,
        "make": STUB_MAKE,
        "node": STUB_NODE,
        "uv": STUB_UV.format(python=sys.executable),
        "theseus": STUB_THESEUS.format(python=sys.executable),
    }
    for name, body in bodies.items():
        stub = bin_dir / name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(0o755)
    return f"{bin_dir}{os.pathsep}{os.environ['PATH']}", stub_dir


class _OmpServer:
    def __init__(self, log: Path, content: str) -> None:
        self.content = content
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                with log.open("a", encoding="utf-8") as handle:
                    handle.write(self.path + "\n")
                body = owner.content.encode() if self.path == "/omp" else b""
                self.send_response(200 if self.path == "/omp" else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                return

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}"


_OMP_SERVERS: dict[Path, _OmpServer] = {}


@pytest.fixture(autouse=True)
def _close_omp_servers():
    yield
    for server in _OMP_SERVERS.values():
        server.httpd.shutdown()
        server.httpd.server_close()
    _OMP_SERVERS.clear()


def _omp_server(tmp_path: Path, content: str) -> _OmpServer:
    server = _OMP_SERVERS.get(tmp_path)
    if server is None:
        server = _OMP_SERVERS[tmp_path] = _OmpServer(tmp_path / "stubs" / "downloads.log", content)
    server.content = content
    return server


def _gateway_env(tmp_path: Path, *, credentials: bool = True, **overrides: str | None) -> dict[str, str]:
    path, stub_dir = _gateway_stubs(tmp_path) if not (tmp_path / "stubs").exists() else (None, tmp_path / "stubs")
    if path is None:
        path = f"{stub_dir / 'bin'}{os.pathsep}{os.environ['PATH']}"
    values: dict[str, str | None] = {
        "PATH": path,
        "STUB_DIR": str(stub_dir),
        "STUB_OMP_CONTENT": FAKE_OMP,
        "FAKE_KEY": FAKE_KEY,
        "HOME": str(tmp_path / "home"),
        "FAKE_THESEUS": str(stub_dir / "bin" / "theseus"),
        "THESEUS_OMP_DOWNLOAD_MIRROR": _omp_server(tmp_path, overrides.get("STUB_OMP_CONTENT") or FAKE_OMP).origin,
        "BENCHBOX_GATEWAY_PROXY_PORT": "1055",
        "BENCHBOX_CODEX_VPN": None,
        "TS_AUTHKEY": FAKE_KEY if credentials else None,
        "REVIEW_GATEWAY_URL": FAKE_URL if credentials else None,
        "REVIEW_CLOUD_GATEWAY_TOKEN": FAKE_TOKEN if credentials else None,
    }
    values.update(overrides)
    return _env(**values)


def _stop(repo: Path, env: dict[str, str]) -> None:
    _run(GATEWAY, "stop", cwd=repo, env=env)


def _stub_lines(tmp_path: Path, name: str) -> list[str]:
    log = tmp_path / "stubs" / name
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _assert_no_secrets(*texts: str) -> None:
    for text in texts:
        for secret in (FAKE_KEY, FAKE_TOKEN, FAKE_URL, "gateway-fake.example.invalid"):
            assert secret not in text


def _installed_omp(tmp_path: Path) -> Path:
    return tmp_path / "home" / ".cache" / "benchbox" / "omp" / "1.2.3" / _current_platform() / "omp"


def _status(repo: Path) -> str:
    return (repo / ".git" / "theseus-cloud-gateway.status").read_text(encoding="utf-8")


def test_gateway_status_without_a_marker(tmp_path: Path) -> None:
    repo = _clone(tmp_path)
    result = _run(GATEWAY, "status", cwd=repo, env=_env())
    assert result.returncode == 0
    assert "no status recorded" in result.stdout


@pytest.mark.parametrize("failure", ["daemon", "proxy"])
def test_gateway_status_rechecks_the_recorded_listener(tmp_path: Path, failure: str) -> None:
    repo = _gateway_clone(tmp_path)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = str(listener.getsockname()[1])
        env = _gateway_env(tmp_path, BENCHBOX_GATEWAY_PROXY_PORT=port)
        try:
            assert _run(GATEWAY, "up", cwd=repo, env=env).returncode == 0
            env.pop("BENCHBOX_GATEWAY_PROXY_PORT")
            live = _run(GATEWAY, "status", cwd=repo, env=env)
            assert "gateway=reachable" in live.stdout
            listener.settimeout(2)
            listener.accept()[0].close()
            pid_file = repo / ".git" / "benchbox-cloud-gateway" / "tailscaled.pid"
            pid = pid_file.read_bytes()
            if failure == "proxy":
                listener.close()
            else:
                pid_file.write_bytes(b"99999999")
            try:
                stale = _run(GATEWAY, "status", cwd=repo, env=env)
                assert stale.returncode == 0
                assert stale.stdout == _status(repo)
                assert "gateway=unreachable" in stale.stdout
                assert "gateway_proxy=" not in stale.stdout
                assert "omp=installed" in stale.stdout
                _assert_no_secrets(stale.stdout, stale.stderr)
            finally:
                if failure == "daemon":
                    pid_file.write_bytes(pid)
        finally:
            _stop(repo, env)


def test_gateway_without_credentials_reports_unavailable_and_succeeds(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path, credentials=False)

    result = _run(GATEWAY, cwd=repo, env=env)

    assert result.returncode == 0
    assert "gateway unavailable" in result.stdout
    assert "gateway=unavailable" in _status(repo)
    assert _stub_lines(tmp_path, "tailscale.log") == []
    assert not _installed_omp(tmp_path).exists()


def test_gateway_joins_userspace_verifies_and_installs_omp_without_printing_secrets(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path)
    try:
        result = _run(GATEWAY, cwd=repo, env=env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "gateway reachable" in result.stdout
        assert "gateway=reachable" in _status(repo)
        assert "gateway_proxy=http://127.0.0.1:1055" in _status(repo)
        daemon_args = _stub_lines(tmp_path, "tailscaled.log")
        assert len(daemon_args) == 1
        assert "--tun=userspace-networking" in daemon_args[0]
        assert "--state=mem:" in daemon_args[0]
        assert "--outbound-http-proxy-listen=127.0.0.1:1055" in daemon_args[0]
        tailscale_log = _stub_lines(tmp_path, "tailscale.log")
        assert any(" up " in f" {line} " for line in tailscale_log)
        assert "key-ok" in tailscale_log
        assert _installed_omp(tmp_path).read_text(encoding="utf-8") == FAKE_OMP
        assert _installed_omp(tmp_path).stat().st_mode & 0o111
        assert _stub_lines(tmp_path, "downloads.log") == ["/omp"]
        assert "omp=installed" in _status(repo)
        record = repo / ".git" / "benchbox-cloud-gateway" / "omp-binary"
        assert record.read_text(encoding="utf-8").strip() == str(_installed_omp(tmp_path))
        assert (repo / ".git" / "benchbox-cloud-gateway" / "omp-install.log").exists()
        _assert_no_secrets(result.stdout, result.stderr)
        assert FAKE_TOKEN not in "\n".join(_stub_lines(tmp_path, "downloads.log"))
        _assert_no_secrets(_status(repo), "\n".join(tailscale_log))
    finally:
        _stop(repo, env)


def test_codex_proxy_preserves_connect_hostname_and_tunnel_bytes() -> None:
    from functools import partial

    from scripts import cloud_codex_proxy

    connections = 0
    request = b"CONNECT example.invalid:4000 HTTP/1.1\r\n\r\n"
    response = b"HTTP/1.1 200 OK\r\n\r\n\x00\xff"

    async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        if await reader.readexactly(len(request)) == request:
            writer.write(response)
            await writer.drain()
        writer.close()

    async def exercise() -> None:
        async with await asyncio.start_server(upstream, "127.0.0.1", 0) as remote:
            forward = partial(cloud_codex_proxy._forward, destination=remote.sockets[0].getsockname())
            async with await asyncio.start_server(forward, "127.0.0.1", 0) as local:
                address = local.sockets[0].getsockname()
                probe, probe_writer = await asyncio.open_connection(*address)
                probe_writer.write_eof()
                assert await asyncio.wait_for(probe.read(), timeout=5) == b""
                probe_writer.close()
                await probe_writer.wait_closed()
                assert connections == 0

                reader, writer = await asyncio.open_connection(*address)
                try:
                    writer.write(request)
                    await writer.drain()
                    assert await asyncio.wait_for(reader.read(), timeout=5) == response
                    assert connections == 1
                finally:
                    writer.close()
                    await writer.wait_closed()

    asyncio.run(exercise())


def test_codex_vpn_refuses_an_exposed_enrollment_key(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path, BENCHBOX_CODEX_VPN="1")
    result = _run(GATEWAY, cwd=repo, env=env)
    assert result.returncode == 1
    assert "remove TS_AUTHKEY" in result.stdout
    assert "gateway=unavailable" in _status(repo)
    assert not (tmp_path / "stubs" / "tailscaled.log").exists()
    _assert_no_secrets(result.stdout, result.stderr, _status(repo))


@pytest.mark.parametrize("missing", ["REVIEW_GATEWAY_URL", "REVIEW_CLOUD_GATEWAY_TOKEN"])
def test_codex_vpn_requires_configured_gateway(tmp_path: Path, missing: str) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path, BENCHBOX_CODEX_VPN="1", TS_AUTHKEY=None, **{missing: None})
    result = _run(GATEWAY, cwd=repo, env=env)
    assert result.returncode == 1
    assert "gateway=unavailable" in _status(repo)
    assert "gateway_proxy=" not in _status(repo)
    status = _run(GATEWAY, "status", cwd=repo, env=env)
    assert "gateway=reachable" not in status.stdout
    assert not (tmp_path / "stubs" / "tailscaled.log").exists()
    _assert_no_secrets(result.stdout, result.stderr, _status(repo), status.stdout, status.stderr)


@pytest.mark.parametrize("models", ["200", "401"])
def test_codex_vpn_requires_authenticated_gateway_without_joining(tmp_path: Path, models: str) -> None:
    repo = _gateway_clone(tmp_path)
    bridge = GATEWAY.with_name("cloud_codex_proxy.py")
    (repo / "scripts" / bridge.name).write_bytes(bridge.read_bytes())
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = str(listener.getsockname()[1])
    env = _gateway_env(
        tmp_path, BENCHBOX_CODEX_VPN="1", TS_AUTHKEY=None, BENCHBOX_GATEWAY_PROXY_PORT=port, STUB_MODELS=models
    )
    try:
        result = _run(GATEWAY, cwd=repo, env=env)
        assert result.returncode == int(models != "200"), result.stderr
        status = _run(GATEWAY, "status", cwd=repo, env=env).stdout
        if models == "200":
            assert f"gateway_proxy=http://127.0.0.1:{port}" in status
            assert "gateway=reachable" in status
        else:
            assert "gateway=unavailable" in status
            assert "gateway_proxy=" not in status
        assert not (tmp_path / "stubs" / "tailscaled.log").exists()
        _assert_no_secrets(result.stdout, result.stderr, status)
    finally:
        _stop(repo, env)


def test_gateway_records_unreachable_gateway_and_leaves_no_daemon(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path, STUB_MODELS="401")

    result = _run(GATEWAY, cwd=repo, env=env)

    assert result.returncode == 0
    assert "gateway unavailable" in result.stdout
    assert "gateway=unavailable" in _status(repo)
    state = repo / ".git" / "benchbox-cloud-gateway"
    assert sorted(p.name for p in state.iterdir()) == ["omp-binary", "omp-install.log"]
    assert (state / "omp-binary").read_text(encoding="utf-8").strip() == str(_installed_omp(tmp_path))
    assert "omp=installed" in _status(repo)
    _assert_no_secrets(result.stdout, result.stderr, _status(repo))


def test_gateway_failed_join_cleans_up_the_daemon(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path, STUB_JOIN_FAILS="1")

    result = _run(GATEWAY, cwd=repo, env=env)

    assert result.returncode == 1
    assert "gateway=unavailable" in _status(repo)
    state = repo / ".git" / "benchbox-cloud-gateway"
    assert sorted(p.name for p in state.iterdir()) == ["omp-binary", "omp-install.log"]
    assert (state / "omp-binary").read_text(encoding="utf-8").strip() == str(_installed_omp(tmp_path))
    assert "omp=installed" in _status(repo)
    _assert_no_secrets(result.stdout, result.stderr)


@pytest.mark.parametrize("gateway_url", [FAKE_URL, "https://gw:4000"])
def test_gateway_failed_daemon_start_prints_the_log_without_tailnet_details(tmp_path: Path, gateway_url: str) -> None:
    repo = _gateway_clone(tmp_path)
    leaked = (
        "gateway.tail1a2b3.ts.net",
        "100.101.102.103",
        "100.127.0.0.1",
        "fd7a:115c:a1e0::1234",
        "tskey-auth-kLEAK123CNTRL-abcdef0123456789",
        "0123456789abcdef0123456789abcdef",
        gateway_url,
        f"{gateway_url.split('//')[1]} ",
    )
    daemon_log = (
        f"2026/12/09 15:00:01 control: login to {leaked[0]} at {leaked[1]} via {leaked[2]}\n"
        f"2026/12/09 15:00:01 peer {leaked[3]} nodekey:{leaked[5]}\n"
        f"2026/12/09 15:00:01 auth {leaked[4]} for {gateway_url} with {FAKE_TOKEN}\n"
        f"2026/12/09 15:00:01 dial {leaked[7]}refused\n"
        "2026/12/09 15:00:02 listen tcp 127.0.0.1:1055: bind: address already in use\n"
    )
    env = _gateway_env(tmp_path, STUB_DAEMON_LOG=daemon_log, REVIEW_GATEWAY_URL=gateway_url)

    result = _run(GATEWAY, cwd=repo, env=env)

    assert result.returncode == 1
    assert "gateway unavailable: tailscaled did not start" in result.stdout
    assert "daemon log: 2026/12/09 15:00:02 listen tcp 127.0.0.1:1055: bind: address already in use" in result.stdout
    for value in leaked:
        assert value not in result.stdout + result.stderr
    _assert_no_secrets(result.stdout, result.stderr)


def test_gateway_omp_record_survives_a_restart_and_stop_removes_it(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path)
    state = repo / ".git" / "benchbox-cloud-gateway"
    try:
        _run(GATEWAY, cwd=repo, env=env)
        (state / "tailscaled.pid").write_text("0", encoding="utf-8")
        second = _run(GATEWAY, cwd=repo, env=env)
        assert second.returncode == 0, second.stdout + second.stderr
        assert (state / "omp-binary").read_text(encoding="utf-8").strip() == str(_installed_omp(tmp_path))
    finally:
        _stop(repo, env)
    assert not state.exists()


def test_gateway_without_credentials_leaves_no_stale_omp_record(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path)
    state = repo / ".git" / "benchbox-cloud-gateway"
    try:
        _run(GATEWAY, cwd=repo, env=env)
        assert (state / "omp-binary").exists()
        result = _run(GATEWAY, cwd=repo, env=_gateway_env(tmp_path, credentials=False))
        assert result.returncode == 0
        assert "omp=not-installed" in _status(repo)
        assert not (state / "omp-binary").exists()
    finally:
        _stop(repo, env)


def test_gateway_refuses_an_omp_download_with_a_bad_checksum(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path, STUB_OMP_CONTENT="#!/bin/sh\necho omp/1.2.3\n# tampered\n")
    try:
        result = _run(GATEWAY, cwd=repo, env=env)

        assert result.returncode == 1
        assert "does not match the pinned sha256" in result.stdout
        assert not _installed_omp(tmp_path).exists()
        assert "omp=not-installed" in _status(repo)
    finally:
        _stop(repo, env)


def test_gateway_reads_the_pin_from_origin_develop_not_from_the_branch(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path, branch_policy=_policy_text(url="https://branch.example.invalid/branch-omp"))
    env = _gateway_env(tmp_path)
    try:
        result = _run(GATEWAY, cwd=repo, env=env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert _stub_lines(tmp_path, "downloads.log") == ["/omp"]
        assert "omp=installed" in _status(repo)
    finally:
        _stop(repo, env)


def test_gateway_does_not_install_omp_when_origin_develop_has_no_policy(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    _git_in(repo, "rm", "-q", POLICY_FILE)
    _git_in(repo, "commit", "-q", "-m", "drop policy")
    _git_in(repo, "push", "-q", "origin", "HEAD:refs/heads/develop")
    env = _gateway_env(tmp_path)
    try:
        result = _run(GATEWAY, cwd=repo, env=env)

        assert result.returncode == 1
        assert "origin/develop:.github/review.yml is unreadable" in result.stdout
        assert "omp=not-installed" in _status(repo)
        assert _stub_lines(tmp_path, "downloads.log") == []
    finally:
        _stop(repo, env)


def test_gateway_does_not_install_omp_when_the_develop_fetch_fails(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    _git_in(repo, "remote", "set-url", "origin", str(tmp_path / "missing-origin.git"))
    env = _gateway_env(tmp_path)
    try:
        result = _run(GATEWAY, cwd=repo, env=env)

        assert result.returncode == 1
        assert "cannot fetch origin/develop; not installing OMP" in result.stdout
        assert "omp=not-installed" in _status(repo)
        assert _stub_lines(tmp_path, "downloads.log") == []
        assert not _installed_omp(tmp_path).exists()
    finally:
        _stop(repo, env)


def test_gateway_refuses_a_platform_with_no_pin_and_names_it(tmp_path: Path) -> None:
    import yaml

    data = yaml.safe_load(_policy_text())
    data["omp"]["builds"] = {"plan9-mips": next(iter(data["omp"]["builds"].values()))}
    repo = _gateway_clone(tmp_path, develop_policy=yaml.safe_dump(data))
    env = _gateway_env(tmp_path)
    try:
        result = _run(GATEWAY, cwd=repo, env=env)

        assert result.returncode == 1
        assert "no omp build is pinned for" in result.stdout
        assert "omp=not-installed" in _status(repo)
        assert _stub_lines(tmp_path, "downloads.log") == []
    finally:
        _stop(repo, env)


def test_bootstrap_does_not_record_omp_installed_when_the_install_fails(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "cloud_gateway.sh").write_text(GATEWAY.read_text(encoding="utf-8"), encoding="utf-8")
    env = _gateway_env(tmp_path, STUB_OMP_CONTENT="#!/bin/sh\necho omp/1.2.3\n# tampered\n")
    try:
        result = _run(BOOTSTRAP, cwd=repo, env=env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "omp=installed" not in result.stdout
        assert "omp=not-installed" in result.stdout
    finally:
        _stop(repo, env)


def test_gateway_ignores_a_stored_pid_that_belongs_to_another_process(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path)
    bystander = subprocess.Popen(["sleep", "600"])
    try:
        state = repo / ".git" / "benchbox-cloud-gateway"
        state.mkdir()
        (state / "tailscaled.pid").write_text(str(bystander.pid), encoding="utf-8")
        (state / "tailscaled.sock").write_text("", encoding="utf-8")

        result = _run(GATEWAY, cwd=repo, env=env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert len(_stub_lines(tmp_path, "tailscaled.log")) == 1
        assert bystander.poll() is None
        _stop(repo, env)
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait()
        _stop(repo, env)


def test_gateway_second_run_reuses_the_daemon_and_the_install(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path)
    try:
        first = _run(GATEWAY, cwd=repo, env=env)
        downloads = _stub_lines(tmp_path, "downloads.log")
        second = _run(GATEWAY, cwd=repo, env=env)

        assert first.returncode == second.returncode == 0
        assert len(_stub_lines(tmp_path, "tailscaled.log")) == 1
        assert len([line for line in _stub_lines(tmp_path, "tailscale.log") if " up " in f" {line} "]) == 1
        assert downloads == ["/omp"]
        assert _stub_lines(tmp_path, "downloads.log") == downloads
    finally:
        _stop(repo, env)


def test_gateway_socket_path_stays_short_for_a_long_git_dir(tmp_path: Path) -> None:
    deep = tmp_path / ("a" * 60) / ("b" * 60)
    deep.mkdir(parents=True)
    repo = _gateway_clone(deep)
    env = _gateway_env(tmp_path)
    try:
        result = _run(GATEWAY, cwd=repo, env=env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "gateway=reachable" in _status(repo)
        daemon_args = _stub_lines(tmp_path, "tailscaled.log")[0].split()
        socket_arg = next(a for a in daemon_args if a.startswith("--socket=")).split("=", 1)[1]
        assert len(socket_arg.encode()) <= 104
        assert len(str(repo / ".git" / "benchbox-cloud-gateway" / "tailscaled.sock")) > 104
        assert Path(socket_arg).exists()
    finally:
        _stop(repo, env)
    assert not Path(socket_arg).exists()


def test_gateway_never_hands_the_proxy_to_the_omp_install(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    ambient_proxies = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    env = _gateway_env(tmp_path, **dict.fromkeys(ambient_proxies))
    try:
        result = _run(GATEWAY, cwd=repo, env=env)

        assert result.returncode == 0, result.stdout + result.stderr
        uv_env = _stub_lines(tmp_path, "theseus.env")
        assert uv_env
        assert not [
            line
            for line in uv_env
            if "127.0.0.1:1055" in line or line.lower().startswith(("https_proxy", "http_proxy", "all_proxy"))
        ]
    finally:
        _stop(repo, env)


def test_gateway_refuses_a_socket_directory_owned_by_another_user(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path)
    id_stub = tmp_path / "stubs" / "bin" / "id"
    id_stub.write_text("#!/bin/sh\necho 4242424\n", encoding="utf-8")
    id_stub.chmod(0o755)
    try:
        result = _run(GATEWAY, cwd=repo, env=env)

        assert result.returncode != 0
        assert "owned by another user" in result.stdout + result.stderr
        assert not _stub_lines(tmp_path, "tailscaled.log")
        assert "gateway=unavailable" in _status(repo)
        _assert_no_secrets(result.stdout, result.stderr, _status(repo))
    finally:
        id_stub.unlink()
        _stop(repo, env)


def test_gateway_refuses_a_socket_directory_that_is_a_symbolic_link(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path, TMPDIR="/tmp")
    hostile = tmp_path / "hostile"
    hostile.mkdir()
    tag = subprocess.run(
        ["sh", "-c", 'printf %s "$1" | shasum -a 256 | cut -c1-16', "sh", str((repo / ".git").resolve())],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    link = Path("/tmp") / f"bbcg-{tag}"
    link.symlink_to(hostile)
    try:
        result = _run(GATEWAY, cwd=repo, env=env)

        assert result.returncode != 0
        assert "symbolic link" in result.stdout + result.stderr
        assert not list(hostile.iterdir())
        assert not _stub_lines(tmp_path, "tailscaled.log")
    finally:
        _stop(repo, env)
        link.unlink(missing_ok=True)


@pytest.mark.parametrize("temp_root", ["unset", "long"])
def test_gateway_socket_root_falls_back_to_tmp_when_the_temp_dir_is_unusable(tmp_path: Path, temp_root: str) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path, TMPDIR=None if temp_root == "unset" else "/tmp/" + "x" * 80)
    try:
        result = _run(GATEWAY, cwd=repo, env=env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "gateway=reachable" in _status(repo)
        daemon_args = _stub_lines(tmp_path, "tailscaled.log")[0].split()
        assert next(a for a in daemon_args if a.startswith("--socket=")).startswith("--socket=/tmp/bbcg-")
    finally:
        _stop(repo, env)


def test_gateway_uses_a_separate_socket_per_checkout(tmp_path: Path) -> None:
    sockets = []
    for name in ("one", "two"):
        workspace = tmp_path / name
        workspace.mkdir()
        repo = _gateway_clone(workspace)
        env = _gateway_env(tmp_path)
        try:
            _run(GATEWAY, cwd=repo, env=env)
            sockets.append(
                next(a for a in _stub_lines(tmp_path, "tailscaled.log")[-1].split() if a.startswith("--socket="))
            )
        finally:
            _stop(repo, env)
    assert sockets[0] != sockets[1]


def test_gateway_stop_ends_the_daemon(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    env = _gateway_env(tmp_path)
    _run(GATEWAY, cwd=repo, env=env)
    pid = int((repo / ".git" / "benchbox-cloud-gateway" / "tailscaled.pid").read_text(encoding="utf-8"))

    _stop(repo, env)

    assert not (repo / ".git" / "benchbox-cloud-gateway").exists()
    state = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True, check=False).stdout
    assert state.strip()[:1] in ("", "Z")


def test_bootstrap_without_credentials_still_succeeds_and_reports_the_gateway(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "cloud_gateway.sh").write_text(GATEWAY.read_text(encoding="utf-8"), encoding="utf-8")
    env = _gateway_env(tmp_path, credentials=False)

    result = _run(BOOTSTRAP, cwd=repo, env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "cloud-bootstrap: OK" in result.stdout
    assert "gateway=unavailable" in result.stdout


def test_bootstrap_with_credentials_records_the_gateway_in_the_marker(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "cloud_gateway.sh").write_text(GATEWAY.read_text(encoding="utf-8"), encoding="utf-8")
    env = _gateway_env(tmp_path)
    try:
        result = _run(BOOTSTRAP, cwd=repo, env=env)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "gateway=reachable" in result.stdout
        assert "omp=installed" in result.stdout
        _assert_no_secrets(result.stdout, result.stderr)
    finally:
        _stop(repo, env)


def test_bootstrap_survives_a_failed_gateway_setup(tmp_path: Path) -> None:
    repo = _gateway_clone(tmp_path)
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "cloud_gateway.sh").write_text(GATEWAY.read_text(encoding="utf-8"), encoding="utf-8")
    env = _gateway_env(tmp_path, STUB_JOIN_FAILS="1")

    result = _run(BOOTSTRAP, cwd=repo, env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "the review gateway setup reported a problem" in result.stderr
    assert "gateway=unavailable" in result.stdout
