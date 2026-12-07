# ruff: noqa: E501
"""GitHub PR review surface (GR-188).

``gitreins review pr <number-or-URL>`` turns the existing review machinery
into a PR reviewer: the PR diff (``gh pr diff``) is fed to the SAME
diff-second-pass reviewer the judge uses (engine/review_profiles.py — imported,
never forked), and the resulting findings are posted as ONE GitHub review with
INLINE comments anchored to file:line. Per-repo policy comes from the repo's
own ``.gitreins/review.yaml`` via the v1 contract machinery in
engine/review_contract.py (also imported, never forked): ``execution`` shapes
the LLM the pass runs on, ``output`` carries blocking severities and labels
into the summary body, and the previously dead ``trigger.review_new_pushes``
key gets incremental semantics — an unchanged head is skipped until the next
push (``--force`` overrides).

Persistent identity stays with the existing GR-211 finding store
(engine/review_state.py): finding fingerprints are computed and reconciled
through :class:`engine.review_state.ReviewStateStore`, so a finding dismissed
via ``gitreins review dismiss`` is never re-posted on a later PR review. The
per-PR review bookkeeping (which head was reviewed, which fingerprints were
actually posted) lives in ``.gitreins/pr-review-state.jsonl``, a runtime
artifact kept out of git by the repo's ``.gitignore``.

The GitHub surface is deliberately the ``gh`` CLI driven over ``subprocess`` —
no new network libraries; the only external process boundary in this module.
"""

from __future__ import annotations

import datetime
import errno
import fcntl
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

REVIEW_NEW_PUSHES_KEY = "review_new_pushes"
DEFAULT_REVIEW_NEW_PUSHES = True
#: Where incremental state is written (``<workdir>/.gitreins/``). The lock
#: sidecar rides the existing ``.gitreins/*.lock`` gitignore rule.
PR_STATE_FILE = "pr-review-state.jsonl"
PR_STATE_LOCK = "pr-review-state.lock"
#: How long a ``gh``/``git`` subprocess may run before this surface reports
#: an infrastructure failure instead of hanging the CLI.
SUBPROCESS_TIMEOUT_S = 180


class PrReviewError(RuntimeError):
    """A typed PR-review failure a CLI handler maps to one line + exit code."""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = int(exit_code)


