"""White-label guardrail (architecture §10.4): no organisation names, codenames or brand colours in the
code and deployment files that ship to every organisation.

Terms come from ``tests/brand_denylist.txt`` as SHA-256 digests of normalised terms (lowercase words of
``[a-z0-9]+`` joined by single spaces; a dotted number such as an address prefix stays one word). A digest
only keeps a term from being read by accident; a guess is confirmed with one hash. So the public list
holds terms that may be public, and an organisation that must not be named in this repository supplies
its own list from its private site repository through :data:`EXTRA_ENV` (a path, or several separated by
``os.pathsep``; each file may hold digests or plain terms). Every line of a scanned file is split into words
(as written, and again with camelCase split), every run of 1 to :data:`MAX_WORDS` consecutive words is
hashed, as is every dotted number and its leading parts (``192.0.2.5`` → ``192.0``, ``192.0.2``,
``192.0.2.5``), and a listed digest fails the test with ``file:line`` and the matched words. Scanned:

- ``src/``: every file with a code, asset or config suffix (``.py .css .js .svg .html .sh .service .conf
  .toml`` and friends), except third-party data listed in :data:`EXCLUDED` with the reason;
- ``deploy/``: **every** file, because unit files, kiosk launchers and labwc files often have no suffix.

``examples/`` and ``docs/`` are excluded on purpose: org-specific material lives there.

A digest that ``src/`` matches at the time it is added is listed in :data:`KNOWN_VIOLATIONS` (digest →
reason); its case is then a strict ``xfail`` until the code is cleaned up, so the list cannot go stale.
"""

from __future__ import annotations

import functools
import hashlib
import os
import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
DEPLOY = REPO / "deploy"
DENYLIST = Path(__file__).with_name("brand_denylist.txt")
EXTRA_ENV = "BRAND_DENYLIST_EXTRA"
"""Environment variable naming extra denylist files (a private site repository's CI sets it)."""
EXAMPLE_ORG_CONFIG = REPO / "examples" / "sample-site" / "config.toml"
MAX_WORDS = 4
"""Longest run of consecutive words that is hashed (a denylisted term has at most this many words)."""

SRC_SUFFIXES = frozenset({
    ".py", ".pyi", ".css", ".js", ".mjs", ".svg", ".html", ".htm", ".sh", ".service", ".conf", ".toml",
    ".json", ".webmanifest", ".md", ".txt", ".yml", ".yaml", ".ini", ".cfg",
})  # fmt: skip
EXCLUDED: dict[str, str] = {
    "src/automation_server/auth/data/common_passwords.txt": (
        "third-party password blocklist (NIST 800-63B screening); ordinary words such as 'gym' belong there"
    ),
}
KNOWN_VIOLATIONS: dict[str, str] = {}
"""Denylisted digest → why ``src/``/``deploy/`` still contains it (integrator to fix). Empty is the goal."""

WORD = re.compile(r"[a-z0-9]+")
DOTTED = re.compile(r"(?<![a-z0-9.])[0-9]+(?:\.[0-9]+)+")
TOKEN = re.compile(rf"{DOTTED.pattern}|{WORD.pattern}")
CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
DIGEST = re.compile(r"[0-9a-f]{64}")


def normalise(term: str) -> str:
    """``"Riverside  Hall"``, ``"riverside-hall"`` → ``"riverside hall"`` (what a digest is computed over);
    a dotted number stays one word (``"192.0.2"``)."""
    return " ".join(TOKEN.findall(term.lower()))


def digest(term: str) -> str:
    """The denylist entry for ``term`` (see the comment at the top of ``brand_denylist.txt``)."""
    return hashlib.sha256(normalise(term).encode("utf-8")).hexdigest()


def ngrams(text: str, max_words: int = MAX_WORDS) -> set[str]:
    """Every run of 1..``max_words`` consecutive words of ``text``, normalised, from the text as written
    (``"0x3F6E8C"`` stays one word) and with camelCase split (``"isGymOpen"`` → ``is gym open``), plus every
    dotted number with its leading parts (``"192.0.2.5"`` → ``192.0``, ``192.0.2``, ``192.0.2.5``). Floats
    in a list (``10.0, 0.0, -20.0``) never form an address prefix."""
    lowered = text.lower()
    found: set[str] = set()
    for variant in {lowered, CAMEL_BOUNDARY.sub(" ", text).lower()}:
        words = WORD.findall(variant)
        for size in range(1, max_words + 1):
            found.update(" ".join(words[i : i + size]) for i in range(len(words) - size + 1))
    for number in DOTTED.findall(lowered):
        parts = number.split(".")
        found.update(".".join(parts[:end]) for end in range(2, len(parts) + 1))
    return found


