"""Docs and example packs that must agree with the code (they are copied by people setting up a site).

- architecture §6.6 shows the first site's seed verbatim: it must stay identical to the real file;
- a brand README only asks a supplier for files that ``[brand]`` can reference;
- the white-label runbook's re-check/re-import commands work for an uncommitted pack too;
- data directories the runbooks create inside a checkout are ignored by version control.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from automation_server.settings import BrandSettings

REPO = Path(__file__).resolve().parents[1]
ARCHITECTURE = REPO / "docs" / "architecture.md"
WHITE_LABEL = REPO / "docs" / "runbooks" / "white-label.md"
EXAMPLES = REPO / "examples"
VCS = shutil.which("git")


def section(text: str, heading: str) -> str:
    """The body of the ``##``..``######`` section whose heading starts with ``heading``, up to the next such
    heading (one ``#`` is a comment inside code blocks)."""
    match = re.search(
        rf"^#{{2,6}} {re.escape(heading)}.*?$(.*?)(?=^#{{2,6}} |\Z)", text, re.MULTILINE | re.DOTALL
    )
    assert match, f"no section {heading!r}"
    return match.group(1)


def fenced_blocks(text: str, language: str) -> list[str]:
    return re.findall(rf"^```{language}\n(.*?)^```$", text, re.MULTILINE | re.DOTALL)


def test_architecture_seed_copy_matches_the_site_seed() -> None:
    """§6.6 says it is ``examples/sample-site/seed.toml``; a drifted copy (e.g. without the device
    ``group`` keys that drive the kiosk status chips) misleads whoever builds the next pack from it."""
    blocks = fenced_blocks(section(ARCHITECTURE.read_text(encoding="utf-8"), "6.6 "), "toml")
    assert len(blocks) == 1, "§6.6 should hold exactly one TOML block"
    assert blocks[0] == (EXAMPLES / "sample-site" / "seed.toml").read_text(encoding="utf-8")


BRAND_ROW = re.compile(r"^\| `([^`]+)` \|", re.MULTILINE)


def brand_field_for(filename: str) -> str:
    """The ``[brand]`` key that references a brand file: ``logo-dark.svg`` -> ``logo_dark``; fonts ->
    ``font_files``."""
    if filename.startswith("fonts/"):
        return "font_files"
    return Path(filename).stem.replace("-", "_")


@pytest.mark.parametrize(
    "readme", sorted(EXAMPLES.glob("*/brand/README.md")), ids=lambda p: p.parent.parent.name
)
def test_brand_readmes_only_ask_for_files_the_brand_settings_use(readme: Path) -> None:
    files = BRAND_ROW.findall(readme.read_text(encoding="utf-8"))
    unused = [name for name in files if brand_field_for(name) not in BrandSettings.model_fields]
    assert not unused, f"{readme.relative_to(REPO)} asks for files nothing references: {unused}"


def test_brand_field_mapping() -> None:
    assert [brand_field_for(n) for n in ("logo.svg", "logo-dark.svg", "favicon.svg", "fonts/a.woff2")] == [
        "logo", "logo_dark", "favicon", "font_files",
    ]  # fmt: skip
    assert brand_field_for("apple-touch-icon.png") not in BrandSettings.model_fields


def test_white_label_seed_commands_do_not_need_a_committed_pack() -> None:
    """``install.sh`` copies tracked files only, so ``/opt/automation-server/examples/<site>/`` does not
    exist for a pack that is not committed yet; the documented commands use a copy in the data dir."""
    commands = "\n".join(fenced_blocks(WHITE_LABEL.read_text(encoding="utf-8"), "bash"))
    for line in commands.splitlines():
        if re.match(r"\s*automation-server (check --seed|seed import)", line):
            assert "/opt/automation-server/examples/" not in line, line
    assert "seed-new.toml" in commands


def ignored(path: str) -> bool:
    """Whether the repository's ignore rules match ``path`` (skips outside a work tree)."""
    if VCS is None:
        pytest.skip("version control tool is not installed")
    base = [VCS, "-C", str(REPO)]
    inside = subprocess.run(  # noqa: S603 - fixed argv on this repository
        [*base, "rev-parse", "--is-inside-work-tree"], capture_output=True, check=False
    )
    if inside.returncode != 0:
        pytest.skip("not a work tree")
    result = subprocess.run(  # noqa: S603 - fixed argv on this repository
        [*base, "check-ignore", "--no-index", "-q", path], check=False
    )
    assert result.returncode in (0, 1), result
    return result.returncode == 0


@pytest.mark.parametrize(
    "path", ["instance/config.toml", "instance-lakeside/config.toml", "instance-lakeside/brand/logo.svg"]
)
def test_runbook_data_dirs_are_ignored(path: str) -> None:
    assert ignored(path), f"{path} would be committed by `add -A`"


def test_example_packs_are_not_ignored() -> None:
    assert not ignored("examples/demo/config.toml")
    assert not ignored("examples/lakeside/seed.toml")