def run_gh(args: list[str]) -> str:
    """Run ``gh <args>`` and return stdout; nonzero exit/timeout = PrReviewError."""
    try:
        result = subprocess.run(
            ["gh", *args],  # noqa: S607 - gh resolved via PATH by design
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PrReviewError(f"gh {args[0]} failed: {exc}") from exc
    if result.returncode:
        stderr = (result.stderr or "").strip()
        raise PrReviewError(f"gh {args[0]} failed: {stderr or f'exit {result.returncode}'}")
    return result.stdout


def _git(workdir: str, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args],  # noqa: S607 - git resolved via PATH by design
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PrReviewError(f"git {' '.join(args[:2])} failed: {exc}", 2) from exc
    if result.returncode:
        raise PrReviewError(f"git {' '.join(args[:2])} failed: {(result.stderr or '').strip()}", 2)
    return result.stdout.strip()


_SLUG_RE = re.compile(r"git(?:hub\.com|@github\.com)[:/]([^/]+?)/([^/]+?)(?:\.git)?/?$")


def _slug_from_url(url: str) -> tuple[str, str] | None:
    match = _SLUG_RE.search(url.strip())
    if not match:
        return None
    return match.group(1), match.group(2)


#: Remote-name search order: a gitreins repo may name its GitHub remote
#: ``github`` OR ``origin`` (the fleet's repos use both spellings).
PREFERRED_REMOTES = ("github", "origin")


def resolve_slug(workdir: str) -> tuple[str, str]:
    """GitHub ``owner/repo`` for *workdir*, from the repo's remote URLs."""
    for remote in PREFERRED_REMOTES:
        try:
            url = _git(workdir, "remote", "get-url", remote)
        except PrReviewError:
            continue
        slug = _slug_from_url(url)
        if slug is not None:
            return slug
    raise PrReviewError(
        "cannot resolve a GitHub owner/repository — set a `github` or `origin` "
        "remote pointing at github.com (gh auth prerequisite: `gh auth status`)",
        2,
    )


_PR_URL_RE = re.compile(r"/pulls?/(\d+)/?$")


def pr_number_from_target(target: str) -> int:
    """``<number>`` or a full pull-request URL -> the integer PR number."""
    text = str(target).strip()
    if re.fullmatch(r"\d+", text):
        return int(text)
    match = _PR_URL_RE.search(text.rstrip("/"))
    if match:
        return int(match.group(1))
    raise PrReviewError(f"not a PR number or URL: {target!r}", 2)


# ── per-repo contract loading (imports the v1 machinery — never forked) ─────


def load_repo_contract(workdir: str) -> Any:
    """Load ``.gitreins/review.yaml`` as the repo's own committed v1 contract.

    The protected/base source for a same-repo PR review is the repo's own
    HEAD: the policy that governs reviewing this repository is the policy the
    repository itself committed. Absent file -> the contract machinery's own
    defaults (``used_defaults=True``); a broken file -> one typed refusal.
    """
    from engine.review_contract import GitPolicySource, ReviewLoadContext, load_review_contract

    loaded = load_review_contract(
        ReviewLoadContext(Path(workdir), "HEAD", "HEAD", "HEAD", GitPolicySource(Path(workdir)))
    )
    errors = [d for d in loaded.diagnostics if d.severity == "error"]
    if errors:
        message = "; ".join(f"{d.code}: {d.message}" for d in errors)
        raise PrReviewError(f"review.yaml refused: {message}", 2)
    return loaded


def review_new_pushes_enabled(loaded: Any) -> bool:
    """Semantics for the previously dead ``trigger.review_new_pushes`` key.

    Search order (first declared key wins): any ``review_new_pushes`` key
    nested anywhere under the top-level ``triggers:`` block, then each enabled
    pass's ``trigger:`` block. Absent -> ``True`` (the incremental default the
    row's intent names). A non-boolean value is a typed refusal — never a
    truthiness guess.
    """

    def _scan(mapping: Any) -> Any:
        if not isinstance(mapping, dict):
            return None
        for key, value in mapping.items():
            if key == REVIEW_NEW_PUSHES_KEY:
                return value
        for value in mapping.values():
            nested = _scan(value)
            if nested is not None:
                return nested
        return None

    raw = _scan(loaded.contract.triggers.any)
    if raw is None:
        for item in loaded.contract.passes:
            if not item.enabled:
                continue
            raw = _scan(item.trigger.any)
            if raw is not None:
                break
    if raw is None:
        return DEFAULT_REVIEW_NEW_PUSHES
    if not isinstance(raw, bool):
        raise PrReviewError(
            f"review.yaml refused: trigger.{REVIEW_NEW_PUSHES_KEY} must be boolean", 2
        )
    return raw


def execution_for_run(loaded: Any) -> Any:
    """The ``execution`` block that drives this run.

    First enabled pass with any execution field set wins; otherwise an empty
    ExecutionConfig (default model, env-managed budget).
    """
    from engine.review_contract import ExecutionConfig

    for item in loaded.contract.passes:
        execution = item.execution
        if item.enabled and (
            execution.model is not None
            or execution.budget is not None
            or execution.timeout_seconds is not None
        ):
            return execution
    return ExecutionConfig()


def output_for_run(loaded: Any) -> tuple[tuple[str, ...], dict[str, Any]]:
    """``(blocking_severities, labels)`` from the first enabled pass's output.

    Missing severities fall back to the reviewer's own blocking set so the
    summary body always names what blocks; missing labels fall back to {}.
    """
    from engine.review_profiles import BLOCKING_SEVERITIES

    for item in loaded.contract.passes:
        if not item.enabled:
            continue
        output = item.output
        severities = output.blocking_severities or tuple(BLOCKING_SEVERITIES)
        return severities, dict(output.labels)
    return tuple(BLOCKING_SEVERITIES), {}


class _BudgetCappedLLM:
    """Wraps the chat client so ``execution.budget`` clamps every call."""

    def __init__(self, client: Any, max_tokens: int) -> None:
        self.client = client
        self.max_tokens = max(1, int(max_tokens))

    def chat(self, messages: list[dict[str, Any]], max_tokens: int = 131072, **kwargs: Any) -> Any:
        return self.client.chat(
            messages, max_tokens=min(int(max_tokens), self.max_tokens), **kwargs
        )


def _build_llm(execution: Any) -> Any:
    """The LLM the review pass runs on, shaped by review.yaml ``execution``.

    ``model`` selects the chat client's model; ``timeout_seconds`` pins the
    client's request timeout; ``budget`` caps every call's max_tokens (the
    second-pass reviewer requests 4096 by default; a tighter budget clamps it,
    it never widens). Overridden wholesale by tests — this is the module's
    single LLM seam.
    """
    from engine.llm import LLMClient

    client = LLMClient(model=execution.model)
    if execution.timeout_seconds is not None:
        client.request_timeout = int(execution.timeout_seconds)
    if execution.budget is not None:
        return _BudgetCappedLLM(client, int(execution.budget))
    return client


def _resolved_effort(execution: Any) -> dict[str, Any]:
    """The effort level the per-repo execution budget resolves to (recorded)."""
    from engine.review_profiles import get_profile, resolve_effort

    override: dict[str, Any] = {}
    if execution.budget is not None:
        override["max_tokens"] = int(execution.budget)
    if execution.timeout_seconds is not None:
        override["time_budget_s"] = float(execution.timeout_seconds)
    return resolve_effort(get_profile("standard"), override=override or None).to_dict()


# ── per-PR incremental state (`.gitreins/pr-review-state.jsonl`) ────────────


def _pr_state_path(workdir: str) -> str:
    return os.path.join(workdir, ".gitreins", PR_STATE_FILE)


def load_pr_entries(workdir: str, pr_number: int) -> list[dict[str, Any]]:
    """Every recorded review entry for this PR, oldest first.

    A corrupt/unreadable line degrades that ONE entry (skipped with the line
    number known via the index) rather than poisoning the whole history — the
    file is an append log, and one torn line must not disable dedupe for the
    entries that did read.
    """
    path = _pr_state_path(workdir)
    entries: list[dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8") as stream:
            for line in stream:
                text = line.strip()
                if not text:
                    continue
                try:
                    entry = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict) and entry.get("pr") == pr_number:
                    entries.append(entry)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise PrReviewError(f"pr review state unreadable: {exc}", 1) from exc
    return entries


def append_pr_entry(workdir: str, entry: dict[str, Any]) -> None:
    """Append one entry under the same locked-append discipline as the store."""
    directory = os.path.dirname(_pr_state_path(workdir))
    os.makedirs(directory, exist_ok=True)
    lock_path = os.path.join(directory, PR_STATE_LOCK)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EAGAIN):
            os.close(fd)
            raise PrReviewError(f"pr review state lock failed: {exc}", 1) from exc
        deadline = time.monotonic() + 30.0
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as retry_exc:
                if retry_exc.errno not in (errno.EACCES, errno.EAGAIN) or (
                    time.monotonic() >= deadline
                ):
                    os.close(fd)
                    raise PrReviewError(
                        f"pr review state lock failed: {retry_exc}", 1
                    ) from retry_exc
                time.sleep(0.01)
    try:
        payload = json.dumps(entry, ensure_ascii=False, sort_keys=False) + "\n"
        with open(_pr_state_path(workdir), "a", encoding="utf-8") as target:
            target.write(payload)
            target.flush()
            os.fsync(target.fileno())
    except OSError as exc:
        raise PrReviewError(f"pr review state write failed: {exc}", 1) from exc
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ── the run itself ──────────────────────────────────────────────────────────