@dataclass(frozen=True, slots=True)
class Rule:
    digest: str
    line: int
    source: str = DENYLIST.name


def load_denylist(path: Path = DENYLIST, *, plain_terms: bool = False) -> list[Rule]:
    """The rules in ``path``. The public list holds digests only; an extra (private) list may also hold
    plain terms (``plain_terms=True``), which are normalised and hashed here."""
    rules = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        text = raw.strip()
        if not text or text.startswith("#"):
            continue
        if DIGEST.fullmatch(text):
            rules.append(Rule(text, number, path.name))
            continue
        assert plain_terms, (
            f"{path.name} line {number}: expected a SHA-256 hex digest, got {text!r} (never a plain term)"
        )
        assert normalise(text), f"{path.name} line {number}: {text!r} has no words to match"
        rules.append(Rule(digest(text), number, path.name))
    return rules


def extra_denylists(environ: Mapping[str, str] = os.environ) -> list[Path]:
    """The extra denylist files named by :data:`EXTRA_ENV`; a named file that does not exist fails loudly,
    so a misconfigured private CI job cannot pass by scanning nothing."""
    paths = [Path(item) for item in environ.get(EXTRA_ENV, "").split(os.pathsep) if item.strip()]
    for path in paths:
        assert path.is_file(), f"{EXTRA_ENV} names {path}, which is not a file"
    return paths


def load_all_denylists(environ: Mapping[str, str] = os.environ) -> list[Rule]:
    rules = load_denylist()
    for path in extra_denylists(environ):
        rules += load_denylist(path, plain_terms=True)
    return rules


def shipped_files() -> list[Path]:
    """Every file the white-label rule applies to (see the module docstring)."""
    files = [
        path
        for path in SRC.rglob("*")
        if path.is_file()
        and "__pycache__" not in path.parts
        and path.suffix.lower() in SRC_SUFFIXES
        and path.relative_to(REPO).as_posix() not in EXCLUDED
    ]
    files += [path for path in DEPLOY.rglob("*") if path.is_file() and "__pycache__" not in path.parts]
    return sorted(files)


@functools.cache
def _hash(gram: str) -> str:
    return hashlib.sha256(gram.encode("utf-8")).hexdigest()


def matches(text: str, digests: Iterable[str]) -> list[str]:
    """The word runs of ``text`` whose digest is in ``digests``, sorted."""
    wanted = set(digests)
    return sorted(gram for gram in ngrams(text) if _hash(gram) in wanted)


def scan(files: list[Path], digests: Iterable[str], *, root: Path = REPO) -> dict[str, list[str]]:
    """Digest → ``path:line: 'words' in: text`` for every line of ``files`` containing a listed term."""
    wanted = set(digests)
    found: dict[str, list[str]] = {d: [] for d in wanted}
    for path in files:
        name = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            for hits in found.values():
                hits.append(f"{name}: not UTF-8 text (deploy/ and scanned src/ files must be)")
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            for gram in ngrams(line):
                if (hashed := _hash(gram)) in wanted:
                    found[hashed].append(f"{name}:{number}: {gram!r} in: {line.strip()[:120]}")
    return found


def offenders(rule: Rule, files: list[Path], *, root: Path = REPO) -> list[str]:
    """``path:line: 'words' in: text`` for every line of ``files`` that ``rule`` matches."""
    return scan(files, [rule.digest], root=root)[rule.digest]


PUBLIC_RULES = load_denylist()
PUBLIC_DIGESTS = frozenset(rule.digest for rule in PUBLIC_RULES)
RULES = load_all_denylists()
DIGESTS = frozenset(rule.digest for rule in RULES)


@functools.cache
def _shipped_hits() -> dict[str, list[str]]:
    return scan(shipped_files(), DIGESTS)


def _rule_params() -> list[object]:
    params: list[object] = []
    for rule in RULES:
        marks = []
        if rule.digest in KNOWN_VIOLATIONS:
            marks.append(pytest.mark.xfail(strict=True, reason=KNOWN_VIOLATIONS[rule.digest]))
        prefix = "" if rule.source == DENYLIST.name else f"{rule.source}-"
        params.append(pytest.param(rule, id=f"{prefix}line{rule.line}-{rule.digest[:12]}", marks=marks))
    return params


# --------------------------------------------------------------------------- the rule itself
@pytest.mark.parametrize("rule", _rule_params())
def test_no_denylisted_term_in_shipped_files(rule: Rule) -> None:
    found = _shipped_hits()[rule.digest]
    assert not found, (
        f"{rule.source} line {rule.line} matches code that ships to every org; "
        "move org-specific text to examples/<site>/ or docs/:\n  " + "\n  ".join(found)
    )


