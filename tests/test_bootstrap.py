"""Behaviour of ``deploy/bootstrap.sh``, the one-line installer (docs/runbooks/install-server.md).

The real script downloads from GitHub and runs ``deploy/install.sh`` as root, so these tests run it with
stand-ins on ``PATH``: ``curl`` serves a locally built tarball of a minimal fake repository (and records
its arguments and any header file it was given), ``id`` reports the uid the test chooses, ``apt-get``
records its calls. The fake repository's ``deploy/install.sh`` only records how it was started.

- options for install.sh pass through unchanged, ``--repo``/``--ref`` (or ``AS_REPO``/``AS_REF``) pick
  what is downloaded;
- a token in ``GITHUB_TOKEN``/``GH_TOKEN`` reaches curl only through a 0600 header file, never on a
  command line, in the output or in install.sh's environment; without one no header is sent;
- an HTTP 404 explains that a private repository needs a token;
- the temporary directory is removed whatever happens; a non-root run is refused before any download;
- run as ``curl ... | sudo bash``, install.sh cannot read the rest of the piped script.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BOOTSTRAP = REPO / "deploy" / "bootstrap.sh"
RUNBOOK = REPO / "docs" / "runbooks" / "install-server.md"
BASH = shutil.which("bash")
TOKEN = "github_pat_TEST0123456789abcdef"  # a fake token the tests look for
DEFAULT_URL = "https://api.github.com/repos/jduncan8142/automation-server/tarball/main"

pytestmark = pytest.mark.skipif(BASH is None, reason="bash is not installed")

# Real tools the script and the fake install.sh need; everything else on PATH is a stand-in, so a test
# can take curl away.
# The system's own copies first: a developer's PATH may hold wrappers that need more of PATH than this.
SYSTEM_PATH = "/usr/bin:/bin"
TOOLS = ("bash", "cat", "chmod", "dirname", "env", "gzip", "ln", "mkdir", "mktemp", "rm", "tar")

FAKE_CURL = """#!{python}
import json, os, shutil, stat, sys
log = os.environ["FAKE_LOG_DIR"]
args = sys.argv[1:]
headers = []
for i, arg in enumerate(args):
    if arg == "-H" and args[i + 1].startswith("@"):
        path = args[i + 1][1:]
        with open(path, encoding="utf-8") as f:
            headers.append({{"content": f.read(), "mode": stat.S_IMODE(os.stat(path).st_mode)}})
with open(os.path.join(log, "curl.json"), "w", encoding="utf-8") as f:
    json.dump({{"argv": args, "header_files": headers, "env": sorted(os.environ)}}, f)
out = args[args.index("-o") + 1]
code = os.environ.get("FAKE_HTTP_CODE", "200")
if code == "200":
    shutil.copyfile(os.environ["FAKE_TARBALL"], out)
else:
    with open(out, "w", encoding="utf-8") as f:
        f.write('{{"message": "Not Found"}}')
