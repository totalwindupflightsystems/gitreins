"""GR-208: deterministic, zero-LLM citation verification of tier-2 verdicts.

Three acceptance legs (task GR-208, membership rule relaxed by GR-250):

(i)   a correct citation passes through unchanged;
(ii)  a wrong-line (or wrong-content — the content is no longer in the tree)
      citation downgrades its item to NOT_VERIFIABLE/citation_unverified;
(iii) a citation naming a file that cannot be resolved in the tree — not in
      the diff and absent from the post-change tree — downgrades its item.

GR-250: a citation to a TRACKED-but-unchanged file (in the tree, outside the
diff) resolves against the tree read and never downgrades — a docs-only
change's cross-check citations must not fail the verdict. A still-downgraded
item serializes its downgrade (``citation_unverified`` + the failing
``path:line``) so consumers can tell evaluator mechanics from product
defects.

Everything else is the fail-closed surface: per-item downgrades never fail a
whole verdict, failure modes record diagnostics only, historical shapes are
preserved, and the evaluator acceptance point (AgenticEvaluator.evaluate) is
wired end-to-end against a real git working tree.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from engine.citation_verifier import (
    CITATION_UNVERIFIED_REASON,
    NARRATIVE_PATH_ABSENT_REASON,
    Citation,
    check_citation,
    extract_citations,
    parse_diff_paths,
    verify_verdict_citations,
)
from engine.evaluator import AgenticEvaluator, FailureMode, Verdict, VerdictItem
from engine.llm import LLMResponse

NOT_VERIFIABLE = "NOT_VERIFIABLE"

WIDGET_CONTENT = "def a():\n    return 99\n"

WIDGET_DIFF = (
    "diff --git a/src/widget.py b/src/widget.py\n"
    "index 111111..222222 100644\n"
    "--- a/src/widget.py\n"
    "+++ b/src/widget.py\n"
    "@@ -1,2 +1,3 @@\n"
    " def a():\n"
    "-    return 99\n"
    "+    return 100\n"
    "+\n"
    "+def added():\n"
    "+    return 3\n"
)

EXTRA_DIFF = (
    "diff --git a/src/extra.py b/src/extra.py\n"
    "new file mode 100644\n"
    "index 000000..333333\n"
    "--- /dev/null\n"
    "+++ b/src/extra.py\n"
    "@@ -0,0 +1,2 @@\n"
    "+x = 1\n"
    "+y = x\n"
)

DELETED_DIFF = (
    "diff --git a/src/removed.py b/src/removed.py\n"
    "deleted file mode 100644\n"
    "index 444444..000000\n"
    "--- a/src/removed.py\n"
    "+++ /dev/null\n"
    "@@ -1 +0,0 @@\n"
    "-gone = True\n"
)

FULL_DIFF = WIDGET_DIFF + "\n" + EXTRA_DIFF + "\n" + DELETED_DIFF


def _scope(*extra_paths: str) -> frozenset[str]:
    return frozenset({"src/widget.py", "src/extra.py", "src/removed.py"}).union(extra_paths)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A scan root whose post-change tree matches FULL_DIFF."""
    root = tmp_path / "root"
    (root / "src").mkdir(parents=True)
    (root / "docs").mkdir()
    (root / "src" / "widget.py").write_text(
        "def a():\n    return 100\n\ndef added():\n    return 3\n"
    )
    (root / "src" / "extra.py").write_text("x = 1\ny = x\n")
    (root / "docs" / "note.md").write_text("# title\nhello\n")
    (root / "empty.py").write_text("")
    (root / "binary.dat").write_bytes(b"\xff\xfe\x00abc")
    return root


def _item(detail: str, criterion: str = "c1", status: str = "PASS") -> VerdictItem:
    return VerdictItem(criterion=criterion, status=status, detail=detail)


def _citation(path: str, start: int, end: int | None = None) -> Citation:
    return Citation(path=path, start_line=start, end_line=end or start, raw=f"{path}:{start}")


# ── the extraction grammar (SPEC-GR208 §3.1) ─────────────────────────────────