def test_scan_covers_code_and_deployment_files() -> None:
    files = {path.relative_to(REPO).as_posix() for path in shipped_files()}
    for expected in (
        "src/automation_server/app.py",
        "src/automation_server/static/css/tokens.css",
        "src/automation_server/static/js/slider.js",
        "src/automation_server/static/icons/sprite.svg",
        "deploy/systemd/automation-server.service",
        "deploy/install.sh",
        "deploy/kiosk/panel-kiosk.sh",
        "deploy/kiosk/labwc-autostart",
        "deploy/kiosk/kiosk.conf.example",
        "deploy/chrony/chrony.conf.example",
    ):
        assert expected in files, expected
    assert not any(f.startswith(("examples/", "docs/")) for f in files)
    for excluded in EXCLUDED:
        assert (REPO / excluded).exists(), f"stale EXCLUDED entry: {excluded}"


def test_known_violations_name_real_digests() -> None:
    assert set(KNOWN_VIOLATIONS) <= DIGESTS


# --------------------------------------------------------------------------- the denylist file
def test_denylist_parses_and_is_not_empty() -> None:
    assert len(PUBLIC_RULES) >= 5
    assert len(PUBLIC_DIGESTS) == len(PUBLIC_RULES), "duplicate digests"


def test_extra_denylists_add_private_terms(tmp_path: Path) -> None:
    """A private site repository's CI points BRAND_DENYLIST_EXTRA at its own list (plain terms or
    digests), so terms that must not be published are still kept out of src/ and deploy/."""
    first = tmp_path / "site-terms.txt"
    first.write_text("# private\nLakeside Recreation\n\n198.51.100\n", encoding="utf-8")
    second = tmp_path / "more.txt"
    second.write_text(digest("Lakeside Control") + "\n", encoding="utf-8")
    environ = {EXTRA_ENV: os.pathsep.join([str(first), "", str(second)])}
    assert extra_denylists(environ) == [first, second]
    rules = load_all_denylists(environ)
    assert rules[: len(PUBLIC_RULES)] == PUBLIC_RULES
    extra = rules[len(PUBLIC_RULES) :]
    assert [(r.source, r.line) for r in extra] == [
        ("site-terms.txt", 2), ("site-terms.txt", 4), ("more.txt", 1),
    ]  # fmt: skip
    wanted = {r.digest for r in extra}
    assert matches("org = 'lakeside_recreation'", wanted) == ["lakeside recreation"]
    assert matches("host = 198.51.100.7", wanted) == ["198.51.100"]
    assert matches("LakesideControl", wanted) == ["lakeside control"]
    assert not matches("host = 198.51.10.7  # lakeside", wanted)
    assert load_all_denylists({}) == PUBLIC_RULES


def test_extra_denylist_must_exist(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="not a file"):
        extra_denylists({EXTRA_ENV: str(tmp_path / "missing.txt")})


def test_normalising_and_hashing() -> None:
    assert normalise("  Riverside\tHALL ") == normalise("riverside-hall") == "riverside hall"
    assert digest("Riverside Hall") == hashlib.sha256(b"riverside hall").hexdigest()
    assert {"is gym open", "gym", "isgymopen"} <= ngrams("isGymOpen")
    assert "0x3f6e8c" in ngrams("0x3F6E8C") and "3f6e8c" in ngrams("accent: #3F6E8C;")
    assert max(len(g.split()) for g in ngrams("one two three four five six")) == MAX_WORDS
    assert normalise("Net 192.0.2.0/24") == "net 192.0.2.0 24"
    assert {"192.0", "192.0.2", "192.0.2.5"} <= ngrams("host = 192.0.2.5")
    assert not [g for g in ngrams("ticks = (10.0, 0.0, -10.0, -20.0)") if g.count(".") > 1]


@pytest.mark.parametrize(
    "text",
    [
        "Riverside Hall", "riverside-hall", "RIVERSIDE  HALL", "riverside_hall", "RiversideHall",
        "riversidehall", "PACK=examples/riverside", "Riverside Control", "riversidecontrol",
        "protosrv_panel", "PROTOSRV_DATA_DIR", 'group="protosrv.drivers"', "MY_PROTOSRV_DIR",
        "accent: #3F6E8C;", "color=3f6e8c", "#3f6e8cff", "0x3f6e8c",
        "/panel/gym", "Gym lights", "the GYM", "gym_lights", "GYM_PANEL", "gym.volume", "gym-panel",
        "GymControl", "isGymOpen", "gymLights", "Half Court", "half_court", "full-court", "halfcourt",
    ],
)  # fmt: skip
def test_denylist_catches_org_specific_text(text: str) -> None:
    assert matches(text, PUBLIC_DIGESTS), text