def _fetch_pr(slug: tuple[str, str], target: str) -> dict[str, Any]:
    owner, repo = slug
    number = pr_number_from_target(target)
    fields = "number,headRefOid,baseRefName,headRefName,title"
    raw = run_gh(["pr", "view", str(number), "-R", f"{owner}/{repo}", "--json", fields])
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PrReviewError(f"gh pr view returned unparseable JSON: {exc}") from exc
    known = {"number", "headRefOid", "baseRefName", "headRefName", "title"}
    missing = known - set(data)
    if missing:
        raise PrReviewError(f"gh pr view is missing fields: {sorted(missing)}", 2)
    return {
        "number": int(data["number"]),
        "head_sha": str(data["headRefOid"]).lower(),
        "base_branch": str(data["baseRefName"]),
        "head_branch": str(data["headRefName"]),
        "title": str(data["title"]),
    }


def _fetch_pr_diff(slug: tuple[str, str], pr_number: int) -> str:
    owner, repo = slug
    diff = run_gh(["pr", "diff", str(pr_number), "-R", f"{owner}/{repo}"])
    if not diff.strip():
        raise PrReviewError(f"PR {pr_number} has an empty diff; there is nothing to review", 1)
    return diff


def _summary_body(
    pr: dict[str, Any],
    summary: str,
    findings_count: int,
    skipped: list[dict[str, Any]],
    blocking: tuple[str, ...],
    labels: dict[str, Any],
    config_source: str,
) -> str:
    lines = [
        f"**GitReins review** — {pr['title']} (#{pr['number']}) @ `{pr['head_sha'][:12]}`",
        "",
        summary or f"Review completed; {findings_count} inline finding(s) below.",
        "",
        f"Blocking severities: {', '.join(blocking) if blocking else '(none configured)'}",
        f"Labels: {', '.join(f'{k}={v}' for k, v in labels.items()) if labels else '(none)'}",
        f"Config: {config_source}",
    ]
    if skipped:
        reasons = sorted({str(item.get("reason", "suppressed")) for item in skipped})
        lines += [
            "",
            f"Suppressed {len(skipped)} previously-posted/dismissed finding(s) "
            f"({', '.join(reasons)}).",
        ]
    return "\n".join(lines)