class TestExtractionGrammar:
    def test_single_line_and_range_citations_extract_exactly(self) -> None:
        cites = extract_citations("see src/widget.py:2 and src/widget.py:1-3 here")
        assert [(c.path, c.start_line, c.end_line, c.raw) for c in cites] == [
            ("src/widget.py", 2, 2, "src/widget.py:2"),
            ("src/widget.py", 1, 3, "src/widget.py:1-3"),
        ]

    def test_backtick_wrapped_citation_extracts(self) -> None:
        cites = extract_citations("implemented at `engine/foo.py:17`")
        assert [(c.path, c.start_line) for c in cites] == [("engine/foo.py", 17)]

    def test_urls_windows_drives_decimals_and_prose_do_not_extract(self) -> None:
        text = (
            "https://host/file.py:443 C:\\x\\f.py:2 3.14:5 v1.2:3 foo:bar "
            "src/widget.py:12.5 src/widget.py:0"
        )
        assert extract_citations(text) == []

    def test_empty_text_yields_no_citations(self) -> None:
        assert extract_citations("") == []


# ── parse_diff_paths: the changed-file set comes from one normalized parser ──


class TestDiffPathParsing:
    def test_add_delete_and_modified_records_parse(self) -> None:
        paths = parse_diff_paths(FULL_DIFF)
        assert paths == frozenset({"src/widget.py", "src/extra.py", "src/removed.py"})

    def test_rename_records_parse_both_sides(self) -> None:
        diff = (
            "diff --git a/old.py b/new.py\n"
            "similarity index 100%\n"
            "rename from old.py\n"
            "rename to new.py\n"
        )
        assert parse_diff_paths(diff) == frozenset({"old.py", "new.py"})

    def test_quoted_paths_and_dev_null_parse(self) -> None:
        diff = 'diff --git "a/sp ace.py" "b/sp ace.py"\n+++ "b/sp ace.py"\n'
        assert parse_diff_paths(diff) == frozenset({"sp ace.py"})

    def test_empty_diff_parses_empty(self) -> None:
        assert parse_diff_paths("") == frozenset()


# ── check_citation: the per-citation fail-closed rules ───────────────────────


class TestCheckCitation:
    def test_correct_citation_verifies(self, tree: Path) -> None:
        check = check_citation(
            _citation("src/widget.py", 3),
            scan_root=str(tree),
            diff_paths=_scope(),
        )
        assert check.verified and check.reason == ""

    def test_line_past_eof_is_a_line_range_failure(self, tree: Path) -> None:
        check = check_citation(
            _citation("src/widget.py", 999),
            scan_root=str(tree),
            diff_paths=_scope(),
        )
        assert not check.verified and check.reason == "line_range"

    def test_line_zero_negative_and_reversed_ranges_fail(self, tree: Path) -> None:
        for citation in (
            _citation("src/widget.py", 0),
            _citation("src/widget.py", 9, 3),
        ):
            check = check_citation(
                citation,
                scan_root=str(tree),
                diff_paths=_scope(),
            )
            assert not check.verified and check.reason == "line_range"

    def test_inclusive_range_same_as_single_line(self, tree: Path) -> None:
        single = check_citation(
            _citation("src/widget.py", 3),
            scan_root=str(tree),
            diff_paths=_scope(),
        )
        ranged = check_citation(
            _citation("src/widget.py", 3, 3),
            scan_root=str(tree),
            diff_paths=_scope(),
        )
        assert single.verified and ranged.verified

    def test_empty_file_has_zero_valid_lines(self, tree: Path) -> None:
        check = check_citation(
            _citation("empty.py", 1),
            scan_root=str(tree),
            diff_paths=_scope("empty.py"),
        )
        assert not check.verified and check.reason == "line_range"

    def test_tracked_but_unchanged_file_citation_resolves_against_the_tree(
        self, tree: Path
    ) -> None:
        # GR-250: docs/note.md is tracked in the tree but NOT in the diff —
        # the citation resolves against the tree read, never outside_diff.
        check = check_citation(
            _citation("docs/note.md", 1),
            scan_root=str(tree),
            diff_paths=_scope(),
        )
        assert check.verified and check.reason == ""

    def test_absent_from_tree_and_not_in_diff_is_diagnostic_only(self, tree: Path) -> None:
        # GR-251: src/ghost.py is neither in the diff nor in the tree — the
        # judge describing a fixture/narrative artifact. The citation is
        # recorded unverified but never downgrades the item.
        check = check_citation(
            _citation("src/ghost.py", 1),
            scan_root=str(tree),
            diff_paths=_scope(),
        )
        assert not check.verified and check.reason == NARRATIVE_PATH_ABSENT_REASON
        assert check.downgrades is False

    def test_deleted_file_citation_is_unverified(self, tree: Path) -> None:
        check = check_citation(
            _citation("src/removed.py", 1),
            scan_root=str(tree),
            diff_paths=_scope(),
        )
        assert not check.verified and check.reason == "deleted_or_missing"

    def test_missing_file_even_in_diff_is_unverified(self, tree: Path) -> None:
        check = check_citation(
            _citation("src/nope.py", 1),
            scan_root=str(tree),
            diff_paths=_scope("src/nope.py"),
        )
        assert not check.verified and check.reason == "deleted_or_missing"

    def test_path_traversal_and_absolute_paths_never_read_outside_root(self, tree: Path) -> None:
        traversal = check_citation(
            _citation("../../etc/passwd.py", 1),
            scan_root=str(tree),
            diff_paths=_scope("../../etc/passwd.py"),
        )
        absolute = check_citation(
            _citation("/etc/passwd.py", 1),
            scan_root=str(tree),
            diff_paths=_scope("/etc/passwd.py"),
        )
        assert not traversal.verified and traversal.reason == "outside_scan_root"
        assert not absolute.verified and absolute.reason == "outside_scan_root"

    def test_undecodable_file_is_unverified_not_crashed(self, tree: Path) -> None:
        check = check_citation(
            _citation("binary.dat", 1),
            scan_root=str(tree),
            diff_paths=_scope("binary.dat"),
        )
        assert not check.verified and check.reason == CITATION_UNVERIFIED_REASON


