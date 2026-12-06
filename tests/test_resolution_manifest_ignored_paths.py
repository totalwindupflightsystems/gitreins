"""DF-GITREINS-RES-1-R2 — the bundle manifest never ships git-ignored/build copies.

Measured defect (dogfood ``gitreins-dogfood-2026-12-01-03-03-09-fire1``,
``preflight-record-1c136339.json``): 6 of the 11 manifest slots were
``build/lib/**`` copies of files whose real source lives under ``engine/`` and
``gitreins_mcp/``. ``build/`` is git-ignored in this repo, so the stale copies
were not source at all — they were SETUPTOOLS output that a local
``pip install``/``build`` left behind, and the graph index ranked them beside
the files they shadow. The verdict then cited ``build/lib/engine/fingerprint.py``
as ``ast_exact`` evidence: the real path was in the bundle too, but half the
evidence shipped was a copy that could drift from HEAD without anyone noticing.

The fix belongs in the ONE filter the resolve/preflight assembly path already
routes every candidate through (``engine.prefight`` forwards to
``engine.resolution.resolve`` → ``assemble_bundle``, whose seeds, related
paths, ``understand`` blocks and bounded reads all pass
``is_excluded_path_for_surface``). A path is refused when it is git-ignored
(``git check-ignore`` semantics) or when it resolves under a build-output
directory (the structural fallback for checkouts where git is absent or the
path is tracked-but-generated).

These tests are hermetic: a real ``git init`` fixture repo (no network, no
hilo binary), and a scripted hilo runner in place of the assembler.
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from engine import resolution

REPO_ROOT = Path(__file__).resolve().parent.parent

STALE = "build/lib/engine/foo.py"
REAL = "engine/foo.py"

#: The measured shape: the assembler's DETAIL section names BOTH copies, and the
#: stale one is indistinguishable from the real one by name alone.
UNDERSTAND_WITH_STALE_COPY = """\
## MAP
engine/foo.py →
  - real_path

## DETAIL
engine/foo.py [provenance=ast_exact, score=1.00]
def real_path():
    return 'source'

build/lib/engine/foo.py [provenance=ast_exact, score=1.00]
def real_path():
    return 'stale-copy'
"""


class _ScriptedHilo:
    """Scripted hilo: search / related / understand transcripts (no binary)."""

    def __init__(
        self,
        *,
        search_out: str = "",
        related_out: str = "No incoming edges for 'foo.py'.\n",
        understand_out: str = "",
    ) -> None:
        self.search_out = search_out
        self.related_out = related_out
        self.understand_out = understand_out
        self.calls: list[list[str]] = []

    def __call__(self, args: object, workdir: str) -> tuple[int, str, str]:
        argv = list(args)  # type: ignore[call-overload]
        self.calls.append(argv)
        if len(argv) >= 2 and argv[0] == "graph":
            if argv[1] == "search":
                return 0, self.search_out, ""
            if argv[1] == "related":
                return 0, self.related_out, ""
            if argv[1] == "understand":
                return 0, self.understand_out, ""
        return 1, "", "unknown hilo invocation"


def _check_ignore(repo: Path, path: str) -> subprocess.CompletedProcess[str]:
    """``git check-ignore`` in *repo* — the oracle the fix must honour."""
    return subprocess.run(
        ["git", "-C", str(repo), "check-ignore", "-q", "--", path],
        capture_output=True,
        text=True,
    )


def _make_repo(root: Path) -> Path:
    """A git repo carrying the measured shape: real source + an ignored build copy.

    ``build/`` is git-ignored (as in this repo's own ``.gitignore`` line
    ``build/``), the real module lives at ``engine/foo.py``, and a stale install
    copy sits at ``build/lib/engine/foo.py``. Both are real files on disk so the
    test cannot pass by accident on a path that does not exist.
    """
    repo = root / "repo"
    (repo / "engine").mkdir(parents=True)
    (repo / "build" / "lib" / "engine").mkdir(parents=True)
    (repo / ".gitignore").write_text("build/\n", encoding="utf-8")
    (repo / REAL).write_text("def real_path():\n    return 'source'\n", encoding="utf-8")
    (repo / STALE).write_text("def real_path():\n    return 'stale-copy'\n", encoding="utf-8")
    # No commit needed: `git check-ignore` reads .gitignore from the worktree.
    subprocess.run(
        ["git", "init", "-q", str(repo)],
        check=True,
        capture_output=True,
        text=True,
    )
    return repo


# ── The manifest itself (the measured defect) ────────────────────────────────


def test_manifest_ships_the_real_source_and_never_the_ignored_build_copy(
    tmp_path: Path,
) -> None:
    """The 2026-12-01 record's shape: only ``engine/foo.py`` may be claimed."""
    repo = _make_repo(tmp_path)

    # Premises — the fixture really reproduces the defect's conditions.
    assert (repo / STALE).is_file(), "the stale build copy must exist on disk"
    assert (repo / REAL).is_file(), "the real source must exist on disk"
    assert _check_ignore(repo, STALE).returncode == 0, "build/ must be git-ignored"
    assert _check_ignore(repo, REAL).returncode == 1, "engine/ must not be ignored"

    runner = _ScriptedHilo(understand_out=UNDERSTAND_WITH_STALE_COPY)
    bundle = resolution.assemble_bundle(
        "what does real_path do?", workdir=str(repo), runner=runner, traced=False
    )

    files = [entry.file for entry in bundle.manifest]
    assert files == [REAL], f"manifest must name only the real source, got {files}"
    # The real file now enters the manifest (it was one of the shadowed sources).
    assert bundle.manifest[0].provenance == "ast_exact"
    # Nothing ignored or build-generated is claimed anywhere in the record.
    assert not any(path.startswith("build/") for path in files)
    assert all(_check_ignore(repo, path).returncode != 0 for path in files)
    # Nor is the stale body shipped as text a reader could cite.
    assert "stale-copy" not in bundle.text
    assert "return 'source'" in bundle.text


