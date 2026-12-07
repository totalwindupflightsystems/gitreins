"""PR reviewer surface tests (GR-188).

ch:trace row=GR-188 spec=.coding-hermes/board/tasks.jsonl#GR-188 wave=none:serial test=tests/test_pr_review.py doc=docs/pr-review.md evidence=tests/test_pr_review.py witness=none:worker-local verdict=none:foreman-pending commit=none:worker-sha memory=none:unwritten

No network anywhere: the ONLY two external surfaces — the ``gh`` subprocess
and the chat client — are stubbed at the module's seams (``engine.pr_review.run_gh``
and ``engine.pr_review._build_llm``). The review machinery itself (SecondPassReviewer,
ReviewStateStore, review_contract loading via real git) runs for real.
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import gitreins.cli as cli_mod
from engine.review_state import HumanReviewDecision, ReviewStateStore, review_state_path


# ── fixtures ────────────────────────────────────────────────────────────────

PR_HEAD = "1111111111111111111111111111111111111111"
PUSHED_HEAD = "2222222222222222222222222222222222222222"
PR_VIEW_JSON = {
    "number": 7,
    "headRefOid": PR_HEAD,
    "baseRefName": "main",
    "headRefName": "feature",
    "title": "Add a widget",
}
PR_DIFF = """diff --git a/engine/widget.py b/engine/widget.py
index 1111111..2222222 100644
--- a/engine/widget.py
+++ b/engine/widget.py
@@ -1,2 +1,3 @@
 def widget():