# ── verify_verdict_citations: the acceptance legs ────────────────────────────


class TestVerifyVerdictCitations:
    def test_correct_citation_passes_unchanged(
        self,
        tree: Path,  # acceptance leg (i)
    ) -> None:
        before = _item("implemented in src/widget.py:2")
        verdict = Verdict(verdict="COMPLETE", items=[before])
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        assert out is verdict  # same object, deterministic in-place update
        assert asdict(out.items[0]) == asdict(before)  # byte-stable item
        assert out.verdict == "COMPLETE"
        assert out.citation_check == {"checked": 1, "unverified": []}

    def test_wrong_line_citation_downgrades_to_not_verifiable(
        self,
        tree: Path,  # acceptance leg (ii)
    ) -> None:
        verdict = Verdict(verdict="COMPLETE", items=[_item("wrong line src/widget.py:999")])
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        item = out.items[0]
        assert item.status == NOT_VERIFIABLE
        assert item.not_verifiable_reason == CITATION_UNVERIFIED_REASON

    def test_deleted_content_citation_downgrades(
        self,
        tree: Path,  # acceptance leg (ii), the content half
    ) -> None:
        verdict = Verdict(verdict="COMPLETE", items=[_item("removed src/removed.py:1")])
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        assert out.items[0].status == NOT_VERIFIABLE

    def test_fixture_narrative_citation_is_diagnostic_not_a_downgrade(
        self,
        tree: Path,  # GR-251 supersedes GR-250 acceptance leg (iii)
    ) -> None:
        # GR-251: docs/ghost.md:2 exists only inside the test's temp repo —
        # the judge describing its own fixture. The citation is recorded in
        # the citation_check diagnostics, but the item keeps its status.
        verdict = Verdict(verdict="COMPLETE", items=[_item("read docs/ghost.md:2 too")])
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        item = out.items[0]
        assert item.status == "PASS"
        assert item.not_verifiable_reason is None
        assert out.citation_check["checked"] == 1
        assert out.citation_check["unverified"] == [
            {
                "scope": "item[0].detail",
                "citation": "docs/ghost.md:2",
                "reason": NARRATIVE_PATH_ABSENT_REASON,
            }
        ]

    # ── GR-250: tracked-but-unchanged citations resolve against the tree ─────

    def test_docs_only_change_keeps_tracked_tree_citations_passing(self, tree: Path) -> None:
        # The GR-250 defect repro: a docs-only graded change (the diff touches
        # docs/note.md only), the judge's derived cross-check cites
        # src/widget.py — tracked in the tree but UNCHANGED by the diff.
        # Before GR-250 this was outside_diff → NOT_VERIFIABLE, so a
        # docs-only commit could never reach overall=true.
        docs_diff = (
            "diff --git a/docs/note.md b/docs/note.md\n"
            "index 555555..666666 100644\n"
            "--- a/docs/note.md\n"
            "+++ b/docs/note.md\n"
            "@@ -1,2 +1,3 @@\n"
            " # title\n"
            "+updated\n"
            " hello\n"
        )
        verdict = Verdict(
            verdict="COMPLETE",
            items=[_item("docs updated in docs/note.md:1; verified against src/widget.py:2")],
        )
        out = verify_verdict_citations(
            verdict,
            scan_root=str(tree),
            diff_paths=frozenset({"docs/note.md"}),
            diff_text=docs_diff,
        )
        item = out.items[0]
        assert item.status == "PASS"
        assert item.not_verifiable_reason is None
        assert item.citation_downgrade_reason is None
        assert item.citation_downgrade_citation is None
        assert out.citation_check == {"checked": 2, "unverified": []}

    def test_serialized_item_carries_the_downgrade_reason_and_path(self, tree: Path) -> None:
        # GR-250 AC2 as refined by GR-251: on a GENUINE downgrade (an in-diff
        # file cited at an impossible line range) the SERIALIZED verdict item
        # itself carries the specific check reason plus the failing raw
        # citation, so consumers distinguish evaluator mechanics from a
        # product defect without reading the verdict-level diagnostics.
        from engine.persist import _verdict_item_dict

        verdict = Verdict(verdict="COMPLETE", items=[_item("cited src/widget.py:40000")])
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        item = out.items[0]
        assert item.status == NOT_VERIFIABLE
        assert item.citation_downgrade_reason == "line_range"
        assert item.citation_downgrade_citation == "src/widget.py:40000"
        serialized = _verdict_item_dict(item)
        assert serialized["citation_downgrade_reason"] == "line_range"
        assert serialized["citation_downgrade_citation"] == "src/widget.py:40000"
        assert "line_range" in json.dumps(serialized)
        assert "src/widget.py:40000" in json.dumps(serialized)

    def test_unchanged_items_serialize_without_downgrade_fields(self, tree: Path) -> None:
        # GR-250 additive-shape guard: an item the pass never downgraded
        # serializes exactly as before (no empty downgrade keys).
        from engine.persist import _verdict_item_dict

        before = _item("clean src/widget.py:2")
        verdict = Verdict(verdict="COMPLETE", items=[before])
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        assert out.items[0].status == "PASS"
        assert "citation_downgrade_reason" not in _verdict_item_dict(out.items[0])
        assert "citation_downgrade_citation" not in _verdict_item_dict(out.items[0])

    def test_one_bad_citation_downgrades_only_its_item_never_the_verdict(self, tree: Path) -> None:
        verdict = Verdict(
            verdict="COMPLETE",
            items=[
                _item("clean, no citations"),
                _item("broken src/widget.py:40"),
                _item("fine src/extra.py:2"),
            ],
            summary="sum",
        )
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        assert out.verdict == "COMPLETE"  # whole verdict never fails
        assert out.summary == "sum"
        assert [i.status for i in out.items] == ["PASS", NOT_VERIFIABLE, "PASS"]

    def test_fail_item_with_bad_citation_still_downgrades_gr178(self, tree: Path) -> None:
        verdict = Verdict(
            verdict="COMPLETE", items=[_item("broken src/widget.py:40", status="FAIL")]
        )
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        assert out.items[0].status == NOT_VERIFIABLE
        assert out.items[0].not_verifiable_reason == CITATION_UNVERIFIED_REASON

    def test_pre_existing_not_verifiable_keeps_first_reason(self, tree: Path) -> None:
        verdict = Verdict(
            verdict="INCOMPLETE",
            items=[_item("broken src/widget.py:40", status=NOT_VERIFIABLE)],
        )
        verdict.items[0].not_verifiable_reason = "needs a browser to settle"
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        assert out.items[0].not_verifiable_reason == "needs a browser to settle"
        assert out.citation_check["unverified"] == [
            {
                "scope": "item[0].detail",
                "citation": "src/widget.py:40",
                "reason": "line_range",
            }
        ]

    def test_no_citations_preserve_the_historical_shape(self, tree: Path) -> None:
        before = Verdict(verdict="COMPLETE", items=[_item("plain prose, no cites")])
        snapshot = json.dumps(asdict(before), sort_keys=True)
        out = verify_verdict_citations(
            before, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        assert out.citation_check is None
        assert json.dumps(asdict(out), sort_keys=True) == snapshot

    def test_failure_mode_citations_record_diagnostics_but_never_downgrade(
        self, tree: Path
    ) -> None:
        verdict = Verdict(
            verdict="INCOMPLETE",
            items=[_item("evidence src/widget.py:2")],
            failure_modes=[
                FailureMode(what="bad src/removed.py:1", where="src/widget.py:3", trigger="none")
            ],
        )
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        # where:'s citation verified — a valid failure-mode citation is fine.
        assert [f["scope"] for f in out.citation_check["unverified"]] == ["failure_mode[0].what"]
        # the five failure-mode fields keep their existing schema
        asdict_fm = out.failure_modes[0]
        assert (asdict_fm.what, asdict_fm.where, asdict_fm.trigger) == (
            "bad src/removed.py:1",
            "src/widget.py:3",
            "none",
        )

    def test_zero_change_scope_noops_instead_of_downgrading_everything(self, tree: Path) -> None:
        verdict = Verdict(verdict="COMPLETE", items=[_item("cited src/widget.py:2")])
        before = json.dumps(asdict(verdict), sort_keys=True)
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=frozenset(), diff_text=""
        )
        assert out.citation_check is None
        assert json.dumps(asdict(out), sort_keys=True) == before

    def test_citation_pass_is_zero_llm_and_zero_shell(
        self, tree: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[tuple] = []

        def record(*args: object, **kwargs: object) -> None:
            calls.append((args, kwargs))

        monkeypatch.setattr(subprocess, "run", record)
        monkeypatch.setattr("engine.llm.LLMClient.chat", record)
        verdict = Verdict(verdict="COMPLETE", items=[_item("broken src/missing.py:9")])
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope("src/missing.py")
        )
        assert out.items[0].status == NOT_VERIFIABLE
        assert calls == []  # nothing invoked a subprocess or an LLM