@pytest.mark.parametrize("stale", [False, True])
def test_manifest_deduplicates_content_and_excludes_build(tmp_path: Path, stale: bool) -> None:
    repo = _make_repo(tmp_path)
    source = (repo / REAL).read_bytes()
    if not stale:
        (repo / STALE).write_bytes(source)
    duplicate = "engine/duplicate.py"
    (repo / duplicate).write_bytes(source)
    other = "engine/other.py"
    (repo / other).write_text("other = 42\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", ".gitignore", "engine"], check=True)
    assert _check_ignore(repo, STALE).returncode == 0
    transcript = (
        "## DETAIL\n"
        f"{STALE} [provenance=ast_exact, score=1.00]\nignored = True\n\n"
        f"{REAL} [provenance=ast_exact, score=1.00]\ndef real_path():\n    return 'source'\n\n"
        f"{duplicate} [provenance=ast_exact, score=1.00]\ndef real_path():\n    return 'source'\n\n"
        f"{other} [provenance=ast_exact, score=1.00]\nother = 42\n"
    )
    bundle = resolution.assemble_bundle(
        "source", workdir=str(repo), runner=_ScriptedHilo(understand_out=transcript), traced=False
    )
    files = [entry.file for entry in bundle.manifest]
    assert files == [REAL, other]
    hashes = [hashlib.sha256((repo / path).read_bytes()).hexdigest() for path in files]
    assert len(hashes) == len(set(hashes))


def test_manifest_unchanged_without_build_directory(tmp_path: Path) -> None:
    repo = tmp_path / "clean"
    (repo / "engine").mkdir(parents=True)
    (repo / REAL).write_text("def real_path():\n    return 'source'\n", encoding="utf-8")
    (repo / "engine/other.py").write_text("other = 42\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    transcript = (
        "## DETAIL\n"
        f"{REAL} [provenance=ast_exact, score=1.00]\ndef real_path():\n    return 'source'\n\n"
        "engine/other.py [provenance=ast_exact, score=1.00]\nother = 42\n"
    )
    bundle = resolution.assemble_bundle(
        "source", workdir=str(repo), runner=_ScriptedHilo(understand_out=transcript), traced=False
    )
    assert [entry.file for entry in bundle.manifest] == [REAL, "engine/other.py"]