sys.stdout.write(code)
"""

FAKE_ID = '#!/bin/sh\n[ "$1" = -u ] && echo "${FAKE_UID:-0}" && exit 0\nexit 1\n'

FAKE_APT_GET = """#!/bin/sh
printf '%s %s\\n' "${DEBIAN_FRONTEND:-unset}" "$*" >> "$FAKE_LOG_DIR/apt-get.log"
case " $* " in *" install "*" curl"*) ln -sf "$(dirname "$0")/fake-curl" "$(dirname "$0")/curl" ;; esac
exit 0
"""

# The fake repository's installer: records its arguments, environment, stdin and location.
FAKE_INSTALL = """#!/usr/bin/env bash
set -euo pipefail
log=$FAKE_LOG_DIR
: > "$log/install.args"
for arg in "$@"; do printf '%s\\n' "$arg" >> "$log/install.args"; done
env > "$log/install.env"
cat > "$log/install.stdin"
printf '%s\\n' "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)" > "$log/install.source"
printf '%s\\n' "$PWD" > "$log/install.pwd"
exit "${FAKE_INSTALL_RC:-0}"
"""


def build_tarball(path: Path, files: dict[str, str]) -> None:
    """A GitHub-style tarball: every file under one ``<owner>-<repo>-<sha>/`` top-level directory."""
    with tarfile.open(path, "w:gz") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"owner-repo-0123abc/{name}")
            info.size = len(data)
            info.mode = 0o755 if name.endswith(".sh") else 0o644
            tar.addfile(info, io.BytesIO(data))


REPO_FILES = {
    "pyproject.toml": '[project]\nname = "automation-server"\n',
    "uv.lock": "version = 1\n",
    "deploy/install.sh": FAKE_INSTALL,
}


@dataclass
class Sandbox:
    root: Path
    bin: Path
    logs: Path
    tmp: Path
    tarball: Path

    def env(self, **extra: str) -> dict[str, str]:
        env = {
            "PATH": str(self.bin),
            "FAKE_LOG_DIR": str(self.logs),
            "FAKE_TARBALL": str(self.tarball),
            "TMPDIR": str(self.tmp),
            "HOME": str(self.root),
            "LC_ALL": "C",
        }
        env.update(extra)
        return env

    def run(self, *args: str, stdin: str | None = None, **extra: str) -> subprocess.CompletedProcess[str]:
        argv = [str(BASH), "-s", "--", *args] if stdin is not None else [str(BASH), str(BOOTSTRAP), *args]
        return subprocess.run(  # noqa: S603 - fixed argv: bash on the repo's bootstrap script
            argv,
            env=self.env(**extra),
            input=stdin,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            cwd=self.root,
        )

    def curl(self) -> dict:
        path = self.logs / "curl.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def install_args(self) -> list[str] | None:
        path = self.logs / "install.args"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else None

    def leftovers(self) -> list[str]:
        return sorted(p.name for p in self.tmp.iterdir())


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    bin_dir, logs, tmp = tmp_path / "bin", tmp_path / "logs", tmp_path / "tmp"
    for directory in (bin_dir, logs, tmp):
        directory.mkdir()
    for tool in TOOLS:
        real = shutil.which(tool, path=SYSTEM_PATH) or shutil.which(tool)
        if real is None:
            pytest.skip(f"{tool} is not installed")
        (bin_dir / tool).symlink_to(real)
    for name, text in (
        ("fake-curl", FAKE_CURL.format(python=sys.executable)),
        ("id", FAKE_ID),
        ("apt-get", FAKE_APT_GET),
    ):
        script = bin_dir / name
        script.write_text(text, encoding="utf-8")
        script.chmod(0o755)
    (bin_dir / "curl").symlink_to(bin_dir / "fake-curl")
    tarball = tmp_path / "source.tar.gz"
    build_tarball(tarball, REPO_FILES)
    return Sandbox(tmp_path, bin_dir, logs, tmp, tarball)


def all_text(sandbox: Sandbox, result: subprocess.CompletedProcess[str]) -> str:
    """Everything a token could leak into: output, curl's argv, the logs install.sh wrote."""
    logs = "".join(p.read_text(encoding="utf-8") for p in sandbox.logs.glob("install.*"))
    return result.stdout + result.stderr + json.dumps(sandbox.curl().get("argv", [])) + logs


# ===================================================================================== happy path
def test_downloads_the_default_ref_and_runs_install_sh(sandbox: Sandbox) -> None:
    result = sandbox.run()
    assert result.returncode == 0, result.stderr
    argv = sandbox.curl()["argv"]
    assert argv[-1] == DEFAULT_URL
    assert "-L" in argv and "--proto" in argv and argv[argv.index("--proto") + 1] == "=https"
    assert sandbox.install_args() == []
    assert sandbox.leftovers() == [], "the temporary directory must be removed"
    source = (sandbox.logs / "install.source").read_text(encoding="utf-8").strip()
    assert source.startswith(str(sandbox.tmp)), "install.sh runs from the extracted tarball"
    assert (sandbox.logs / "install.pwd").read_text(encoding="utf-8").strip() == str(sandbox.root), (
        "install.sh looks up a relative --pack in the caller's directory first"
    )