# ── the evaluator wiring: acceptance-point scope snapshot + grade downgrades ──


def _chat_response(content: str) -> MagicMock:
    resp = MagicMock(spec=LLMResponse)
    resp.content = content
    resp.tool_calls = []
    resp.usage = None
    return resp


def _git_repo(tmp_path: Path) -> Path:
    """A real repo whose HEAD commit is the base and whose tree carries the change."""
    repo = tmp_path / "repo"
    (repo / ".gitreins").mkdir(parents=True)
    (repo / ".gitreins" / "config.yaml").write_text("evaluator:\n  prescreen: false\n")
    (repo / "src").mkdir()

    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args],  # noqa: S607 - test helper
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )

    (repo / "src" / "widget.py").write_text(WIDGET_CONTENT)
    git("init", "-q")
    git("config", "user.email", "gr208@example.test")
    git("config", "user.name", "GR-208 citation check")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    # THE change under review (unstaged, like a judge run on a dirty tree):
    (repo / "src" / "widget.py").write_text(
        "def a():\n    return 100\n\ndef added():\n    return 3\n"
    )
    (repo / "src" / "extra.py").write_text("x = 1\ny = x\n")
    return repo


def _docs_only_repo(tmp_path: Path) -> Path:
    """A real repo whose working-tree change touches docs ONLY.

    GR-250 repro: the graded change is docs/note.md; src/widget.py is tracked
    but unchanged — exactly the shape that drove every docs-only verdict red.
    """
    repo = tmp_path / "docs-repo"
    (repo / ".gitreins").mkdir(parents=True)
    (repo / ".gitreins" / "config.yaml").write_text("evaluator:\n  prescreen: false\n")
    (repo / "src").mkdir()
    (repo / "docs").mkdir()

    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args],  # noqa: S607 - test helper
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )

    (repo / "src" / "widget.py").write_text(WIDGET_CONTENT)
    (repo / "docs" / "note.md").write_text("# title\nhello\n")
    git("init", "-q")
    git("config", "user.email", "gr250@example.test")
    git("config", "user.name", "GR-250 citation check")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    # THE change under review (docs only, like a judge run on a docs commit):
    (repo / "docs" / "note.md").write_text("# title\nupdated\nhello\n")
    return repo