def test_seeds_and_related_paths_drop_ignored_build_copies(tmp_path: Path) -> None:
    """Trace and related legs share the same filter as assembly."""
    repo = _make_repo(tmp_path)
    runner = _ScriptedHilo(
        search_out=(
            "0.9000  engine/foo.py  [lexical]\n"
            "         symbols: real_path\n"
            "0.8999  build/lib/engine/foo.py  [lexical]\n"
            "         symbols: real_path\n"
        ),
        related_out=f"{STALE}\nengine/bar.py\n",
    )

    seeds = resolution.trace_question(
        "where is real_path defined?", workdir=str(repo), runner=runner
    )
    assert [seed.file for seed in seeds] == [REAL]

    related = resolution.related_files(REAL, workdir=str(repo), runner=runner)
    assert STALE not in related
    assert "engine/bar.py" in related


def test_assemble_with_traced_seeds_keeps_ignored_paths_out_of_every_field(
    tmp_path: Path,
) -> None:
    """seeds, dependency_paths and the manifest all agree on the real path."""
    repo = _make_repo(tmp_path)
    runner = _ScriptedHilo(
        search_out=f"0.9000  {REAL}  [lexical]\n0.8000  {STALE}  [lexical]\n",
        related_out=f"{STALE}\nengine/bar.py\n",
        understand_out=UNDERSTAND_WITH_STALE_COPY,
    )

    bundle = resolution.assemble_bundle("what does real_path do?", workdir=str(repo), runner=runner)

    assert [seed.file for seed in bundle.seeds] == [REAL]
    assert STALE not in bundle.dependency_paths
    assert STALE not in bundle.dependency_paths.get(REAL, [])
    assert [entry.file for entry in bundle.manifest] == [REAL]


def test_tracked_source_under_a_build_directory_is_not_dropped(tmp_path: Path) -> None:
    """Tier-2 rework regression (judge finding on cdb06aaf).

    The first fix's structural filter dropped EVERY path with a ``build`` or
    ``dist`` directory component — including source the repository OWNS: a
    fresh repo with ``src/build/compiler.py`` added to the index assembled to
    ``seeds: []`` and ``manifest: []``. A file git tracks (``git check-ignore``
    exits 1 because the index is consulted) is real source and must reach
    seeds and manifest; only git-ignored build copies stay out.
    """
    repo = _make_repo(tmp_path)
    tracked = "src/build/compiler.py"
    (repo / "src" / "build").mkdir(parents=True)
    (repo / tracked).write_text("def compile():\n    return 'tracked-source'\n", encoding="utf-8")
    # Deliberate tracking (-f): the repository explicitly owns this path even
    # though the `build/` pattern would otherwise ignore it — the strongest
    # form of the judge's repro, and the index makes check-ignore answer 1.
    subprocess.run(
        ["git", "-C", str(repo), "add", "-f", "--", tracked],
        check=True,
        capture_output=True,
        text=True,
    )

    # Premises — the fixture reproduces both sides of the judge's repro.
    assert _check_ignore(repo, tracked).returncode == 1, "tracked source is not ignored"
    assert _check_ignore(repo, STALE).returncode == 0, "the stale copy stays ignored"
    assert resolution.is_build_output_path(tracked), "the shape says build output"
    # ... and git's answer outranks the shape:
    assert resolution.is_excluded_path_for_surface(tracked, workdir=str(repo)) is False
    assert resolution.is_excluded_path_for_surface(STALE, workdir=str(repo)) is True

    # Assembly-level proof (the judge's exact repro, both paths as seeds):
    # the tracked build source ships, the ignored build copy does not.
    assert resolution._read_block(tracked, str(repo), bundle_rank=0) is not None
    assert resolution._read_block(STALE, str(repo), bundle_rank=0) is None