@pytest.mark.parametrize(
    "text",
    [
        "prototype", "protocol", "proto_srv", "gymnasium", "Gymnasium", "GYMNASTICS", "access control",
        "Access-Control-Allow-Origin", "accControl", "Control Panel", "--brand-accent:#3b6ea5", "13f6e8c",
        "room.lights", "automation-server", "riverbed", "the river side", "courtyard", "10.0.2.15",
    ],
)  # fmt: skip
def test_denylist_spares_ordinary_text(text: str) -> None:
    hits = matches(text, PUBLIC_DIGESTS)
    assert not hits, f"{text!r} matched {hits}"


def test_denylist_covers_the_example_org_brand_colours() -> None:
    """The sample site's accent must stay on the denylist when its config.toml changes."""
    brand = tomllib.loads(EXAMPLE_ORG_CONFIG.read_text(encoding="utf-8")).get("brand", {})
    assert brand.get("accent"), "examples/sample-site/config.toml has no [brand] accent"
    assert EXAMPLE_ORG_CONFIG.parent in SITE_PACKS


def site_packs(examples: Path = REPO / "examples") -> list[Path]:
    """Every organisation's instance pack in this repository: ``examples/*/`` with a config.toml, except
    the neutral ``examples/demo``."""
    return sorted(p.parent for p in examples.glob("*/config.toml") if p.parent.name != NEUTRAL_PACK)


def uncovered_brand_values(config: Path, digests: Iterable[str] = DIGESTS) -> list[str]:
    """The pack's org/product names and accent colours that no denylist entry matches. The neutral default
    accent is exempt: the code ships it, so it cannot be denylisted (pick another colour for an org)."""
    wanted = frozenset(digests)
    brand = tomllib.loads(config.read_text(encoding="utf-8")).get("brand", {})
    values = [brand.get(key) for key in ("org_name", "product_name", "accent", "accent_dark")]
    return [
        value for value in values if value and value.lower() != NEUTRAL_ACCENT and not matches(value, wanted)
    ]


NEUTRAL_PACK = "demo"
NEUTRAL_ACCENT = "#3b6ea5"  # BrandSettings.accent default (settings.py), also the demo pack's accent
SITE_PACKS = site_packs()


@pytest.mark.parametrize("pack", SITE_PACKS, ids=lambda p: p.name)
def test_denylist_covers_every_site_pack(pack: Path) -> None:
    """Onboarding an org (docs/runbooks/white-label.md §6) means adding its names and brand colours to
    tests/brand_denylist.txt in the same change; this fails until that is done."""
    missing = uncovered_brand_values(pack / "config.toml")
    assert not missing, (
        f"examples/{pack.name}: add digests for {missing} to tests/brand_denylist.txt (the org's names and "
        "brand colours must never appear in src/ or deploy/)"
    )


def test_site_pack_check_catches_a_new_org_left_off_the_denylist(tmp_path: Path) -> None:
    for name, brand in {
        "demo": 'product_name = "Control Panel"\naccent = "#3b6ea5"\n',
        "lakeside": 'org_name = "Lakeside Recreation Society"\nproduct_name = "Lakeside Control"\n'
        'accent = "#0f766e"\naccent_dark = "#3b6ea5"\n',
    }.items():
        (tmp_path / name).mkdir()
        (tmp_path / name / "config.toml").write_text(f"[brand]\n{brand}", encoding="utf-8")
    packs = site_packs(tmp_path)
    assert [p.name for p in packs] == ["lakeside"]
    assert uncovered_brand_values(packs[0] / "config.toml", PUBLIC_DIGESTS) == [
        "Lakeside Recreation Society", "Lakeside Control", "#0f766e",
    ]  # fmt: skip
    extra = {digest("lakeside"), digest("0f766e")}
    assert uncovered_brand_values(packs[0] / "config.toml", PUBLIC_DIGESTS | extra) == []


def test_offenders_reports_file_and_line(tmp_path: Path) -> None:
    sample = tmp_path / "sample.css"
    sample.write_text(":root {\n  --brand-accent: #3F6E8C;\n}\n", encoding="utf-8")
    rule = next(r for r in RULES if r.digest == digest("3f6e8c"))
    assert offenders(rule, [sample], root=tmp_path) == ["sample.css:2: '3f6e8c' in: --brand-accent: #3F6E8C;"]


def test_neutral_accent_is_the_shipped_default() -> None:
    from automation_server.settings import BrandSettings

    assert BrandSettings().accent.lower() == NEUTRAL_ACCENT