class TestEvaluatorCitationWiring:
    def _evaluate_once(self, repo: Path, content: str) -> Verdict:
        evaluator = AgenticEvaluator(MagicMock(), str(repo), max_iterations=5)
        with patch.object(evaluator.llm, "chat", return_value=_chat_response(content)):
            verdict = evaluator.evaluate({"id": "t", "title": "T", "criteria": ["c1", "c2"]})
        # The pass itself is zero-LLM: the one graded LLM call is the loop's.
        return verdict

    def test_correct_citation_passes_and_wrong_one_downgrades(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path)
        verdict_json = {
            "verdict": "COMPLETE",
            "items": [
                {
                    "criterion": "c1",
                    "status": "PASS",
                    "detail": "changed def a at src/widget.py:2",
                },
                {"criterion": "c2", "status": "PASS", "detail": "wrong src/widget.py:50"},
            ],
            "summary": "ok",
        }
        out = self._evaluate_once(repo, json.dumps(verdict_json))
        assert out.verdict == "COMPLETE"  # whole verdict never fails
        assert out.summary == "ok"
        assert out.items[0].status == "PASS"  # correct citation passes
        assert out.items[1].status == NOT_VERIFIABLE  # wrong line downgrades
        assert out.items[1].not_verifiable_reason == CITATION_UNVERIFIED_REASON
        assert out.citation_check is not None
        assert out.citation_check["checked"] == 2
        assert [u["citation"] for u in out.citation_check["unverified"]] == ["src/widget.py:50"]

    def test_docs_only_working_tree_keeps_tracked_citations_passing(self, tmp_path: Path) -> None:
        # GR-250 end-to-end: the graded change is docs-only, the judge's item
        # cites the changed doc AND a tracked-but-unchanged file — both
        # resolve against the tree, nothing downgrades, the verdict passes.
        repo = _docs_only_repo(tmp_path)
        verdict_json = {
            "verdict": "COMPLETE",
            "items": [
                {
                    "criterion": "c1",
                    "status": "PASS",
                    "detail": "docs updated in docs/note.md:2; cross-checked src/widget.py:1",
                },
            ],
            "summary": "ok",
        }
        out = self._evaluate_once(repo, json.dumps(verdict_json))
        assert out.verdict == "COMPLETE"
        assert out.items[0].status == "PASS"
        assert out.items[0].citation_downgrade_reason is None
        assert out.citation_check is not None
        assert out.citation_check["checked"] == 2
        assert out.citation_check["unverified"] == []

    def test_citation_free_verdict_is_untouched_by_the_pass(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path)
        verdict_json = {
            "verdict": "COMPLETE",
            "items": [{"criterion": "c1", "status": "PASS", "detail": "graded without citations"}],
            "summary": "ok",
        }
        out = self._evaluate_once(repo, json.dumps(verdict_json))
        assert out.citation_check is None
        assert out.items[0].status == "PASS"

    def test_run_citation_check_noops_without_a_graded_scope(self, tmp_path: Path) -> None:
        evaluator = AgenticEvaluator(MagicMock(), str(tmp_path), max_iterations=5)
        verdict = Verdict(verdict="COMPLETE", items=[_item("src/widget.py:999")])
        # No scope snapshot (no prompt was built): nothing checked, no mutation.
        assert evaluator._run_citation_check(verdict) is verdict
        assert verdict.citation_check is None
        assert verdict.items[0].status == "PASS"

    def test_run_citation_check_uses_the_scope_snapshot_when_set(self, tree: Path) -> None:
        evaluator = AgenticEvaluator(MagicMock(), str(tree), max_iterations=5)
        evaluator._citation_scope_diff_text = FULL_DIFF
        evaluator._citation_scope_changed_files = _scope()
        verdict = Verdict(verdict="COMPLETE", items=[_item("wrong src/widget.py:40")])
        out = evaluator._run_citation_check(verdict)
        assert out.items[0].status == NOT_VERIFIABLE
        assert out.citation_check["unverified"][0]["reason"] == "line_range"