def test_excluded_search_results_do_not_consume_the_seed_limit(tmp_path: Path) -> None:
    """Tier-2 rework #2 (judge run f887aaba): trace_question fetched exactly
    SEED_LIMIT results and filtered afterward, so 12 higher-ranked ignored
    build copies starved the seeds to ``[]`` while the tracked ``src/a.py``
    sat unseen below them. Exclusions must not consume the limit.
    """
    repo = _make_repo(tmp_path)
    tracked = "src/a.py"
    (repo / "src").mkdir()
    (repo / tracked).write_text("def a():\n    return 1\n", encoding="utf-8")
    assert _check_ignore(repo, tracked).returncode == 1, "src/a.py must be owned"

    ignored_page = "".join(
        f"0.9{idx:02d}  build/lib/engine/copy{idx:02d}.py  [lexical]\n         symbols: real_path\n"
        for idx in range(200)
    )
    full_page = ignored_page + f"0.5000  {tracked}  [lexical]\n         symbols: a\n"

    class _PagedHilo(_ScriptedHilo):
        """A 200-result wall of ignored copies; the truth only beyond it.

        No fixed page schedule can win: the wall is larger than any bounded
        schedule (the round-5 judge escalated a 12-wall to 192, so the test
        models 200 — above every schedule the old code could reach).
        """

        def __call__(self, args: object, workdir: str) -> tuple[int, str, str]:
            argv = list(args)  # type: ignore[arg-type]
            self.calls.append(argv)
            if argv[:2] == ["graph", "search"]:
                limit = int(argv[argv.index("--limit") + 1])
                return 0, (ignored_page if limit <= 200 else full_page), ""
            return 1, "", "unexpected invocation"

    runner = _PagedHilo()
    seeds = resolution.trace_question("where is a?", workdir=str(repo), runner=runner)

    # The first page really was all-ignored (a full 12-result page, 0 survivors)...
    first = runner.calls[0]
    assert first[first.index("--limit") + 1] == "12"
    # ...and the wall is bigger than the early pages, so the fix had to keep
    # growing the fetch until the index was EXHAUSTED, not stop at a page cap.
    assert len(runner.calls) >= 4, "must grow past a 200-result wall of exclusions"
    assert [seed.file for seed in seeds] == [tracked], (
        "tracked source must survive an arbitrarily large wall of ignored copies"
    )


def test_bounded_read_refuses_the_ignored_build_copy(tmp_path: Path) -> None:
    """The last-resort read path cannot smuggle a stale copy in either."""
    repo = _make_repo(tmp_path)

    assert resolution._read_block(STALE, str(repo), bundle_rank=0) is None
    block = resolution._read_block(REAL, str(repo), bundle_rank=0)
    assert block is not None
    assert block.provenance == "bounded-read"


# ── Structural fallback: a build-output path with no git to ask ──────────────


def test_build_output_paths_are_excluded_even_without_a_git_repo(tmp_path: Path) -> None:
    """``build/lib/**`` is refused on its own shape, not only via check-ignore."""
    workdir = tmp_path / "plain"
    (workdir / "build" / "lib" / "engine").mkdir(parents=True)
    (workdir / "build" / "lib" / "engine" / "foo.py").write_text("x = 1\n", encoding="utf-8")
    (workdir / "engine").mkdir(parents=True)
    (workdir / "engine" / "foo.py").write_text("x = 1\n", encoding="utf-8")

    assert resolution.is_excluded_path_for_surface(STALE, workdir=str(workdir)) is True
    assert resolution.is_excluded_path_for_surface(REAL, workdir=str(workdir)) is False
    # A file merely NAMED like a build artifact stays eligible; only the
    # directory component makes a path build output.
    assert resolution.is_excluded_path_for_surface("engine/build.py", workdir=str(workdir)) is False


# ── Negative control: the filter is what excludes the stale copy ─────────────


def test_negative_control_without_the_filter_the_stale_copy_is_shipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disable the two new predicates: the pre-fix manifest returns verbatim.

    This is the red-proof inside the suite — if the assertions above could be
    satisfied without the exclusion (e.g. because the fixture never produced a
    stale entry in the first place), this test fails.
    """
    repo = _make_repo(tmp_path)
    monkeypatch.setattr(resolution, "is_build_output_path", lambda path: False)
    monkeypatch.setattr(resolution, "is_git_ignored_path", lambda path, *, workdir=".": False)

    runner = _ScriptedHilo(understand_out=UNDERSTAND_WITH_STALE_COPY)
    bundle = resolution.assemble_bundle(
        "what does real_path do?", workdir=str(repo), runner=runner, traced=False
    )

    files = [entry.file for entry in bundle.manifest]
    assert STALE in files, "with the filter disabled the stale copy must be shipped"
    assert REAL in files
    assert "stale-copy" in bundle.text