def test_install_options_pass_through_and_repo_and_ref_are_consumed(sandbox: Sandbox) -> None:
    result = sandbox.run(
        "--pack", "examples/my site", "--repo", "example/fork", "--no-start", "--ref", "v1.2.0", "--no-apt"
    )
    assert result.returncode == 0, result.stderr
    assert sandbox.install_args() == ["--pack", "examples/my site", "--no-start", "--no-apt"]
    assert sandbox.curl()["argv"][-1] == "https://api.github.com/repos/example/fork/tarball/v1.2.0"


def test_repo_and_ref_come_from_the_environment(sandbox: Sandbox) -> None:
    result = sandbox.run(AS_REPO="example/fork", AS_REF="release/2026")
    assert result.returncode == 0, result.stderr
    assert sandbox.curl()["argv"][-1] == "https://api.github.com/repos/example/fork/tarball/release/2026"


def test_help_needs_no_root_and_downloads_nothing(sandbox: Sandbox) -> None:
    result = sandbox.run("--help", FAKE_UID="1000")
    assert result.returncode == 0, result.stderr
    assert "--pack" in result.stdout and "GITHUB_TOKEN" in result.stdout
    assert sandbox.curl() == {}


# ========================================================================================== token
def test_no_token_sends_no_authorization_header(sandbox: Sandbox) -> None:
    result = sandbox.run()
    assert result.returncode == 0, result.stderr
    curl = sandbox.curl()
    assert curl["header_files"] == []
    assert not any("authorization" in arg.lower() for arg in curl["argv"])


@pytest.mark.parametrize("variable", ["GITHUB_TOKEN", "GH_TOKEN"])
def test_token_goes_through_a_private_header_file_only(sandbox: Sandbox, variable: str) -> None:
    result = sandbox.run("--pack", "examples/demo", **{variable: TOKEN})
    assert result.returncode == 0, result.stderr
    curl = sandbox.curl()
    assert curl["header_files"] == [{"content": f"Authorization: Bearer {TOKEN}\n", "mode": 0o600}]
    assert TOKEN not in all_text(sandbox, result), "the token must not reach argv, output or install.sh"
    assert not {"GITHUB_TOKEN", "GH_TOKEN"} & set(curl["env"]), "curl gets the token from the file only"
    install_env = (sandbox.logs / "install.env").read_text(encoding="utf-8")
    assert not re.search(r"^(GITHUB_TOKEN|GH_TOKEN)=", install_env, re.MULTILINE)
    assert sandbox.leftovers() == [], "the header file goes with the temporary directory"


def test_a_token_with_whitespace_is_refused(sandbox: Sandbox) -> None:
    result = sandbox.run(GITHUB_TOKEN=f"{TOKEN}\nX-Injected: 1")
    assert result.returncode != 0
    assert "whitespace" in result.stderr and TOKEN not in result.stderr
    assert sandbox.curl() == {}


# ======================================================================================== failures
def test_404_without_a_token_explains_private_repositories(sandbox: Sandbox) -> None:
    result = sandbox.run(FAKE_HTTP_CODE="404")
    assert result.returncode != 0
    assert "404" in result.stderr and "GITHUB_TOKEN" in result.stderr
    assert "Contents: Read-only" in result.stderr
    assert "--preserve-env=GITHUB_TOKEN" in result.stderr
    assert sandbox.install_args() is None
    assert sandbox.leftovers() == []