# ── GR-251: fixture-narrative citations must not false-downgrade ─────────────


class TestNarrativeFixtureCitations:
    """A citation to a path absent from BOTH the diff and the tree names a
    test's temp-repo fixture (or a narrative artifact): the judge was
    DESCRIBING it, not claiming changed-product evidence, so an otherwise
    verified item keeps its status (GR-251)."""

    def test_check_citation_absent_from_both_is_diagnostic_only(self, tree: Path) -> None:
        for path in ("docs/ghost.md", "src/phantom/widget.py"):
            check = check_citation(
                _citation(path, 2),
                scan_root=str(tree),
                diff_paths=_scope(),
            )
            assert not check.verified
            assert check.reason == "narrative_path_absent"
            assert check.downgrades is False

    def test_fixture_mention_keeps_the_item_verified(self, tree: Path) -> None:
        verdict = Verdict(
            verdict="COMPLETE",
            items=[
                _item(
                    "all PROOF legs verified; the negative control "
                    "docs/ghost.md:2 and src/phantom/widget.py:2 live only in "
                    "the test's temp repo"
                )
            ],
        )
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        item = out.items[0]
        assert item.status == "PASS"  # NOT downgraded
        assert item.not_verifiable_reason is None
        assert item.citation_downgrade_reason is None
        assert item.citation_downgrade_citation is None
        # The mentions are still recorded, as diagnostics — never silently dropped.
        assert out.citation_check is not None
        assert {u["reason"] for u in out.citation_check["unverified"]} == {"narrative_path_absent"}
        assert {u["citation"] for u in out.citation_check["unverified"]} == {
            "docs/ghost.md:2",
            "src/phantom/widget.py:2",
        }

    def test_genuine_downgrade_still_downgrades_and_carries_the_why(self, tree: Path) -> None:
        verdict = Verdict(verdict="COMPLETE", items=[_item("wrong line src/widget.py:40")])
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        item = out.items[0]
        assert item.status == NOT_VERIFIABLE
        assert item.citation_downgrade_reason == "line_range"
        assert item.citation_downgrade_citation == "src/widget.py:40"

    def test_pre_existing_not_verifiable_does_not_gain_downgrade_fields(self, tree: Path) -> None:
        verdict = Verdict(
            verdict="INCOMPLETE",
            items=[_item("broken src/widget.py:40", status=NOT_VERIFIABLE)],
        )
        verdict.items[0].not_verifiable_reason = "needs a browser to settle"
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        # The GR-178 reason the judge wrote is preserved untouched; the citation
        # pass never performed the downgrade, so it never claims credit for it.
        assert out.items[0].not_verifiable_reason == "needs a browser to settle"
        assert out.items[0].citation_downgrade_reason is None
        assert out.items[0].citation_downgrade_citation is None