-    return 1
+    return 2
+    return 3
"""


FINDING_A = {
    "severity": "high",
    "file": "engine/widget.py",
    "line": 3,
    "detection": "unreachable return after `return 2`",
    "detail": "line 3 can never execute.",
    "category": "bugs",
}
FINDING_B = {
    "severity": "medium",
    "file": "engine/widget.py",
    "line": 0,
    "detection": "missing failure-path test for widget()",
    "detail": "No test covers the raise path.",
    "category": "tests",
}


class FakeGh:
    """The stub ``gh`` subprocess runner: records calls, answers from a script."""

    def __init__(self, head_sha: str = PR_HEAD) -> None:
        self.calls: list[list[str]] = []
        self.head_sha = head_sha

    def __call__(self, args: list[str]) -> str:
        self.calls.append(list(args))
        if args[:2] == ["pr", "view"]:
            return json.dumps(dict(PR_VIEW_JSON, headRefOid=self.head_sha))
        if args[:2] == ["pr", "diff"]:
            return PR_DIFF
        if args[:1] == ["api"]:
            return ""
        raise AssertionError(f"unexpected gh call: {args}")

    def post_calls(self) -> list[list[str]]:
        """The recorded ``gh api repos/<slug>/pulls/<n>/reviews`` argv lists."""
        return [call for call in self.calls if call[:1] == ["api"]]

    def diff_calls(self) -> list[list[str]]:
        return [call for call in self.calls if call[:2] == ["pr", "diff"]]


class FakeLLMReply:
    def __init__(self, content: str) -> None:
        self.content = content


def findings_json(*findings: dict[str, Any]) -> str:
    return json.dumps({"findings": list(findings), "summary": "One real defect found."})


class FakeLLM:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[Any] = []

    def chat(self, messages: list[dict[str, Any]], **_kwargs: Any) -> FakeLLMReply:
        self.calls.append(messages)
        return FakeLLMReply(self.reply)


def git(cwd: Path, *args: str) -> None:
    subprocess.run(  # noqa: S607
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway checkout with one commit (HEAD must exist for review.yaml)."""
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "bot@example.com")
    git(tmp_path, "config", "user.name", "PR Bot")
    # The gh-surface seam needs a GitHub remote to resolve owner/repo from.
    git(tmp_path, "remote", "add", "github", "https://github.com/acme/widgets.git")
    widget = tmp_path / "engine" / "widget.py"
    widget.parent.mkdir()
    widget.write_text("def widget():\n    return 2\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "init")
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture()
def stubs(repo: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stub the two external surfaces and record the execution they receive."""
    fake_gh = FakeGh()
    fake_llm = FakeLLM(findings_json(FINDING_A, FINDING_B))
    executions: list[Any] = []

    def build(execution: Any) -> FakeLLM:
        executions.append(execution)
        return fake_llm

    monkeypatch.setattr("engine.pr_review.run_gh", fake_gh)
    monkeypatch.setattr("engine.pr_review._build_llm", build)
    return {"gh": fake_gh, "llm": fake_llm, "executions": executions}


def run_cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> tuple[int, str, str]:
    """Invoke `gitreins <args>` in-process; return (exit_code, stdout, stderr).

    Must receive the SAME monkeypatch instance the ``stubs`` fixture used, so
    the submodule stubs stay installed for the duration of the CLI call.
    """
    out, err = io.StringIO(), io.StringIO()
    argv_backup = sys.argv
    sys.argv = ["gitreins", *args]
    code: Any = 0
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli_mod.main()
            except SystemExit as exc:
                code = exc.code if exc.code is not None else 0
    finally:
        sys.argv = argv_backup
    return int(code), out.getvalue(), err.getvalue()


def test_help() -> None:
    out, err = io.StringIO(), io.StringIO()
    argv_backup = sys.argv
    sys.argv = ["gitreins", "review", "pr", "--help"]
    code: Any = 0
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli_mod.build_parser().parse_args(["review", "pr", "--help"])
            except SystemExit as exc:
                code = exc.code
    finally:
        sys.argv = argv_backup
    assert int(code) == 0
    assert "--dry-run" in out.getvalue()
    assert "--force" in out.getvalue()
    assert not err.getvalue()


# ── 2. dry-run payload ──────────────────────────────────────────────────────


def test_dry_run_payload(repo: Path, stubs: dict[str, Any], capsys: pytest.CaptureFixture) -> None:
    from engine.pr_review import load_pr_entries, run_pr_review

    payload = run_pr_review(str(repo), "7", dry_run=True)
    captured = capsys.readouterr()
    # The exact payload is printed to stdout as JSON, and posts nothing.
    printed = json.loads(captured.out)
    assert printed == payload
    assert printed["posted"] is False
    assert printed["event"] == "COMMENT"
    comment_a = next(entry for entry in printed["comments"] if entry.get("line") == 3)
    assert comment_a["path"] == "engine/widget.py"
    assert comment_a["side"] == "RIGHT"
    assert "high" in comment_a["body"]
    comment_b = next(entry for entry in printed["comments"] if entry.get("subject_type") == "FILE")
    assert comment_b["path"] == "engine/widget.py"
    # The post argv it would run is carried in the payload itself.
    assert printed["gh_argv"][:4] == [
        "api",
        "repos/acme/widgets/pulls/7/reviews",
        "-f",
        "event=COMMENT",
    ]
    assert stubs["gh"].post_calls() == []
    # Finding state IS persisted (GR-211 store) ...
    state = json.loads(Path(review_state_path(str(repo))).read_text(encoding="utf-8"))
    assert state["run"] == 1
    assert len(state["findings"]) == 2
    # ... and so is the per-PR entry (dry run then real run is idempotent).
    pr_entries = load_pr_entries(str(repo), 7)
    assert len(pr_entries) == 1
    assert pr_entries[0]["head_sha"] == PR_HEAD
    assert pr_entries[0]["posted_fingerprints"] == []


# ── 3. unchanged head skips ─────────────────────────────────────────────────


def test_unchanged_head_skips(
    repo: Path, stubs: dict[str, Any], capsys: pytest.CaptureFixture
) -> None:
    from engine.pr_review import run_pr_review

    run_pr_review(str(repo), "7")
    capsys.readouterr()
    posted_after_first = len(stubs["gh"].post_calls())
    diffs_before = len(stubs["gh"].diff_calls())
    result = run_pr_review(str(repo), "7")
    captured = capsys.readouterr()
    assert result == {"posted": False, "skipped": "unchanged_head", "pr": 7}
    assert (
        f"no new push since last review ({PR_HEAD}); skipping (review_new_pushes=true)"
        in captured.out
    )
    assert len(stubs["gh"].post_calls()) == posted_after_first
    # The skip path consumed nothing beyond the `gh pr view` — no diff, no post.
    assert len(stubs["gh"].diff_calls()) == diffs_before


def test_unchanged_head_skip_via_cli_exits_zero(
    repo: Path, stubs: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from engine.pr_review import run_pr_review

    run_pr_review(str(repo), "7")
    code, out, _err = run_cli(monkeypatch, "review", "pr", "7")
    assert code == 0
    assert "skipping (review_new_pushes=true)" in out
    assert len(stubs["gh"].post_calls()) == 1


def test_force_overrides_unchanged_head(
    repo: Path, stubs: dict[str, Any], capsys: pytest.CaptureFixture
) -> None:
    from engine.pr_review import run_pr_review

    run_pr_review(str(repo), "7")
    capsys.readouterr()
    result = run_pr_review(str(repo), "7", force=True)
    capsys.readouterr()
    assert result["posted"] is True
    # The re-review suppressed the already-posted fingerprint instead of reposting.
    assert len(stubs["gh"].post_calls()) == 2
    assert {entry["reason"] for entry in result["skipped"]} >= {"already_posted"}


# ── 4. new push reviews, only new fingerprints post ─────────────────────────


def test_new_push_reviews(repo: Path, stubs: dict[str, Any], capsys: pytest.CaptureFixture) -> None:
    from engine.pr_review import load_pr_entries, run_pr_review, review_fingerprint

    stubs["llm"].reply = findings_json(FINDING_A)  # run 1 posts FINDING_A only
    first = run_pr_review(str(repo), "7")
    capsys.readouterr()
    fp_a = review_fingerprint(FINDING_A)
    first_bodies = " ".join(comment["body"] for comment in first["comments"])
    assert fp_a in first_bodies

    stubs["gh"].head_sha = PUSHED_HEAD
    stubs["llm"].reply = findings_json(FINDING_A, FINDING_B)  # push surfaces a new finding
    second = run_pr_review(str(repo), "7")
    capsys.readouterr()
    assert second["posted"] is True
    second_bodies = " ".join(comment["body"] for comment in second["comments"])
    assert fp_a not in second_bodies  # already posted on run 1
    assert len(second["comments"]) == 1  # only FINDING_B (the unposted fingerprint) posted
    skipped_reasons = {entry["reason"] for entry in second["skipped"]}
    assert skipped_reasons == {"already_posted"}
    entries = load_pr_entries(str(repo), 7)
    assert entries[-1]["head_sha"] == PUSHED_HEAD
    assert len(entries[-1]["posted_fingerprints"]) == 1
    assert entries[-1]["posted_fingerprints"][0] != fp_a
    assert len(stubs["gh"].post_calls()) == 2  # one post per run


def test_execution_reaches_the_review_run(
    repo: Path, stubs: dict[str, Any], tmp_path_factory: pytest.TempPathFactory
) -> None:
    """review.yaml execution flows into the LLM the pass runs on (brief C)."""
    from engine.pr_review import run_pr_review

    contract = (
        "version: 1\n"
        "policy_source:\n  ref: base\n  require_protected_ref: true\n"
        "  allow_pr_override: false\n"
        "inheritance:\n"
        "  layers: [defaults, organization, repository, path_overlays]\n"
        "  merge:\n    scalar: override\n    maps: deep_merge\n"
        "    lists:\n      instructions: append\n      passes: append\n"
        "      ignores: union\n      include_paths: intersect\n"
        "      exclude_paths: union\n"
        "  conflict: deny_and_report\n"
        "organization: {}\nrepository: {}\n"
        "paths: {}\n"
        "passes:\n"
        "  - id: pr-review\n"
        "    enabled: true\n"
        "    execution:\n"
        "      model: review-model-from-yaml\n"
        "      budget: 512\n"
        "      timeout_seconds: 45\n"
        "    output:\n"
        "      blocking_severities: [critical, high]\n"
        "      labels:\n        pr-review: bot\n"
        "triggers:\n  automatic:\n    review_new_pushes: false\n"
    )
    path = repo / ".gitreins" / "review.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(contract, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "review config")
    payload = run_pr_review(str(repo), "7")
    execution = stubs["executions"][0]
    assert execution.model == "review-model-from-yaml"
    assert execution.budget == 512
    assert execution.timeout_seconds == 45
    assert payload["execution"]["model"] == "review-model-from-yaml"
    assert payload["resolved_effort"]["max_tokens"] == 512
    assert payload["resolved_effort"]["time_budget_s"] == 45.0
    # output block reaches the summary body
    assert "Blocking severities: critical, high" in payload["summary_body"]
    assert "pr-review=bot" in payload["summary_body"]
    assert payload["config_source"] == ".gitreins/review.yaml @ HEAD"


# ── 5. dismissed findings never re-post ─────────────────────────────────────


def test_dismissed_not_reposted(
    repo: Path, stubs: dict[str, Any], capsys: pytest.CaptureFixture
) -> None:
    from engine.pr_review import run_pr_review, review_fingerprint

    stubs["llm"].reply = findings_json(FINDING_A)  # run 1 posts FINDING_A only
    run_pr_review(str(repo), "7")
    capsys.readouterr()
    fp_a = review_fingerprint(FINDING_A)
    store = ReviewStateStore(str(repo))
    result = store.dismiss(HumanReviewDecision(fp_a, "dismiss", "maintainer", "won't fix"))
    assert result.state_error is None
    stubs["gh"].head_sha = PUSHED_HEAD
    stubs["llm"].reply = findings_json(FINDING_A, FINDING_B)  # push re-reports A + new B
    second = run_pr_review(str(repo), "7")
    capsys.readouterr()
    suppressed = next(entry for entry in second["skipped"] if entry["fingerprint"] == fp_a)
    assert suppressed["reason"] == "dismissed"
    # The dismissed finding reaches neither the inline comments nor the gh argv.
    assert all(fp_a not in comment["body"] for comment in second["comments"])
    assert all(fp_a not in element for element in stubs["gh"].post_calls()[-1])
    # The UNDISMISSED new finding still posted.
    assert len(second["comments"]) == 1


# ── 6. review.yaml semantics: the dead key reaches the code path ────────────


def test_review_yaml_semantics_allows_unchanged_head_rereview(
    repo: Path, stubs: dict[str, Any], capsys: pytest.CaptureFixture
) -> None:
    """With trigger.review_new_pushes=false the SAME head is re-reviewed.

    This is the dead-key kill: without the key reaching this code path, the
    default (true) would skip the unchanged head and this test would fail.
    """
    from engine.pr_review import load_pr_entries, run_pr_review

    contract = (
        "version: 1\n"
        "policy_source:\n  ref: base\n  require_protected_ref: true\n"
        "  allow_pr_override: false\n"
        "inheritance:\n"
        "  layers: [defaults, organization, repository, path_overlays]\n"
        "  merge:\n    scalar: override\n    maps: deep_merge\n"
        "    lists:\n      instructions: append\n      passes: append\n"
        "      ignores: union\n      include_paths: intersect\n"
        "      exclude_paths: union\n"
        "  conflict: deny_and_report\n"
        "organization: {}\nrepository: {}\n"
        "paths: {}\n"
        "passes:\n  - id: pr-review\n    enabled: true\n"
        "triggers:\n  automatic:\n    review_new_pushes: false\n"
    )
    path = repo / ".gitreins" / "review.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(contract, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "review config")

    run_pr_review(str(repo), "7")
    capsys.readouterr()
    diffs_after_first = len(stubs["gh"].diff_calls())
    second = run_pr_review(str(repo), "7")  # SAME head, key says re-review
    capsys.readouterr()
    # The payload shape is the one a real re-review produced — not the skip dict.
    assert isinstance(second.get("skipped"), list)
    assert second["posted"] is True
    # The diff was fetched again and a (second) review was posted.
    assert len(stubs["gh"].diff_calls()) == diffs_after_first + 1
    assert len(stubs["gh"].post_calls()) == 2
    entries = load_pr_entries(str(repo), 7)
    assert len(entries) == 2
    assert entries[-1]["head_sha"] == PR_HEAD == entries[0]["head_sha"]


def test_review_yaml_semantics_default_is_true(
    repo: Path, stubs: dict[str, Any], capsys: pytest.CaptureFixture
) -> None:
    """No review.yaml at all -> review_new_pushes defaults to True (skip)."""
    from engine.pr_review import run_pr_review

    assert not (repo / ".gitreins" / "review.yaml").exists()
    run_pr_review(str(repo), "7")
    capsys.readouterr()
    result = run_pr_review(str(repo), "7")
    capsys.readouterr()
    assert result == {"posted": False, "skipped": "unchanged_head", "pr": 7}