def _comment_body(fingerprint: str, finding: dict[str, Any]) -> str:
    """The exact finding text the pipeline produced, as an inline body."""
    lines = [
        f"**{finding['severity']}** · `{finding['category']}` — {finding['detection']}",
        "",
    ]
    if str(finding.get("detail") or "").strip():
        lines.append(str(finding["detail"]))
        lines.append("")
    lines.append(f"<!-- gitreins finding {fingerprint} -->")
    return "\n".join(lines)


def _inline_comment(fingerprint: str, finding: dict[str, Any]) -> dict[str, Any]:
    anchor: dict[str, Any] = {
        "path": str(finding["file"]),
        "body": _comment_body(fingerprint, finding),
    }
    line = finding.get("line", 0)
    if isinstance(line, bool) or not isinstance(line, int) or line < 0:
        line = 0
    if line > 0:
        anchor["line"] = line
        anchor["side"] = "RIGHT"
    else:
        anchor["subject_type"] = "FILE"
    return anchor


def _post_argv(
    slug: tuple[str, str],
    pr_number: int,
    summary_body: str,
    comments: list[dict[str, Any]],
) -> list[str]:
    """The exact ``gh api`` argv that posts one COMMENT review."""
    owner, repo = slug
    argv = [
        "api",
        f"repos/{owner}/{repo}/pulls/{pr_number}/reviews",
        "-f",
        "event=COMMENT",
        "-f",
        f"body={summary_body}",
    ]
    for comment in comments:
        argv += ["-f", f"comments[][path]={comment['path']}"]
        if "line" in comment:
            argv += ["-f", f"comments[][side]={comment.get('side', 'RIGHT')}"]
            argv += ["-f", f"comments[][line]={comment['line']}"]
        else:
            argv += ["-f", "comments[][subject_type]=FILE"]
        argv += ["-f", f"comments[][body]={comment['body']}"]
    return argv


def review_fingerprint(finding: dict[str, Any]) -> str:
    """The GR-211 finding identity for one PR finding (via the public API)."""
    from engine.review_state import finding_fingerprint, finding_parts

    file, header, body = finding_parts(finding)
    return finding_fingerprint(file, header, body)