class TestJudgePathDowngradeSerialization:
    """GR-251: judge-path serialized items carry citation_downgrade_reason and
    the citation text when (and only when) the citation pass downgraded them."""

    def _status_dict(self, *items: VerdictItem) -> dict:
        from engine.guard_manager import Tier1Result
        from engine.judge import JudgeResult, judge_result_to_dict

        tier1 = Tier1Result(passed=True, results=[])
        tier2 = Verdict(verdict="COMPLETE", items=list(items), summary="sum")
        result = JudgeResult(task_id="t1", passed=True, tier1=tier1, tier2=tier2, verdict=tier2)
        return judge_result_to_dict("t1", "/wd", result)

    def test_downgraded_item_serializes_reason_and_citation(self, tree: Path) -> None:
        verdict = Verdict(verdict="COMPLETE", items=[_item("wrong line src/widget.py:40")])
        out = verify_verdict_citations(
            verdict, scan_root=str(tree), diff_paths=_scope(), diff_text=FULL_DIFF
        )
        d = self._status_dict(*out.items)
        assert d["items"][0]["status"] == NOT_VERIFIABLE
        assert d["items"][0]["citation_downgrade_reason"] == "line_range"
        assert d["items"][0]["citation"] == "src/widget.py:40"
        # backward compatibility: the historical keys are all still present
        assert d["items"][0]["criterion"] == "c1"
        assert d["items"][0]["detail"] == "wrong line src/widget.py:40"

    def test_non_downgraded_items_keep_the_historical_shape(self) -> None:
        d = self._status_dict(_item("clean prose, no citations"))
        assert d["items"] == [
            {"criterion": "c1", "status": "PASS", "detail": "clean prose, no citations"}
        ]