def test_404_with_a_token_points_at_its_repository_access(sandbox: Sandbox) -> None:
    result = sandbox.run(FAKE_HTTP_CODE="404", GITHUB_TOKEN=TOKEN)
    assert result.returncode != 0
    assert "the token can read this repository" in result.stderr
    assert TOKEN not in result.stderr + result.stdout
    assert sandbox.leftovers() == []


def test_401_says_the_token_was_refused(sandbox: Sandbox) -> None:
    result = sandbox.run(FAKE_HTTP_CODE="401", GITHUB_TOKEN=TOKEN)
    assert result.returncode != 0 and "HTTP 401" in result.stderr
    assert sandbox.leftovers() == []


def test_non_root_is_refused_before_any_download(sandbox: Sandbox) -> None:
    result = sandbox.run("--pack", "examples/demo", FAKE_UID="1000")
    assert result.returncode == 1
    assert "sudo bash" in result.stderr
    assert sandbox.curl() == {} and sandbox.install_args() is None
    assert sandbox.leftovers() == []


def test_a_failing_install_fails_the_run_and_still_cleans_up(sandbox: Sandbox) -> None:
    result = sandbox.run(FAKE_INSTALL_RC="3")
    assert result.returncode == 3
    assert sandbox.leftovers() == []


def test_a_tarball_without_the_project_files_is_refused(sandbox: Sandbox) -> None:
    build_tarball(sandbox.tarball, {"README.md": "something else\n", "deploy/install.sh": FAKE_INSTALL})
    result = sandbox.run()
    assert result.returncode != 0 and "pyproject.toml" in result.stderr
    assert sandbox.install_args() is None
    assert sandbox.leftovers() == []


def test_a_download_that_is_not_a_tarball_is_refused(sandbox: Sandbox) -> None:
    sandbox.tarball.write_text("<html>captive portal</html>", encoding="utf-8")
    result = sandbox.run()
    assert result.returncode != 0 and "not a valid tarball" in result.stderr
    assert sandbox.leftovers() == []


@pytest.mark.parametrize(
    ("args", "message"),
    [(("--repo", "a/b/c"), "OWNER/NAME"), (("--ref", "-x"), "--ref"), (("--ref", "a b"), "--ref")],
)
def test_bad_repo_or_ref_is_refused(sandbox: Sandbox, args: tuple[str, str], message: str) -> None:
    result = sandbox.run(*args)
    assert result.returncode == 1 and message in result.stderr
    assert sandbox.curl() == {}


# ======================================================================================= apt, pipe
def test_missing_curl_is_installed_with_apt(sandbox: Sandbox) -> None:
    (sandbox.bin / "curl").unlink()
    result = sandbox.run()
    assert result.returncode == 0, result.stderr
    calls = (sandbox.logs / "apt-get.log").read_text(encoding="utf-8").splitlines()
    assert calls[0].startswith("noninteractive ") and calls[0].endswith(" update -qq")
    assert calls[1].startswith("noninteractive ") and " install -y " in calls[1]
    assert "curl" in calls[1].split()
    assert "tar" not in calls[1].split(), "only missing packages are installed"
    assert sandbox.curl()["argv"][-1] == DEFAULT_URL


def test_present_tools_need_no_apt(sandbox: Sandbox) -> None:
    if not Path("/etc/ssl/certs/ca-certificates.crt").is_file():
        pytest.skip("this host has no CA bundle, so the script installs ca-certificates")
    assert sandbox.run().returncode == 0
    assert not (sandbox.logs / "apt-get.log").exists()


def test_piped_into_bash_install_sh_cannot_read_the_script(sandbox: Sandbox) -> None:
    """``curl ... | sudo bash -s -- ARGS``: stdin is the script itself, so install.sh gets /dev/null."""
    script = BOOTSTRAP.read_text(encoding="utf-8")
    result = sandbox.run("--pack", "examples/demo", stdin=script)
    assert result.returncode == 0, result.stderr
    assert sandbox.install_args() == ["--pack", "examples/demo"]
    assert (sandbox.logs / "install.stdin").read_text(encoding="utf-8") == ""
    assert sandbox.leftovers() == []