def run_pr_review(
    workdir: str,
    target: str,
    *,
    dry_run: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """One ``gitreins review pr`` invocation.

    Prints the skip line (exit 0) when the head is unchanged and
    ``review_new_pushes`` is on; otherwise drives the existing second-pass
    reviewer over the PR diff, reconciles findings through the GR-211 store,
    posts one inline COMMENT review, and appends the per-PR state entry.
    """
    from engine.review_profiles import (
        MAX_SECOND_PASS_FINDINGS,
        SecondPassReviewer,
        diff_scope_files,
    )
    from engine.review_state import ReviewStateError, ReviewStateStore

    slug = resolve_slug(workdir)
    pr = _fetch_pr(slug, target)
    loaded = load_repo_contract(workdir)
    incremental = review_new_pushes_enabled(loaded)
    entries = load_pr_entries(workdir, pr["number"])
    if entries:
        stored_head = str(entries[-1].get("head_sha") or "")
    else:
        stored_head = ""
    if incremental and not force and stored_head == pr["head_sha"]:
        print(
            f"PR {pr['number']}: no new push since last review "
            f"({pr['head_sha']}); skipping (review_new_pushes=true)"
        )
        return {"posted": False, "skipped": "unchanged_head", "pr": pr["number"]}

    diff = _fetch_pr_diff(slug, pr["number"])
    execution = execution_for_run(loaded)
    llm = _build_llm(execution)
    reviewer = SecondPassReviewer(llm, workdir, max_findings=MAX_SECOND_PASS_FINDINGS)
    result = reviewer.review(diff_text=diff)
    if result.error:
        raise PrReviewError(f"second-pass review failed: {result.error}", 1)
    findings = [finding.to_dict() for finding in result.findings]
    scope_files = diff_scope_files(diff)

    store = ReviewStateStore(workdir)
    try:
        state_result = store.reconcile_and_save(
            findings, scope_files=scope_files, max_findings=max(1, len(findings))
        )
    except ReviewStateError as exc:
        raise PrReviewError(f"finding state reconcile failed: {exc}", 1) from exc
    if state_result.state_error:
        raise PrReviewError(f"finding state reconcile failed: {state_result.state_error}", 1)
    dismissed = {
        record.fingerprint for record in state_result.state.findings if record.status == "DISMISSED"
    }
    posted_before = {
        fingerprint
        for entry in entries
        for fingerprint in (entry.get("posted_fingerprints") or [])
        if isinstance(fingerprint, str)
    }

    comments: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    posted_now: list[str] = []
    for finding in findings:
        fingerprint = review_fingerprint(finding)
        if fingerprint in dismissed:
            skipped.append(
                {
                    "fingerprint": fingerprint,
                    "file": finding.get("file", ""),
                    "line": finding.get("line", 0),
                    "reason": "dismissed",
                }
            )
            continue
        if fingerprint in posted_before:
            skipped.append(
                {
                    "fingerprint": fingerprint,
                    "file": finding.get("file", ""),
                    "line": finding.get("line", 0),
                    "reason": "already_posted",
                }
            )
            continue
        comments.append(_inline_comment(fingerprint, finding))
        posted_now.append(fingerprint)

    blocking, labels = output_for_run(loaded)
    has_review_yaml = os.path.isfile(os.path.join(workdir, ".gitreins", "review.yaml"))
    config_source = (
        ".gitreins/review.yaml @ HEAD" if has_review_yaml else "built-in defaults (no review.yaml)"
    )
    summary_body = _summary_body(
        pr, result.summary, len(comments), skipped, blocking, labels, config_source
    )
    argv = _post_argv(slug, pr["number"], summary_body, comments)
    payload = {
        "pr": pr["number"],
        "title": pr["title"],
        "head_sha": pr["head_sha"],
        "event": "COMMENT",
        "summary_body": summary_body,
        "comments": comments,
        "skipped": skipped,
        "blocking_severities": list(blocking),
        "labels": {str(k): v for k, v in labels.items()},
        "execution": {
            "model": execution.model,
            "budget": execution.budget,
            "timeout_seconds": execution.timeout_seconds,
            "tools": list(execution.tools),
        },
        "resolved_effort": _resolved_effort(execution),
        "config_source": config_source,
        "posted": not dry_run,
        "dry_run": bool(dry_run),
        "gh_argv": argv,
    }

    reviewed_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    if dry_run:
        # Print first, then persist: the dry run records the SAME head it
        # reviewed, so a later real run against the same head is idempotent.
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        append_pr_entry(
            workdir,
            {
                "pr": pr["number"],
                "head_sha": pr["head_sha"],
                "reviewed_at": reviewed_at,
                "posted_fingerprints": [],
            },
        )
        return payload

    run_gh(argv)
    append_pr_entry(
        workdir,
        {
            "pr": pr["number"],
            "head_sha": pr["head_sha"],
            "reviewed_at": reviewed_at,
            "posted_fingerprints": posted_now,
        },
    )
    print(
        f"PR {pr['number']}: posted review — {len(comments)} inline comment(s) "
        f"({len(posted_now)} new finding(s), {len(skipped)} suppressed)"
    )
    payload["posted_fingerprints"] = posted_now
    return payload