def test_the_script_is_strict_executable_and_ends_by_calling_main() -> None:
    text = BOOTSTRAP.read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env bash\n") and "\nset -euo pipefail\n" in text
    assert BOOTSTRAP.stat().st_mode & stat.S_IXUSR
    # A download cut short must not run half a script: only definitions before the final call.
    assert text.rstrip().splitlines()[-1] == 'main "$@"'


# ============================================================================================ docs
def one_line_install_section() -> str:
    text = RUNBOOK.read_text(encoding="utf-8")
    match = re.search(r"^## One-line install$(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    assert match, "install-server.md has no '## One-line install' section"
    return match.group(1)


def documented_commands() -> list[str]:
    blocks = re.findall(r"^```bash\n(.*?)^```$", one_line_install_section(), re.MULTILINE | re.DOTALL)
    return [line for block in blocks for line in block.splitlines() if "bootstrap.sh" in line]


def test_runbook_documents_public_private_and_argument_forms() -> None:
    commands = documented_commands()
    public = [c for c in commands if c.startswith("curl -fsSL https://raw.githubusercontent.com/")]
    assert any(c.endswith("| sudo bash") for c in public)
    assert any("| sudo bash -s -- --pack /path/to/site-pack" in c for c in public)
    private = [c for c in commands if "GITHUB_TOKEN" in c]
    assert private, "the runbook shows the private-repository form"
    for command in private:
        assert command.startswith("read -rsp ")
        assert "sudo --preserve-env=GITHUB_TOKEN bash" in command
        # The token reaches the outer curl through a process substitution, never its argv.
        assert "-H @<(printf " in command and '"Authorization: Bearer $GITHUB_TOKEN"' not in command
        assert command.rstrip().endswith("unset GITHUB_TOKEN")


def test_documented_commands_parse_in_bash() -> None:
    for command in documented_commands():
        filled = re.sub(r"<[a-z-]+>", "demo", command)  # placeholders such as examples/<site>
        result = subprocess.run(  # noqa: S603 - fixed argv: bash -n on a line from the runbook
            [str(BASH), "-n", "-c", filled], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, f"{command}\n{result.stderr}"


def test_readme_quick_start_shows_the_one_liner() -> None:
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert "deploy/bootstrap.sh | sudo bash" in readme
    assert "install-server.md#one-line-install" in readme


def test_default_repository_matches_the_runbook_url_shape() -> None:
    text = BOOTSTRAP.read_text(encoding="utf-8")
    default = re.search(r"^REPO=\$\{AS_REPO:-([^}]+)\}", text, re.MULTILINE)
    assert default and re.fullmatch(r"[\w.-]+/[\w.-]+", default.group(1))


# ============================================================================ install.sh's allowlist
def test_a_tarball_install_copies_every_file_the_build_needs() -> None:
    """A downloaded tarball is not a git checkout, so install.sh copies an allowlist (``source_files``);
    ``uv sync`` builds the package from that copy and fails when a file ``pyproject.toml`` names (the
    readme, ``license-files``) or the Python pin is missing from it."""
    install_sh = (REPO / "deploy" / "install.sh").read_text(encoding="utf-8")
    match = re.search(r"^\s*for item in ([^;]+); do$", install_sh, re.MULTILINE)
    assert match, "install.sh has no allowlist loop in source_files()"
    allowlist = set(match.group(1).split())
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    needed = {"src", "pyproject.toml", "uv.lock", ".python-version", "deploy", "examples"}
    readme = project.get("readme")
    if isinstance(readme, str):
        needed.add(readme)
    needed.update(Path(pattern).parts[0] for pattern in project.get("license-files", []))
    assert needed <= allowlist, f"missing from install.sh's allowlist: {sorted(needed - allowlist)}"
    assert "LICENSE" in allowlist, "main's pyproject.toml names license-files = ['LICENSE']"
