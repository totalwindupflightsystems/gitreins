"""
Judge Orchestrator — Runs the evaluation pipeline.

Now delegate to the Pipeline engine for configurable multi-stage evaluation.
"""

import copy
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable, cast

from engine.auger_packet import PacketValidationError, TaskPacketAdapter
from engine.eval_cap import EvalCap
from engine.evaluator import (
    EVALUATOR_TOOLS,
    AgenticEvaluator,
    NotReviewed,
    Verdict,
    VerdictItem,
)
from engine.guard_manager import GuardManager

# Tier1Result is imported from its DEFINING module: --strict mypy's
# no_implicit_reexport rejects the guard_manager re-export path, and
# engine.types is where the class actually lives. Runtime identity is
# unchanged — guard_manager itself imports this same object from engine.types.
from engine.llm import LLMClient
from engine.pipeline import Pipeline, degradation_warning, load_pipeline_config
from engine.review_contract import (
    GitPolicySource,
    ReviewLoadContext,
    criterion_outcomes_from_coverage,
    enforce_verdict_contract,
    load_review_contract,
    resolve_review_policy,
)
from engine.task_manager import Task
from engine.types import GuardResult, Tier1Result

# GR-217: the ONE fence producer lives in engine.untrusted; judge.py keeps
# the import surface here (engine.untrusted has no dependency on judge/evaluator,
# so the evaluator can consume the same helper without an import cycle).
from engine.untrusted import fence_untrusted  # noqa: F401 - re-export
from engine.usage import provenance_fields

logger = logging.getLogger("gitreins.judge")

# REVIEW-GITREINS-030: the public verdict keys naming WHO judged a tier2 run.
# The VALUES come from engine.usage.provenance_fields() (the single producer —
# never re-implemented here); this tuple only fixes the schema the judge stamps
# into its result dict and verdict.json. Sources, never key material or URLs.
_PROVENANCE_KEYS = ("model", "base_url_source", "api_key_source")


def _judge_provenance(llm: object) -> dict[str, Any]:
    """Credential-free identity of the judge's own LLM client, or ``{}``.

    REVIEW-GITREINS-030: delegates to :func:`engine.usage.provenance_fields`
    (one producer for the usage row AND the verdict), keeps only the three
    public schema keys, and drops empty values so a client without identity
    attributes leaves every downstream shape untouched (absent, not null).
    """
    fields = provenance_fields(llm)
    kept: dict[str, Any] = {}
    for key in _PROVENANCE_KEYS:
        value = fields.get(key)
        if isinstance(value, str) and value:
            kept[key] = value
    return kept


_PANEL_CRITERIA = {
    "security": "Security: assess vulnerabilities introduced by this change",
    "trace": "Trace: assess realistic failure modes introduced by this change",
}


def _subagents_config_error(
    judge_subagents: Any,
    judge_panel: Any,
    known_tools: set[str],
) -> str | None:
    """GR-207: validate the ``judge_subagents`` config, fail closed.

    Returns a fail-closed reason string, or None when the config is absent or
    valid. Validity: a mapping of panel role -> mapping with exactly one
    ``tools`` key, naming non-empty tool-name strings that exist in the
    evaluator's tool set (``EVALUATOR_TOOLS``). A configured ``judge_panel``
    must already exist — the allowlists attach to it and nothing else; no
    fallback roles are invented and a malformed entry can never pass.
    """
    if not isinstance(judge_subagents, dict):
        return "Invalid judge_subagents: expected a mapping of role -> {tools: [...]} (GR-207)"
    panel_roles = judge_panel if isinstance(judge_panel, list) else []
    if not panel_roles:
        return "Invalid judge_subagents: configured without a valid judge_panel (GR-207)"
    for role, spec in judge_subagents.items():
        if not isinstance(role, str) or role not in panel_roles:
            return (
                f"Invalid judge_subagents: unknown role {role!r} "
                f"(panel roles are {sorted(panel_roles)}) (GR-207)"
            )
        if not isinstance(spec, dict):
            return (
                f"Invalid judge_subagents[{role}]: expected a mapping with a 'tools' key (GR-207)"
            )
        extra = sorted(str(key) for key in set(spec) - {"tools"})
        if extra:
            return (
                f"Invalid judge_subagents[{role}]: unexpected key(s) {extra}; "
                f"only 'tools' is supported (GR-207)"
            )
        tools = spec.get("tools")
        if (
            not isinstance(tools, list)
            or not tools
            or any(not isinstance(name, str) or not name for name in tools)
        ):
            return (
                f"Invalid judge_subagents[{role}]: 'tools' must be a non-empty "
                f"list of tool-name strings (GR-207)"
            )
        unknown = [name for name in tools if name not in known_tools]
        if unknown:
            return (
                f"Invalid judge_subagents[{role}]: unknown tool name(s) {unknown}; "
                f"known evaluator tools are {sorted(known_tools)} (GR-207)"
            )
    return None


def run_judge_panel(
    evaluator: AgenticEvaluator,
    task: dict[str, Any],
    judge_panel: Any,
    evaluator_factory: Callable[..., AgenticEvaluator],
    judge_subagents: Any = None,
) -> Verdict:
    """Run isolated concern evaluations before the existing coverage gate.

    An absent or empty list retains the original evaluator call. Other invalid
    configurations and missing/indeterminate member grades fail closed.

    GR-207: ``judge_subagents`` is an additive mapping of panel role ->
    ``{"tools": [...]}`` giving that member a per-sub-judge tool allowlist.
    Known tools come from ``EVALUATOR_TOOLS``; the fan-out stays strictly
    depth-1 — members never see the subagent config and every member is a
    plain evaluate() run, so no panel can recursively spawn another panel.
    """
    if judge_panel is None or judge_panel == []:
        if judge_subagents:
            # Fail closed: an allowlist keyed on panel roles with no panel to
            # attach to is malformed config, not a no-op.
            reason = "Invalid judge_subagents: configured without a valid judge_panel (GR-207)"
            return Verdict(
                "NOT_VERIFIABLE", [VerdictItem("judge panel", "NOT_VERIFIABLE", reason)], reason
            )
        return evaluator.evaluate(task)
    if (
        not isinstance(judge_panel, list)
        or any(
            not isinstance(role, str) or role not in {"criteria", "security", "trace"}
            for role in judge_panel
        )
        or len(set(judge_panel)) != len(judge_panel)
        or "criteria" not in judge_panel
    ):
        reason = "Invalid judge_panel: expected unique roles including criteria"
        return Verdict(
            "NOT_VERIFIABLE", [VerdictItem("judge panel", "NOT_VERIFIABLE", reason)], reason
        )

    allowlists: dict[str, frozenset[str]] = {}
    if judge_subagents not in (None, {}):
        subagents_reason = _subagents_config_error(
            judge_subagents,
            judge_panel,
            {t["function"]["name"] for t in EVALUATOR_TOOLS},  # type: ignore[index]
        )
        if subagents_reason is not None:
            return Verdict(
                "NOT_VERIFIABLE",
                [VerdictItem("judge panel", "NOT_VERIFIABLE", subagents_reason)],
                subagents_reason,
            )
        allowlists = {
            role: frozenset(spec["tools"])
            for role, spec in cast("dict[str, dict[str, Any]]", judge_subagents).items()
        }

    from engine.gate import verdict_is_passing

    items: list[VerdictItem] = []
    summaries: list[str] = []
    failure_modes = []
    uncertain = False
    timeout = False
    for index, role in enumerate(judge_panel):
        scoped = copy.deepcopy(task)
        if role != "criteria":
            scoped["criteria"] = [_PANEL_CRITERIA[role]]
        # GR-207 depth-1: a panel member never sees the subagent config. The
        # member's evaluate() is a single flat run; anything nested under this
        # key is the parent panel's concern, not the member's.
        scoped.pop("judge_subagents", None)
        scoped["_overlay_instructions"] = tuple(scoped.get("_overlay_instructions", ())) + (
            f"Panel role: {role}. Evaluate only this role's assigned criteria; "
            "do not grade other panel concerns.",
        )
        member_allowlist = allowlists.get(role)
        try:
            # GR-207: the first member keeps the prebuilt evaluator only when
            # it has no allowlist; a role with an allowlist is always built
            # through the factory so the config reaches its constructor. The
            # kwarg rides only on the allowlisted path — zero-arg factories
            # on the historical path stay untouched.
            if member_allowlist is None:
                member_evaluator = evaluator if index == 0 else evaluator_factory()
            else:
                member_evaluator = evaluator_factory(tool_allowlist=member_allowlist)
            member = member_evaluator.evaluate(scoped)
            summaries.append(f"{role}: {member.summary}")
            items.extend(member.items)
            failure_modes.extend(member.failure_modes)
            timed_out = member.outcome == "timeout"
            timeout = timeout or timed_out
            # INCOMPLETE can legitimately carry a concrete FAIL, but missing,
            # unknown or timed-out grades must never turn into a pass.
            valid = member.verdict in {"COMPLETE", "INCOMPLETE"}
            statuses = [item.status for item in member.items]
            from engine.gate import check_coverage

            coverage = check_coverage(member, scoped.get("criteria"))
            if (
                timed_out
                or not valid
                or not statuses
                or coverage.ungraded
                or any(status not in {"PASS", "FAIL"} for status in statuses)
            ):
                raise ValueError("member did not produce a complete, determinate grade")
        except Exception as exc:
            uncertain = True
            timeout = timeout or isinstance(exc, TimeoutError)
            reason = f"{role} panel member not verifiable: {type(exc).__name__}: {exc}"
            summaries.append(reason)
            items.append(VerdictItem(f"panel {role}", "NOT_VERIFIABLE", reason))
    verdict = Verdict(
        "NOT_VERIFIABLE" if uncertain else "COMPLETE",
        items,
        "\n".join(summaries),
        failure_modes=failure_modes,
        outcome="timeout" if timeout else None,
    )
    if not uncertain and not verdict_is_passing(verdict, task.get("criteria")):
        verdict.verdict = "INCOMPLETE"
    return verdict


class Judge:
    """Run the evaluation pipeline against a task."""

    def __init__(
        self,
        llm: LLMClient,
        workdir: str = ".",
        guard_config: dict[str, Any] | None = None,
        eval_cap: "str | EvalCap | None" = None,
        scope: str = "staged",
        *,
        scan_root: str | None = None,
        grade_full_tree: bool = True,
        persist_log: bool = True,
        persist_telemetry: bool = True,
        persist_review_state: bool = True,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        self.workdir = workdir
        self.llm = llm
        self.guard_config = guard_config or {}
        # Change scope (EVID-002) for the Tier 1 guard this judge runs: the
        # judge's tier-1 step grades the SAME change set the guard would, so
        # `judge --scope working-tree` and `guard --scope working-tree` agree.
        # Default "staged" keeps every existing caller's semantics.
        self.scope = scope
        # EVID-003: `persist_log=False` (the ephemeral judge) keeps the tier-1
        # guard from writing its DF-018 run log inside the judged repository,
        # and `persist_telemetry=False` keeps the pipeline's ai_eval step from
        # appending to `.gitreins/usage.jsonl` there. Keyword-only and both
        # defaulting True so no existing caller changes.
        self.persist_log = persist_log
        self.persist_telemetry = persist_telemetry
        self.persist_review_state = persist_review_state
        self.scan_root = scan_root or workdir
        # GR-218 / SCHED-GAP-1753: a judge run grades the DELIVERED tree, not
        # the index. `gitreins task complete` and the worktree judge path both
        # judge an ALREADY-COMMITTED change, so their index is empty — with the
        # historical default the tier-1 lanes fell back to "no staged files"
        # SKIPs and the run printed PASS (DEGRADED) over a tree that was never
        # linted or tested: a phantom pass of exactly the class DF-GITREINS-POC-42
        # fixed for the Go lanes under --full. `grade_full_tree=True` is the
        # GuardManager opt-in that makes a clean index grade the whole tree;
        # with a NON-empty index the change set is unaffected (staged files keep
        # precedence in `_go_scope_files_or_none`, and the Python lint/tests
        # lanes keep discovering the index themselves), so the delta is confined
        # to the empty-index case this fix targets.
        #
        # The one caller that must keep the historical scope-only behaviour is
        # the EPHEMERAL judge (`judge --ephemeral`): its documented contract
        # (EVID-002, tests/test_cli.py::TestJudgeEphemeralCLI) is "grade exactly
        # the change set you asked for", so an untracked file stays invisible to
        # a `--scope staged` run there and is graded only under
        # `--scope working-tree`. It passes grade_full_tree=False explicitly.
        self.guard_manager = GuardManager(
            workdir,
            self.guard_config,
            scope=scope,
            grade_full_tree=grade_full_tree,
            persist_log=persist_log,
            scan_root=self.scan_root,
        )
        self.eval_cap = eval_cap
        # GR-173: the change-impact block built once per run (None before
        # evaluate_task builds it; STALE/EMPTY blocks hold, they are just
        # never rendered into the prompt).
        self._impact_block: Any = None
        self._impact_overlay: str | None = None
        # DF-034: optional phase callback — the closeout CLI passes one so each
        # pipeline phase (guard, evaluator, second pass) prints a progress line
        # instead of the whole tier-2 wall running silent. None (every existing
        # caller) keeps the historical silence.
        self._progress = progress

    def _report(self, message: str) -> None:
        """Emit one phase line through the optional progress callback (DF-034)."""
        if self._progress is not None:
            self._progress(message)

    def evaluate_task(self, task: Task, skip_tier2: bool = False) -> "JudgeResult":
        """Run the pipeline against a task.

        Uses the configurable pipeline from .gitreins/config.yaml.
        Falls back to the simple Tier 1 → Tier 2 if no pipeline defined.

        When ``pass_on_error`` is True in config, Tier 2 (LLM evaluator)
        is skipped if the LLM is unavailable — the task passes on Tier 1
        alone.  Useful for CI environments or when the LLM provider is down.

        When ``skip_tier2`` is True, the ``task.skip_tier2`` flag is set on
        the task dict before the pipeline runs.  Pipeline stages with the
        condition ``not task.skip_tier2`` will be skipped (GR-064c).
        """
        packet_task, packet_context, packet_failure = self._prepare_auger_task(task)
        if packet_failure is not None:
            return packet_failure
        task = packet_task

        policy = self._resolve_review_policy(task)
        if policy is not None and not policy.passed:
            return self._review_policy_failure(task, policy)
        config = load_pipeline_config(self.workdir, scan_root=self.scan_root)
        if policy is not None:
            task = copy.copy(task)
            setattr(task, "_review_policy", policy)
        self._pass_on_error = self._read_pass_on_error()
        # GR-173: build the change-impact block ONCE per run, before the
        # pipeline runs, so the tier-2 prompt construction can carry it with
        # the diff. The module's own contract does the staleness work: a
        # graph that does not match HEAD renders None and is omitted — never
        # silently used (STALE, labelled on the block the run records). A
        # broken reader must never fail the judge run.
        try:
            from engine.repo_context import build_change_impact_block, impact_overlay_instruction

            self._impact_block = build_change_impact_block(self.workdir)
            self._impact_overlay = impact_overlay_instruction(self._impact_block)
        except Exception:  # noqa: BLE001 - the impact block is a signal, never a gate for build errors
            logger.debug("change-impact block build failed", exc_info=True)
            self._impact_block = None
            self._impact_overlay = None
        if self._impact_overlay is not None:
            setattr(task, "_impact_overlay", self._impact_overlay)

        if config.get("pipeline", {}).get("stages"):
            result = self._run_pipeline(task, config, skip_tier2=skip_tier2)
        elif skip_tier2:
            # Legacy path doesn't use the condition system — just run
            # Tier 1 and return a pass-on-tier1 result.
            result = self._run_legacy_skip_tier2(task)
        else:
            result = self._run_legacy(task)
        # GR-204: apply the repository's DECLARED verdict contract, when the
        # protected-base review contract carries a ``verdict:`` block with
        # criteria. This is a policy layer over the tier-2 grades: a declared
        # ``blocking: true`` criterion that FAILED forces the overall verdict
        # to FAIL; a non-blocking failure keeps its declared effect but never
        # fails the gate. No block (or no criteria) is a no-op, so every repo
        # without one behaves exactly as before.
        self._apply_verdict_contract(task, result)
        # GR-173: the verdict/prompt citation contract. A text claiming an
        # out-of-diff consequence without the (fresh) change-impact block
        # behind it is refused — fail-closed, so it is never a pass.
        self._enforce_impact_citation(result)
        # GR-217: lift the tier-2 run's advisory injection flags (legacy
        # verdict objects and pipeline ai_eval step data alike) onto the
        # result so every consumer reads them in one place.
        self._collect_injection_flags(result)
        # GR-175: stamp the review scope the run judged under — the file
        # scope from the SAME config the evaluator reads (the fallback paths
        # above and the review-contract denial return before this point carry
        # no tier2 verdict to label). The scope reaches the status dict
        # (judge_result_to_dict), verdict.json (build_verdict_data) and the
        # rendered summary from this one stamp.
        result.review_scope, result.scope_excludes = review_scope_record(config, self.workdir)
        # GR-171: the author-independent second pass. Opt-in via config
        # (``review.second_pass: true``), run ONLY when tier2 actually judged
        # (an LLM client exists) — it reviews the diff itself, never the
        # task's acceptance criteria, and its findings ride the verdict
        # record as a ``review`` block. A review failure is recorded on the
        # block, never raised: a second pass must not fail the run it
        # accompanies.
        self._run_second_pass(result, skip_tier2=skip_tier2)
        # GR-199: ONE independent second-opinion judgment when the primary
        # outcome would gate a merge decision on a single judge's word (FAIL,
        # or a tier1-only pass class). RECORDED EVIDENCE ONLY — the merge gate
        # reads the primary verdict + pass_class exactly as before; the block
        # never votes and engine.gate never reads it.
        self._run_second_opinion(result, task)
        if packet_context is not None:
            self._attach_auger_evidence(result, packet_context)
        # TRBL-135 (AC2): the timeout path must not orphan what the run
        # spawned — terminate (or report) the detached quality producers
        # before the result leaves the judge.
        self._quality_producer_teardown(result)
        # Capture the advisory rows before returning so the ordinary console
        # summary, the status snapshot and persistence share the same data.
        from engine.risk_rows import risk_rows_for_result

        risk_rows_for_result(self.workdir, result)
        return result

    def _resolve_review_policy(self, task: Task) -> Any:
        """Resolve the protected-base review contract before pipeline execution."""
        source = GitPolicySource(Path(self.workdir))
        base_ref = str(getattr(task, "base_ref", "origin/main"))
        head_ref = str(getattr(task, "head_ref", "HEAD"))
        protected = str(getattr(task, "protected_base_ref", base_ref))
        try:
            changed_files = source.changed_files(base_ref, head_ref)
            loaded = load_review_contract(
                ReviewLoadContext(Path(self.workdir), base_ref, head_ref, protected, source)
            )
        except OSError:
            if not (Path(self.workdir) / ".gitreins" / "review.yaml").exists():
                return None
            changed_files = ()
            loaded = load_review_contract(
                ReviewLoadContext(Path(self.workdir), base_ref, head_ref, protected, source)
            )
        return resolve_review_policy(loaded, changed_files=changed_files)

    def _apply_verdict_contract(self, task: Task, result: "JudgeResult") -> None:
        """Enforce the repo's declared verdict contract on a run (GR-204).

        The contract is loaded from the protected base copy of
        ``.gitreins/review.yaml`` (``resolve_review_policy`` already put it on
        the task as ``_review_policy``). When it declares no criteria this is a
        no-op, so a repo without a ``verdict:`` block is untouched.

        Declared criteria are matched against the run's graded items by their
        id/description text (the same normalized text matching the coverage
        gate uses). A ``blocking: true`` criterion graded FAIL forces
        ``result.passed`` to False; non-blocking failures only carry their
        declared effect. The full decision is attached to
        ``result.verdict_contract`` so a reader sees every criterion's outcome
        and mapped effect.
        """
        policy = getattr(task, "_review_policy", None)
        declared = getattr(policy, "verdict", None)
        if declared is None or not getattr(declared, "criteria", ()):
            return
        source = result.tier2 if result.tier2 is not None else result.pipeline_result
        if not source:
            return
        from engine.gate import check_coverage

        texts = [text for criterion in declared.criteria for text in criterion.texts]
        coverage = check_coverage(source, texts)
        decision = enforce_verdict_contract(
            declared,
            criterion_outcomes_from_coverage(
                declared,
                graded=coverage.graded,
                failing=coverage.failing,
                not_verifiable=coverage.not_verifiable,
            ),
        )
        result.verdict_contract = decision.to_dict()
        if not decision.passed:
            result.passed = False

    # ── GR-173: the impact-citation guard over the run's verdict text ────

    @staticmethod
    def _pipeline_verdict_shapes(result: "JudgeResult") -> list[dict[str, Any]]:
        """The step-data dicts that carry a verdict on the pipeline path.

        The legacy path rebuilds nothing (``result.tier2`` IS the verdict
        object); the pipeline path leaves the verdict buried in
        ``stages.<id>.steps[].data`` (the shape ``_find_pipeline_verdict``
        reconstructs from). The guard needs to see BOTH shapes to refuse an
        unbacked claim on either path.
        """
        shapes: list[dict[str, Any]] = []
        pipeline_result = result.pipeline_result
        if not isinstance(pipeline_result, dict):
            return shapes
        for stage in (pipeline_result.get("stages") or {}).values():
            if not isinstance(stage, dict):
                continue
            for step in stage.get("steps") or []:
                data = (step.get("data") or {}) if isinstance(step, dict) else {}
                if data.get("verdict"):
                    shapes.append(data)
        return shapes

    def _enforce_impact_citation(self, result: "JudgeResult") -> None:
        """Refuse out-of-diff claims the impact block does not back (GR-173).

        The tier-2 prompt carries the change-impact block alongside the diff
        (when the graph matches HEAD). A verdict text that claims a
        consequence OUTSIDE the diff must cite that block; a claim with no
        block, an EMPTY block, or a STALE graph behind it gains a
        ``impact citation`` NOT_VERIFIABLE record and fails the run —
        fail-closed, never a silent pass. Legacy-path verdicts are appended
        to directly; pipeline-path verdicts are appended into the step data
        the persister serializes (the same shape ``_find_pipeline_verdict``
        reads back).
        """
        from engine.repo_context import (
            IMPACT_CITATION_ENTRYNAME,
            impact_claim_refusal,
            impact_claim_text,
        )

        refusal: str | None = None
        verdict_obj: Verdict | None = None
        for verdict in (result.tier2, result.verdict):
            if verdict is None or verdict is verdict_obj:
                continue
            refusal = impact_claim_refusal(impact_claim_text(verdict), self._impact_block)
            if refusal:
                verdict_obj = verdict
                break
        data: dict[str, Any] | None = None
        if refusal is None:
            for shape in self._pipeline_verdict_shapes(result):
                text = "\n".join(
                    [str(shape.get("summary") or "")]
                    + [
                        str(item.get("detail") or "")
                        for item in shape.get("items") or []
                        if isinstance(item, dict)
                    ],
                )
                refusal = impact_claim_refusal(text, self._impact_block)
                if refusal:
                    data = shape
                    break
        if refusal is None:
            return
        logger.warning("GR-173 impact citation refused: %s", refusal)
        if verdict_obj is not None:
            verdict_obj.items.append(
                VerdictItem(IMPACT_CITATION_ENTRYNAME, "NOT_VERIFIABLE", refusal)
            )
        elif data is not None:
            refusal_item = {
                "criterion": IMPACT_CITATION_ENTRYNAME,
                "status": "NOT_VERIFIABLE",
                "detail": refusal,
            }
            data["items"] = list(data.get("items") or []) + [refusal_item]
        result.passed = False

    # ── GR-217: the advisory injection-flag lift ────────────────────────────

    def _collect_injection_flags(self, result: "JudgeResult") -> None:
        """Read the run's ``injection_flags`` wherever the verdict lives.

        The evaluator stamps the flags on the verdict object it returned
        (any loop exit); the pipeline path serializes them into the ai_eval
        step data the reader reconstructs. Both shapes are scanned here so
        ``JudgeResult.injection_flags`` carries the same advisory list on
        either path. Never mutates the verdict; never raises.
        """
        flags: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        raw_sources: list[Any] = [result.tier2, result.verdict]
        raw_sources.extend(self._pipeline_verdict_shapes(result))
        for source in raw_sources:
            raw = None
            if isinstance(source, dict):
                raw = source.get("injection_flags")
            else:
                raw = getattr(source, "injection_flags", None)
            if not isinstance(raw, list):
                continue
            for flag in raw:
                if not isinstance(flag, dict):
                    continue
                key = (str(flag.get("label", "")), str(flag.get("snippet", "")))
                if key in seen:
                    continue
                seen.add(key)
                flags.append({"label": key[0], "snippet": key[1]})
        if flags:
            result.injection_flags = flags

    @staticmethod
    def _review_policy_failure(task: Task, policy: Any) -> "JudgeResult":
        diagnostics = [
            {
                "code": item.code,
                "severity": item.severity,
                "message": item.message,
                "path": item.path,
            }
            for item in policy.diagnostics
        ]
        return JudgeResult(
            task_id=task.id,
            passed=False,
            pipeline_result={
                "passed": False,
                "disposition": policy.disposition,
                "review_policy": {
                    "source_ref": policy.source_ref,
                    "source_commit": policy.source_commit,
                    "config_hash": policy.config_hash,
                    "diagnostics": diagnostics,
                },
            },
        )

    def _run_second_pass(self, result: "JudgeResult", skip_tier2: bool = False) -> None:
        """Attach the GR-171 second-pass review to *result* when enabled.

        Enabled means a tier2 LLM client present and ``review.second_pass``
        not explicitly false in .gitreins/config.yaml — the review is
        DEFAULT-ON since 0.20.0; ``second_pass: false`` is the opt-out.
        A broken config must not fail the judge run.
        """
        if skip_tier2 or self.llm is None:
            return
        try:
            from engine.config import load_raw_config

            review_cfg = load_raw_config(self.workdir).get("review")
        except Exception:  # a broken config must not fail the judge run
            logger.debug("second-pass config read failed", exc_info=True)
            return
        if not isinstance(review_cfg, dict):
            review_cfg = {}
        if review_cfg.get("second_pass", True) is not True:
            return
        # DF-034: the second pass is its own silent LLM phase — name it.
        self._report("second-pass review")
        from engine.review_profiles import (
            DEFAULT_REFLECTION_THRESHOLD,
            FindingReflector,
            ReflectionScorer,
            SecondPassReviewer,
            collect_review_diff,
            diff_scope_files,
            validated_reflection_threshold,
        )

        max_findings = review_cfg.get("max_findings", 10)
        reviewer = SecondPassReviewer(self.llm, self.scan_root, max_findings=int(max_findings))
        try:
            review = reviewer.review()
        except Exception:  # belt and braces — review() itself never raises
            logger.exception("Second-pass reviewer failed unexpectedly")
            return
        # GR-180: the reflection pass vets the second pass's own findings
        # BEFORE they ride the verdict — each candidate is scored for
        # correctness and evidence against the same diff, and a score below
        # ``review.reflection_threshold`` (default DEFAULT_REFLECTION_THRESHOLD)
        # DROPS the finding. Fail-closed: a reflection whose LLM call fails or
        # whose reply cannot be parsed drops every finding rather than
        # promoting one, and the drop record rides the review block so the
        # verdict shows what fell and why. Opt-in via ``review.reflection:
        # true``; with reflection off — or when nothing is dropped — the
        # review block is byte-identical to the pre-GR-180 shape.
        if review_cfg.get("reflection", False) is True:
            if "reflection_score_threshold" in review_cfg:
                # GR-212 scored path: a single 0-10 integer score per finding,
                # clamped by the category rubric declared in
                # engine.review_profiles. Selection is by its OWN config key so
                # the pre-GR-212 float adapter below keeps its exact behaviour
                # (and its records stay readable) whenever the key is absent.
                scorer = ReflectionScorer(
                    self.llm,
                    self.scan_root,
                    threshold=validated_reflection_threshold(
                        review_cfg.get("reflection_score_threshold")
                    ),
                )
                scoring = scorer.score(review.findings, collect_review_diff(self.scan_root))
                review.findings = scoring.kept
                record = scoring.to_dict()
                if record is not None:
                    review.reflection = record
            else:
                reflector = FindingReflector(
                    self.llm,
                    self.scan_root,
                    threshold=review_cfg.get("reflection_threshold", DEFAULT_REFLECTION_THRESHOLD),
                )
                reflection = reflector.reflect(review.findings)
                review.findings = reflection.kept
                record = reflection.to_dict()
                if record is not None:
                    review.reflection = record
            # A failed reflection dropped all candidate findings; that is not
            # a clean review. Route it through GR-240's reviewer-failure gate.
            if record is not None and record.get("error"):
                review.error = review.error or str(record["error"])
        # Ephemeral judges promise a read-only evaluation surface.  They do
        # not persist review state or create the lock sidecar.
        if not self.persist_review_state:
            result.second_pass_review = review.to_dict()
            return
        from engine.fingerprint import compute as compute_fingerprint
        from engine.review_state import HumanReviewDecision, reconcile_review_findings

        observed = compute_fingerprint(self.workdir)
        review_data = review.to_dict()
        if observed.state != "authoritative" or not observed.digest:
            review_data["review_state"] = {
                "emitted": [],
                "carried": [],
                "state_error": f"working-tree fingerprint unavailable: {observed.state}",
            }
            result.second_pass_review = review_data
            return
        result.working_tree_fingerprint = observed.digest
        # GR-247: the reviewer sees only the diff under review, so the state
        # store may only resolve a finding whose file that diff could have
        # shown.  Files outside the scope ride the carried list instead.
        review_scope = diff_scope_files(collect_review_diff(self.workdir))
        decisions: list[HumanReviewDecision] = []
        configured_decisions = review_cfg.get("human_decisions", ())
        for raw_decision in configured_decisions or getattr(review, "human_decisions", ()):
            if isinstance(raw_decision, HumanReviewDecision):
                decisions.append(raw_decision)
            elif isinstance(raw_decision, dict):
                try:
                    decisions.append(HumanReviewDecision(**raw_decision))
                except (TypeError, ValueError):
                    review_data["review_state"] = {
                        "emitted": [],
                        "carried": [],
                        "state_error": "invalid human review decision",
                    }
                    result.second_pass_review = review_data
                    return
        state_result = reconcile_review_findings(
            self.workdir,
            [finding.to_dict() for finding in review.findings],
            human_decisions=decisions,
            max_findings=int(max_findings),
            scope_files=review_scope,
        )
        review_data["findings"] = list(state_result.emitted)
        receipt: dict[str, Any] = {
            "emitted": list(state_result.emitted),
            "carried": list(state_result.carried),
        }
        if state_result.summary is not None:
            receipt["summary"] = state_result.summary
        if state_result.state_error is not None:
            receipt["state_error"] = state_result.state_error
        review_data["review_state"] = receipt
        result.second_pass_review = review_data

    # ── GR-199: second opinion on FAIL / tier1-only verdicts ────────────────
    #
    # A FAIL verdict or a tier1-only pass class currently comes from ONE judge
    # call — single-judge homogeneity risk. When the primary outcome would gate
    # a merge decision on weak evidence, the judge asks ONE more, independent
    # LLM call and records the outcome on the result as a ``second_opinion``
    # block. The block is RECORDED EVIDENCE ONLY: the merge gate
    # (engine.gate) stays keyed on the primary verdict + pass_class exactly as
    # before — the second opinion never votes, never flips an outcome, and no
    # gate function reads it.

    #: Env vars carrying an independent second-judge model (plus optional
    #: endpoint/key overrides). When GITREINS_LLM_SECOND_MODEL is unset the
    #: primary LLM config is simply called a second time.
    SECOND_OPINION_MODEL_ENV = "GITREINS_LLM_SECOND_MODEL"
    SECOND_OPINION_BASE_URL_ENV = "GITREINS_LLM_SECOND_BASE_URL"
    SECOND_OPINION_API_KEY_ENV = "GITREINS_LLM_SECOND_API_KEY"

    #: Reply summary cap in the recorded block (the rationale, not the whole
    #: reply).
    SECOND_OPINION_SUMMARY_CHARS = 400

    _SECOND_OPINION_RE = re.compile(r"verdict\s*[:\-]\s*(pass|fail)\b", re.IGNORECASE)
    _SECOND_OPINION_FALLBACK_RE = re.compile(r"\b(PASS|FAIL)\b")

    @staticmethod
    def _parse_second_opinion_reply(text: str) -> tuple[str, str] | None:
        """``(verdict, summary)`` from the second judge's reply, or None.

        The explicit ``verdict: PASS|FAIL`` line wins; a bare whole-word
        PASS/FAIL token in the text is the fallback. Nothing parseable means
        the caller records an error — prose is never promoted to a verdict.
        """
        match = Judge._SECOND_OPINION_RE.search(text)
        if match is not None:
            word = match.group(1).lower()
        else:
            fallback = Judge._SECOND_OPINION_FALLBACK_RE.search(text)
            if fallback is None:
                return None
            word = fallback.group(1).lower()
        summary = " ".join(str(text).split())[: Judge.SECOND_OPINION_SUMMARY_CHARS]
        return word, summary

    @staticmethod
    def _second_opinion_prompt(result: "JudgeResult", task: Task | None) -> list[dict[str, str]]:
        """The independent second-judge prompt over the run's recorded evidence.

        Deliberately omits the primary verdict's aggregate word
        (COMPLETE/INCOMPLETE) so the reply is not anchored on it; the primary
        run's human summary rides as context the second judge is told not to
        lean on. The second judge has no tools — it adjudicates the evidence
        the run recorded, which is exactly what the block records.
        """
        criteria = [str(c) for c in (getattr(task, "criteria", None) or []) if str(c).strip()]
        lines = [
            "You are an independent second-opinion judge reviewing a completed "
            "coding task. Judge ONLY the evidence provided below; do not assume "
            "the primary judge was right, and do not anchor on any summary of "
            "its conclusion.",
            "",
            f"Task: {getattr(task, 'title', '')}",
        ]
        if criteria:
            lines.append("Task criteria:")
            lines.extend(f"  - {criterion}" for criterion in criteria)
        tier1 = result.tier1
        if tier1 is not None:
            lines.append("")
            lines.append("Tier 1 guard-lane outcomes (mechanical checks):")
            for lane in getattr(tier1, "results", None) or []:
                lines.append(
                    f"  - {getattr(lane, 'name', '?')}: "
                    f"{getattr(lane, 'status', '?')} "
                    f"(exit {getattr(lane, 'exit_code', '?')})"
                )
        tier2 = result.tier2
        if tier2 is not None and getattr(tier2, "items", None):
            lines.append("")
            lines.append("Per-criterion grades recorded against the diff:")
            for item in tier2.items:
                lines.append(
                    f"  - criterion: {getattr(item, 'criterion', '')!s} — "
                    f"status: {getattr(item, 'status', '')!s} — "
                    f"detail: {getattr(item, 'detail', '')!s}"
                )
        summary = getattr(tier2, "summary", None) if tier2 is not None else None
        if summary:
            lines.append("")
            lines.append(f"Primary run summary (context only — do not lean on it): {summary}")
        lines.extend(
            [
                "",
                "Independently adjudicate whether the task criteria are met by "
                "this evidence. Reply with a short rationale (at most five "
                "sentences), then a final line exactly:",
                "verdict: PASS",
                "or",
                "verdict: FAIL",
            ]
        )
        return [
            {
                "role": "system",
                "content": "You are an independent judge. Be concise and decisive.",
            },
            {"role": "user", "content": "\n".join(lines)},
        ]

    def _run_second_opinion(self, result: "JudgeResult", task: Task | None = None) -> None:
        """GR-199: ONE independent second-judge call on weak-evidence outcomes.

        Triggered when the primary outcome FAILED or the pass class is
        tier1-only — the two classes that would gate a merge decision on a
        single judge's word. The block is recorded evidence only: it never
        feeds ``engine.gate``, so the merge outcome is byte-identical with and
        without it. Nothing here raises — a failed second call is recorded as
        an error on the block, never thrown away from the run's result.
        """
        from engine.gate import PASS_CLASS_TIER1_ONLY, pass_class

        triggered = (not result.passed) or (pass_class(result) == PASS_CLASS_TIER1_ONLY)
        if not triggered:
            return
        if self.llm is None:
            result.second_opinion = {
                "ran": False,
                "summary": "second opinion not requested: no LLM client configured",
            }
            return
        self._report("second-opinion judgment")
        try:
            block = self._second_opinion_block(result, task)
        except Exception as exc:  # noqa: BLE001 - the opinion is evidence, never a crash
            logger.exception("Second-opinion judgment failed unexpectedly")
            block = {"ran": True, "error": f"second-opinion call failed: {exc}"}
        result.second_opinion = block

    def _second_opinion_block(self, result: "JudgeResult", task: Task | None) -> dict[str, Any]:
        """Make the independent call and shape its recorded block."""
        model_env = os.getenv(self.SECOND_OPINION_MODEL_ENV, "").strip()
        base_env = os.getenv(self.SECOND_OPINION_BASE_URL_ENV, "").strip()
        key_env = os.getenv(self.SECOND_OPINION_API_KEY_ENV, "").strip()
        if model_env or base_env or key_env:
            try:
                second_llm = LLMClient(
                    base_url=base_env or getattr(self.llm, "base_url", None),
                    api_key=key_env or getattr(self.llm, "api_key", None),
                    model=model_env or getattr(self.llm, "model", None),
                    provider=getattr(self.llm, "provider", None),
                )
            except Exception as exc:  # noqa: BLE001 - degrade, never raise
                logger.exception("Second-opinion client build failed")
                return {"ran": True, "error": f"second-opinion client build failed: {exc}"}
        else:
            # Same config, re-called: the independent call rides the judge's
            # own client — a fresh LLM request, not a new client build, so the
            # credential plumbing stays exactly the primary run's.
            second_llm = self.llm
        try:
            response = second_llm.chat(
                self._second_opinion_prompt(result, task),
                max_tokens=2048,
            )
        except Exception as exc:  # noqa: BLE001 - degrade, never raise
            logger.exception("Second-opinion judge call failed")
            return {"ran": True, "error": f"second-opinion judge call failed: {exc}"}
        parsed = self._parse_second_opinion_reply(str(getattr(response, "content", "") or ""))
        if parsed is None:
            reply = str(getattr(response, "content", "") or "")[: self.SECOND_OPINION_SUMMARY_CHARS]
            return {
                "ran": True,
                "error": (
                    f"second-opinion reply carried no parseable verdict (PASS/FAIL): {reply!r}"
                ),
            }
        verdict, summary = parsed
        return {
            "ran": True,
            "verdict": verdict,
            "summary": summary,
            "model": getattr(second_llm, "model", None),
        }

    def _prepare_auger_task(
        self, task: Task
    ) -> tuple[Task, dict[str, Any] | None, "JudgeResult | None"]:
        """Validate an attached Auger packet and run its exact tracked tests.

        Ordinary tasks return immediately without constructing the adapter.  A
        packet failure is a fail-closed Tier-1 result, so Tier 2 is never
        invoked and ``pass_on_error`` cannot turn missing evidence green.
        """
        packet = getattr(task, "auger_packet", None)
        if not isinstance(packet, dict):
            return task, None, None
        board_task = getattr(task, "board_task", None)
        if not isinstance(board_task, dict):
            board_task = packet.get("board_task")
        if not isinstance(board_task, dict):
            return task, None, self._auger_failure(task.id, ["board_task"])

        adapter = TaskPacketAdapter(self.scan_root)
        try:
            context = adapter.prepare(
                board_task,
                packet,
                worker_summary=getattr(task, "worker_summary", None),
            )
            test_results = adapter.run_tests(context)
        except PacketValidationError as exc:
            return task, None, self._auger_failure(task.id, exc.unresolved_ids)

        context["test_results"] = [result.to_dict() for result in test_results]
        failed = [result for result in test_results if not result.passed]
        if failed:
            evidence = {
                "valid": True,
                "board_id": context["board_id"],
                "test_results": context["test_results"],
            }
            tier1 = Tier1Result(
                passed=False,
                results=[
                    GuardResult(
                        name=f"auger_test:{result.id}",
                        passed=False,
                        output=result.output,
                        exit_code=result.exit_code,
                    )
                    for result in failed
                ],
                extra={"auger_packet": evidence},
            )
            names = ", ".join(result.id for result in failed)
            pipeline_result = {
                "passed": False,
                "stages": {
                    "auger_packet": {
                        "passed": False,
                        "summary": f"packet test obligations failed: {names}",
                    }
                },
                "auger_packet": evidence,
            }
            return (
                task,
                None,
                JudgeResult(
                    task_id=str(context["id"]),
                    passed=False,
                    tier1=tier1,
                    pipeline_result=pipeline_result,
                ),
            )

        prepared = copy.copy(task)
        prepared.id = str(context["id"])
        prepared.title = str(context["title"])
        prepared.criteria = copy.deepcopy(context["criteria"])
        setattr(prepared, "_auger_context", context)
        return prepared, context, None

    @staticmethod
    def _auger_failure(task_id: str, unresolved_ids: list[str]) -> "JudgeResult":
        unique_ids = list(dict.fromkeys(unresolved_ids))
        evidence: dict[str, Any] = {"valid": False, "unresolved_ids": unique_ids}
        detail = "unresolved Auger packet references: " + ", ".join(unique_ids)
        tier1 = Tier1Result(passed=False, results=[], extra={"auger_packet": evidence})
        return JudgeResult(
            task_id=task_id,
            passed=False,
            tier1=tier1,
            pipeline_result={
                "passed": False,
                "stages": {"auger_packet": {"passed": False, "summary": detail}},
                "auger_packet": evidence,
            },
        )

    @staticmethod
    def _attach_auger_evidence(result: "JudgeResult", context: dict[str, Any]) -> None:
        evidence = {
            "valid": True,
            "board_id": context["board_id"],
            "board_id_mapping": context["board_id_mapping"],
            "test_results": context["test_results"],
        }
        result.pipeline_result["auger_packet"] = evidence
        if result.tier1 is not None:
            result.tier1.extra["auger_packet"] = evidence

    @staticmethod
    def _task_context(task: Task, *, include_status: bool = False) -> dict[str, object]:
        context = getattr(task, "_auger_context", None)
        if isinstance(context, dict):
            task_dict: dict[str, object] = copy.deepcopy(context)
        else:
            task_dict = {
                "id": task.id,
                "title": task.title,
                "criteria": task.criteria,
            }
        if include_status:
            task_dict["status"] = task.status
        policy = getattr(task, "_review_policy", None)
        if policy is not None and policy.overlay_instructions:
            task_dict["_overlay_instructions"] = policy.overlay_instructions
        # GR-173: the change-impact overlay rides the same channel — appended
        # AFTER the policy overlays so the block sits at the prompt tail, next
        # to the diff context it governs.
        impact_overlay = getattr(task, "_impact_overlay", None)
        if isinstance(impact_overlay, str) and impact_overlay:
            existing_raw = task_dict.get("_overlay_instructions")
            existing: tuple[str, ...] = (
                tuple(existing_raw) if isinstance(existing_raw, (list, tuple)) else ()
            )
            task_dict["_overlay_instructions"] = existing + (impact_overlay,)
        return task_dict

    def _run_quality_snapshot(self) -> dict[str, Any] | None:
        """Run the repository's producer once for a configured-pipeline judge.

        GR-143: delegates to :meth:`_judge_quality_snapshot`, which reuses the
        process-wide snapshot cache — the pipeline judge reads the same
        snapshot the guard (or an earlier surface in this run) computed.
        """
        return self._judge_quality_snapshot()

    def _judge_quality_snapshot(self) -> dict[str, Any] | None:
        """The run's shared quality snapshot, or None when not configured.

        GR-143 one-authority contract: enabled-quality repos get a snapshot
        from the cache shared with guard/doctor/CLI/MCP (whoever computed
        first), so every surface of a run reports identical numbers and the
        producer never runs twice in one process. Disabled/misconfigured
        repos get None — the historical shape — so no consumer changes.
        """
        from engine.config import QualityConfig, load_raw_config

        raw = load_raw_config(self.workdir).get("quality", {})
        if not isinstance(raw, dict) or raw.get("enabled") is not True:
            return None
        from engine.quality_metrics import read_quality_snapshot

        return read_quality_snapshot(self.workdir, QualityConfig.from_dict(raw))

    def _read_pass_on_error(self) -> bool:
        """Read pass_on_error from .gitreins/config.yaml, defaulting to False."""
        import os

        config_path = os.path.join(self.workdir, ".gitreins", "config.yaml")
        if os.path.exists(config_path):
            try:
                import yaml

                with open(config_path) as f:
                    cfg: dict[str, Any] = yaml.safe_load(f) or {}
                return bool((cfg.get("defaults") or {}).get("pass_on_error", False))
            except Exception:
                pass
        return False

    def _run_pipeline(
        self, task: Task, config: dict[str, Any], skip_tier2: bool = False
    ) -> "JudgeResult":
        """Run the configurable pipeline."""
        from engine.pipeline import Pipeline

        # When skip_tier2 is requested via CLI/trailer, force every stage
        # whose type is ai_eval to be skipped by overriding its condition.
        # This works regardless of how the user's config defines the
        # tier2 stage (condition: "true" or condition: "stage.tier1.any_failed").
        if skip_tier2:
            stages: list[dict[str, Any]] = config.get("pipeline", {}).get("stages", [])
            for stage in stages:
                if stage.get("type") == "ai_eval":
                    stage["condition"] = "false"

        pipeline = Pipeline(
            config,
            self.workdir,
            llm=self.llm,
            persist_telemetry=self.persist_telemetry,
            scan_root=self.scan_root,
            progress=self._progress,
        )

        task_dict = self._task_context(task, include_status=True)
        if skip_tier2:
            # Propagate flag to task dict so pipeline conditions
            # like "not task.skip_tier2" can skip the tier2 stage.
            task_dict["skip_tier2"] = True

        try:
            result: dict[str, Any] = pipeline.run(task_dict, trigger="pre-eval")

            # Extract tier1 guard results from pipeline stages
            tier1_stage: dict[str, Any] = result.get("stages", {}).get("tier1", {})
            tier1 = Tier1Result(
                passed=tier1_stage.get("passed", True),
                results=[],
                extra={
                    "pipeline": True,
                    "summary": tier1_stage.get("summary", ""),
                    "any_failed": tier1_stage.get("any_failed", False),
                },
            )
            quality_snapshot = self._run_quality_snapshot()
            if quality_snapshot is not None:
                from engine.quality_metrics import format_quality_snapshot, quality_blocks

                tier1.extra["quality_snapshot"] = quality_snapshot
                tier1_stage["quality_snapshot"] = quality_snapshot
                if quality_blocks(quality_snapshot):
                    tier1_stage["passed"] = False
                    tier1_stage["any_failed"] = True
                    # Name the quality gate as the failing gate so the summary
                    # does not show all lanes green while the run fails.
                    quality_line = format_quality_snapshot(quality_snapshot)
                    if quality_line:
                        quality_prefix = f"\n  ✗ quality - {quality_line}"
                        if tier1_stage.get("summary"):
                            tier1_stage["summary"] = quality_prefix + "\n" + tier1_stage["summary"]
                        else:
                            tier1_stage["summary"] = quality_prefix
                    tier1 = Tier1Result(
                        passed=False,
                        results=tier1.results,
                        extra=tier1.extra,
                        warnings=tier1.warnings,
                    )
                    result["passed"] = False

            judge_result = JudgeResult(
                task_id=task.id,
                passed=result.get("passed", False),
                tier1=tier1,
                pipeline_result=result,
                # REVIEW-GITREINS-030: the same client the tier2 ai_eval step
                # ran, so the status dict and the persisted verdict name it.
                provenance=_judge_provenance(self.llm),
            )
            judge_result.quality_snapshot = quality_snapshot
            # GR-195: the tier2 execution transcript the pipeline captured off
            # the evaluator's in-run tool record rides the result so the
            # persister can place it under ``stages.tier2.tool_calls``. None
            # when the judge kept no record — the key stays absent then.
            judge_result.tool_calls = getattr(pipeline, "_last_tool_transcript", None)
            # GR-197: same lift for the proof material — the persister writes it
            # as an artifact beside the verdict the run produced.
            judge_result.proof_outputs = getattr(pipeline, "_last_proof_outputs", None)
            return judge_result
        except Exception as e:
            # GR-197: a pipeline-level raise still leaves what the evaluator
            # observed — the result carries it so the failed verdict's proof
            # survives with it (None when nothing ran).
            observed_proof = getattr(pipeline, "_last_proof_outputs", None)
            if self._pass_on_error:
                logger.warning(
                    "Pipeline execution failed but pass_on_error=True — returning pass",
                )
                passed_result = JudgeResult(
                    task_id=task.id,
                    passed=True,
                    tier1=Tier1Result(
                        passed=True,
                        results=[],
                        extra={"pass_on_error": True},
                    ),
                    pipeline_result={"error": str(e), "pass_on_error": True},
                )
                passed_result.proof_outputs = observed_proof
                return passed_result
            logger.exception("Pipeline execution failed")
            failed_result = JudgeResult(
                task_id=task.id, passed=False, pipeline_result={"error": str(e)}
            )
            failed_result.proof_outputs = observed_proof
            return failed_result

    def _run_legacy(self, task: Task) -> "JudgeResult":
        """Fallback: simple Tier 1 → Tier 2."""

        result = JudgeResult(task_id=task.id)

        print("  Tier 1: Running static guards...")
        tier1 = self.guard_manager.run_all()
        result.tier1 = tier1
        # GR-143: the guard computed and cached the snapshot — the judge
        # reuses it rather than re-running the repo's producer, so both
        # surfaces report the same numbers. None (disabled/misconfigured)
        # inserts no key, keeping the historical extra shape.
        _quality = self._judge_quality_snapshot()
        if _quality is not None:
            tier1.extra.setdefault("quality_snapshot", _quality)
        result.quality_snapshot = tier1.extra.get("quality_snapshot")

        # Extract LSP diagnostics from Tier 1 results and pass to evaluator
        tier1_diagnostics = self._extract_lsp_diagnostics(tier1)

        if not tier1.passed:
            print("  Tier 1 FAILED — skipping evaluator")
            self._report("tier-1 guard failed — skipping evaluator")
            result.passed = False
            return result

        print("  Tier 1 PASSED")
        print("  Tier 2: Running agentic evaluator...")
        self._report("tier-1 guard ok")
        self._report("tier-2 evaluating")

        evaluator = AgenticEvaluator(
            self.llm,
            self.scan_root,
            eval_cap=self.eval_cap,
            config_root=self.workdir,
            progress=self._progress,
        )
        task_dict = self._task_context(task)
        if tier1_diagnostics:
            task_dict["tier1_diagnostics"] = tier1_diagnostics
        try:
            panel_cfg = load_pipeline_config(self.workdir, scan_root=self.scan_root)
            panel = panel_cfg.get("judge_panel")
            tier2 = run_judge_panel(
                evaluator,
                task_dict,
                panel,
                lambda tool_allowlist=None: AgenticEvaluator(
                    self.llm,
                    self.scan_root,
                    eval_cap=self.eval_cap,
                    config_root=self.workdir,
                    progress=self._progress,
                    tool_allowlist=tool_allowlist,
                ),
                judge_subagents=panel_cfg.get("judge_subagents"),
            )
            result.tier2 = tier2
            # GR-167: `passed` is a COVERAGE verdict, not the model's own word.
            # 76 of 297 stored passes carried zero per-criterion items, so a
            # COMPLETE with no evidence is not a pass here (and the missing
            # criteria are named in the summary a reader sees).
            from engine.gate import (
                check_coverage,
                tier2_provider_fault,
                ungraded_arms_infra_only,
                ungraded_note,
                verdict_is_passing,
            )

            coverage = check_coverage(tier2, task.criteria)
            note = ungraded_note(coverage)
            if note:
                tier2.summary = f"{tier2.summary}\n{note}".strip()
            result.passed = verdict_is_passing(tier2, task.criteria)
            if not result.passed and ungraded_arms_infra_only(
                tier2, coverage, tier2_provider_fault(tier2)
            ):
                # DF-CRIER-529: an ungraded arm caused by the LLM provider
                # failing to serve the run (429/503) is infrastructure, not a
                # verdict about the code — the legacy path gets the same
                # relief the pipeline path does. The arm stays named in the
                # summary note above, and the criteria ride the result so the
                # gate's pass-class scan still degrades this record.
                result.passed = True
                result.ungraded_criteria = list(coverage.ungraded)
            result.verdict = tier2
            # REVIEW-GITREINS-030: the legacy path has no pipeline stages, so
            # the client identity rides on the result itself — persisted as a
            # top-level provenance dict (see engine.persist.build_verdict_data).
            result.provenance = _judge_provenance(self.llm)
        except Exception:
            if self._pass_on_error:
                logger.warning("Tier 2 failed but pass_on_error=True — task passes on Tier 1 alone")
                result.passed = True
            else:
                logger.exception("Tier 2 evaluator failed")
                result.passed = False
        return result

    def _run_legacy_skip_tier2(self, task: Task) -> "JudgeResult":
        """Legacy path when --skip-tier2 is set but no pipeline config exists.

        Runs Tier 1 only and returns a pass-on-tier1 result without
        invoking the AgenticEvaluator.  Mirrors the spirit of the
        pipeline condition ``not task.skip_tier2``.
        """

        result = JudgeResult(task_id=task.id)
        print("  Tier 1: Running static guards...")
        tier1 = self.guard_manager.run_all()
        result.tier1 = tier1
        # GR-143: same reuse contract as the legacy path — one snapshot per
        # run, computed by whichever surface ran first; None inserts no key.
        _quality = self._judge_quality_snapshot()
        if _quality is not None:
            tier1.extra.setdefault("quality_snapshot", _quality)
        result.quality_snapshot = tier1.extra.get("quality_snapshot")
        if not tier1.passed:
            print("  Tier 1 FAILED — skipping evaluator")
            self._report("tier-1 guard failed — skipping evaluator")
            result.passed = False
            return result
        print("  Tier 1 PASSED")
        print("  Tier 2 SKIPPED (--skip-tier2 flag)")
        self._report("tier-1 guard ok")
        self._report("tier-2 skipped (--skip-tier2)")
        result.passed = True
        result.pipeline_result = {"skipped_tier2": True, "tier1_passed": True}
        return result

    # ── TRBL-135 (AC2): timeout teardown of spawned quality producers ────

    def _tier2_timeout_hit(self, result: "JudgeResult") -> bool:
        """True when this run's tier-2 ended on the wall-clock ceiling.

        Reads BOTH shapes the judge can hold: the live verdict object
        (legacy path — ``result.tier2.outcome``) and the serialized pipeline
        stage dicts (``stages.<id>.outcome == "timeout"``, the fold the
        pipeline writes from the ai_eval step data).
        """
        tier2 = getattr(result, "tier2", None)
        if tier2 is not None and getattr(tier2, "outcome", None) == "timeout":
            return True
        pipeline_result = getattr(result, "pipeline_result", None)
        if isinstance(pipeline_result, dict):
            for stage in (pipeline_result.get("stages") or {}).values():
                if isinstance(stage, dict) and stage.get("outcome") == "timeout":
                    return True
        return False

    def _quality_producer_teardown(self, result: "JudgeResult") -> None:
        """Terminate or report the detached quality producers this run spawned.

        TRBL-135 (AC2): RELEASE-014's tier-2 was killed and the asynchronous
        ``gitreins guard --quality-async`` producer it had spawned died with
        it, silently, with no verdict either. ``quality_metrics`` now keeps a
        process-wide registry of every producer it detached, and this teardown:

        * when the tier-2 WALL CLOCK tripped → terminates every producer in
          the registry (their process groups), records what was killed on
          ``result.producer_reap`` (persisted by ``build_verdict_data`` as
          ``producer_reap``) and logs it loudly — the timeout is not allowed
          to orphan it again;
        * on any other exit → REPORTS still-running producers in the log so
          nothing outlives the run unseen. Nothing is killed: a healthy run's
          producer may still be writing the artifact a later surface reads.

        Registry lookups are best-effort — teardown never fails the verdict.
        """
        try:
            timeout_hit = self._tier2_timeout_hit(result)
        except Exception:
            logger.debug(
                "tier-2 timeout detection failed; skipping producer teardown", exc_info=True
            )
            return
        try:
            from engine.quality_metrics import (
                spawned_producers,
                terminate_spawned_producers,
            )

            if timeout_hit:
                reap = terminate_spawned_producers()
                if reap:
                    result.producer_reap = {"triggered_by": "tier2_timeout", "terminated": reap}
                    logger.warning(
                        "Tier-2 timeout terminated %d spawned quality producer(s): %s",
                        len(reap),
                        [row.get("pid") for row in reap],
                    )
            else:
                live = spawned_producers()
                if live:
                    logger.warning(
                        "Async quality producers still running after the judge run: %s",
                        [row.get("pid") for row in live],
                    )
        except Exception:
            logger.debug("quality-producer teardown failed (non-fatal)", exc_info=True)

    def _extract_lsp_diagnostics(self, tier1: Tier1Result) -> list[dict[str, Any]]:
        """Extract structured LSP diagnostics from Tier 1 guard results.

        Parses the GuardResult output for the 'lsp' guard back into
        structured diagnostic dicts for the evaluator to consume.

        Returns list of dicts with keys: file, line, severity, message, tool.
        """
        for guard_result in tier1.results:
            if guard_result.name == "lsp" and guard_result.output:
                return self._parse_lsp_output(guard_result.output)
        return []

    @staticmethod
    def _parse_lsp_output(output: str) -> list[dict[str, Any]]:
        """Parse GuardResult output text back into structured diagnostics.

        The GuardResult._check_lsp output format is:
          ✗ file:line [tool] message
          ⚠ file:line [tool] message
          tool — clean
        """
        diags: list[dict[str, Any]] = []
        pattern = re.compile(r"^  [✗⚠] (.+?):(\d+) \[(.+?)\] (.+)")
        for line in output.split("\n"):
            m = pattern.match(line)
            if m:
                severity = "error" if line.startswith("  ✗") else "warning"
                diags.append(
                    {
                        "file": m.group(1),
                        "line": int(m.group(2)),
                        "severity": severity,
                        "message": m.group(4),
                        "tool": m.group(3),
                    }
                )
        return diags

    def run_precommit(self) -> bool:
        """Run pre-commit pipeline stages only. Returns True if commit should proceed."""
        config = load_pipeline_config(self.workdir, scan_root=self.scan_root)
        pipeline = Pipeline(
            config,
            self.workdir,
            llm=self.llm,
            persist_telemetry=self.persist_telemetry,
            scan_root=self.scan_root,
        )
        result = pipeline.run(
            {"id": "_precommit", "title": "pre-commit", "criteria": []}, trigger="pre-commit"
        )
        return bool(result.get("passed", True))


_DEGRADED_DETAIL_MAX = 220


def _format_degraded_detail(reasons: list[str]) -> str:
    """Comma-join the skip reasons, capped so the Overall line stays one line.

    DF-GITREINS-POC-83: the overall line is the LAST line of the summary, i.e.
    the one a scripted consumer parses, so it must stay a single line however
    many gates skipped. The cap truncates the DETAIL only — the DEGRADED token
    is always printed in full.
    """
    detail = ", ".join(dict.fromkeys(reasons))
    if len(detail) > _DEGRADED_DETAIL_MAX:
        detail = detail[: _DEGRADED_DETAIL_MAX - 1].rstrip(", ") + "…"
    return detail


# ── GR-175: the review scope every verdict records ──────────────────────────


class ReviewScope:
    """The two review scopes a judge run can judge under, in the reader's
    vocabulary: ``repo-read`` (``evaluator.file_scope: full`` — the GR-170
    default — the judge may reach anything in the worktree) and ``diff-only``
    (``file_scope: changed`` — the pre-loaded diff plus the mapped test files
    and the common root config artifacts the evaluator always allows).
    Recorded on every verdict so a reader never has to infer whether the judge
    could see beyond the diff."""

    REPO_READ = "repo-read"
    DIFF_ONLY = "diff-only"


def _diff_only_excludes(workdir: str) -> list[str]:
    """The file classes the diff-only scope leaves unread — named, never implied.

    The evaluator's ``changed`` policy always allows the mapped test files and
    the common root config artifacts on top of the diff, so nothing is excluded
    while the change set can actually be enumerated. When the enumeration
    FAILS (not a git workdir, a git error), the evaluator's own
    ``_compute_allowed_files`` collapses to that always-allow list and no test
    file can be reached — the verdict then says so explicitly (GR-175
    conjunct 3) instead of implying full-diff coverage.
    """
    import subprocess

    try:
        probe = subprocess.run(  # noqa: S607 - git resolved via PATH by design
            ["git", "diff", "--name-only"],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=workdir,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ["tests"]
    if probe.returncode != 0:
        return ["tests"]
    return []


def review_scope_record(config: dict[str, Any], workdir: str) -> tuple[str, list[str]]:
    """GR-175: the (scope, excludes) this run judged under, from the judge's
    own config — the same ``evaluator.file_scope`` the evaluator computes its
    allowed set from. ``repo-read`` is the default (no config, unknown or
    invalid value is treated as the GR-170 default ``full``)."""
    evaluator_cfg = (config or {}).get("evaluator", {})
    if not isinstance(evaluator_cfg, dict):
        evaluator_cfg = {}
    file_scope = str(evaluator_cfg.get("file_scope", "full")).strip().lower()
    if file_scope == "changed":
        return ReviewScope.DIFF_ONLY, _diff_only_excludes(workdir)
    return ReviewScope.REPO_READ, []


def review_scope_line(
    scope: str | None, excludes: list[str] | None, criterion_source: str | None
) -> str | None:
    """The ONE summary line naming the review scope (GR-175 conjunct 2), or
    None when the run carries no scope stamp — so unstamped summaries render
    exactly as before. A scope that excludes tests or config names them
    (conjunct 3); the criterion source rides the same line."""
    if not scope:
        return None
    if excludes:
        detail = f"changed files, excluding {', '.join(sorted(str(e) for e in excludes))}"
    elif scope == ReviewScope.DIFF_ONLY:
        detail = "changed files plus mapped tests and common config"
    else:
        detail = "whole worktree"
    if criterion_source:
        detail = f"{detail}; criteria source: {criterion_source}"
    return f"Review scope: {scope} ({detail})"


def criterion_source_for_verdict(verdict_obj: Any) -> str | None:
    """GR-175: where the graded criterion list came from — ``task`` (the
    task author's criteria) or ``task+derived`` (the judge proposed additional
    GR-176 criteria above the task's own). None when the record carries no
    verdict at all (a tier1-only run), so those shapes keep their historical
    keys rather than growing an empty claim."""
    items = getattr(verdict_obj, "items", None)
    if not isinstance(items, (list, tuple)):
        # Not a verdict-shaped object (a fake, a dict) — record nothing rather
        # than guess.
        return None
    if any(getattr(item, "derived", False) for item in items):
        return "task+derived"
    return "task"


class JudgeResult:
    """Result of running the judge pipeline."""

    def __init__(
        self,
        task_id: str,
        passed: bool = False,
        pipeline_result: dict[str, Any] | None = None,
        verdict: Verdict | None = None,
        tier1: Tier1Result | None = None,
        tier2: Verdict | None = None,
        provenance: dict[str, Any] | None = None,
    ) -> None:
        self.task_id = task_id
        self.passed = passed
        self.pipeline_result = pipeline_result or {}
        self.verdict = verdict
        self.tier1 = tier1  # Tier1Result from guard_manager.run_all()
        self.tier2 = tier2  # Verdict from AgenticEvaluator.evaluate()
        # REVIEW-GITREINS-030: credential-free identity of the client that
        # produced a tier2 verdict (model + base_url_source + api_key_source
        # sources). Empty for a judge that ran no LLM — absent, never null.
        self.provenance = provenance or {}
        # GR-171: the author-independent second pass's review block (its
        # findings, reviewer vs commit-author identities, self_review flag).
        # None unless the judge ran with ``review.second_pass: true`` —
        # absent from every persisted shape otherwise.
        self.second_pass_review: dict[str, Any] | None = None
        # GR-199: the second-opinion block — {ran, verdict?, summary, model}
        # or {ran, error} — recorded by ONE independent judge call when the
        # primary outcome FAILED or is tier1-only. None when the primary
        # outcome was a clean judged pass (no second call is made), so every
        # historical result shape is preserved.
        self.second_opinion: dict[str, Any] | None = None
        # GR-211: shared authoritative observation for state and persistence.
        self.working_tree_fingerprint: str | None = None
        # TRBL-135 (AC2): what the timeout teardown did to the detached
        # quality producers — {"triggered_by": "tier2_timeout", "terminated":
        # [...]} when the tier-2 wall clock tripped and live producers were
        # killed; None otherwise.
        self.producer_reap: dict[str, Any] | None = None
        # GR-195: the tier2 execution transcript — capped {tool_calls,
        # tool_calls_omitted} built from the evaluator's in-run tool record —
        # or None when the judge kept no record. Persisted under
        # ``stages.tier2.tool_calls`` by build_verdict_data; absent from every
        # persisted shape otherwise.
        self.tool_calls: dict[str, Any] | None = None
        # GR-197: the proof material this run observed — bounded entries with
        # the command, exit code and the OUTPUT TEXT the judge saw — or None
        # when the run kept no record. The persister writes it as a file beside
        # the verdict and adds a reference to it; absent from every persisted
        # shape otherwise (a run with no proof adds no key and no file).
        self.proof_outputs: dict[str, Any] | None = None
        # GR-204: the repository's declared verdict contract decision — verdict,
        # per-criterion outcomes/effects, blocking failures and unmapped arms.
        # None unless the protected-base review contract declares criteria.
        self.verdict_contract: dict[str, Any] | None = None
        # GR-175: the review scope this run judged under — ReviewScope.REPO_READ
        # (whole worktree) or ReviewScope.DIFF_ONLY (changed files + mapped
        # tests + common config) — and the file classes that scope left out.
        # None/[] until evaluate_task stamps it, so results built directly
        # (fakes, pre-GR-175 call sites) keep every historical shape.
        self.review_scope: str | None = None
        self.scope_excludes: list[str] = []
        # GR-216: deterministic sensitive-path / blast-radius findings. None
        # until a verdict surface derives them; an empty list adds no key.
        self.risk_rows: list[dict[str, Any]] | None = None
        # GR-217: advisory injection flags the tier-2 run's untrusted-input
        # scan produced (label + ≤200-char snippet each). Lifted from the
        # verdict shapes in evaluate_task; absent/[] otherwise, never read by
        # any gate or pass_class.
        self.injection_flags: list[dict[str, Any]] = []
        self.quality_snapshot = tier1.extra.get("quality_snapshot") if tier1 else None
        # DF-CRIER-529: criteria the legacy-path infra relief judged no grade
        # for (the provider 429/503 class) — set only when the relief fires;
        # empty so pass_class's ungraded-arms scan reads every other shape.
        self.ungraded_criteria: list[str] = []

    def _degraded_lane_reasons(self) -> list[str]:
        """``gate=reason`` for every gate that did no work this run.

        DF-GITREINS-POC-83: a run whose lanes skipped is a PARTIAL run, and the
        fresh-install dogfood proved the summary could still end in an
        unqualified ``Overall: PASS ✓`` — scripted consumers read that last line
        as full coverage. Reads BOTH shapes the judge can hold, because each
        path hides the skip somewhere else:

        * the legacy path keeps lane results on ``tier1.results``
          (``GuardResult.skipped`` / ``skip_reason``);
        * the pipeline path rebuilds ``tier1`` with ``results=[]`` and carries
          the same facts on the stage dict (``degraded`` /
          ``skipped_steps`` / ``degradation_reason``, see
          :meth:`engine.pipeline.StageResult.to_dict`).

        Reading only one shape leaves the marker dark on exactly one path.
        """
        reasons: list[str] = []
        if self.tier1 is not None:
            reasons.extend(
                f"{lane.name}={lane.skip_reason or 'reason not recorded'}"
                for lane in self.tier1.results
                if lane.skipped
            )
        stages = self.pipeline_result.get("stages")
        if isinstance(stages, dict):
            for stage_id, stage in stages.items():
                if not isinstance(stage, dict) or not stage.get("degraded"):
                    continue
                gates = "/".join(str(step) for step in stage.get("skipped_steps") or [])
                reason = stage.get("degradation_reason") or "reason not recorded"
                reasons.append(f"{stage_id}({gates or 'unknown checks'})={reason}")
        return reasons

    @property
    def summary(self) -> str:
        lines: list[str] = []

        if self.pipeline_result:
            stages = self.pipeline_result.get("stages", {})
            if not stages:
                lines.append(f"Judge Result: {self.task_id}")
            first_stage = not bool(lines)
            for stage_id, stage in stages.items():
                status = "PASS" if stage.get("passed") else "FAIL"
                degraded = " (DEGRADED - skipped checks)" if stage.get("degraded") else ""
                prefix = "" if first_stage else "\n"
                lines.append(f"{prefix}Stage {stage_id}: {status}{degraded}")
                first_stage = False
                # DF-GITREINS-POC-16: a stage that graded LESS than the guard
                # gate must say so out loud — a green verdict on a
                # secrets-only tier1 is not evidence the tree passes.
                warning = degradation_warning(stage)
                if warning:
                    lines.append(f"  {warning}")
                summary = stage.get("summary", "")
                if summary:
                    lines.append(f"  {summary}")
        else:
            lines.append(f"Judge Result: {self.task_id}")

        # GR-175: the verdict states the review scope in ONE line so a reader
        # never has to infer whether the judge could see beyond the diff. The
        # criterion source rides the same line; nothing renders on an
        # unstamped result, so historical summaries are byte-identical. The
        # Overall line stays LAST (DF-GITREINS-POC-83).
        tier2_for_scope = self.tier2
        if tier2_for_scope is None and self.pipeline_result:
            tier2_for_scope = _find_pipeline_verdict(self.pipeline_result)
        scope_line = review_scope_line(
            self.review_scope,
            self.scope_excludes,
            criterion_source_for_verdict(tier2_for_scope),
        )
        if scope_line:
            lines.append(f"\n{scope_line}")

        # Legacy verdict items
        if self.verdict:
            lines.append(f"\nTier 2 (Agentic Evaluator): {self.verdict.verdict}")
            from engine.evaluator import item_glyph

            for item in self.verdict.items:
                # GR-205: the grade cites the rubric band it matched (additive
                # — a band-less item renders exactly as before).
                band = getattr(item, "rubric_band", None)
                band_tag = f" [band: {band}]" if band else ""
                lines.append(
                    f"  {item_glyph(item.status)} {item.criterion}{band_tag}: {item.detail}"
                )
            # GR-178: what the judge could NOT verify is listed separately and
            # routed to a human — it is not a pass, and burying it among the
            # graded items would let a reader mistake silence for coverage.
            from engine.gate import STATUS_NOT_VERIFIABLE

            not_verifiable = [i for i in self.verdict.items if i.status == STATUS_NOT_VERIFIABLE]
            if not_verifiable:
                lines.append("\nCould NOT verify — needs human review (NOT_VERIFIABLE):")
                for item in not_verifiable:
                    reason = item.not_verifiable_reason or "no settling step named"
                    lines.append(f"  — {item.criterion}: {reason}")
            # GR-179: the graded failure-mode block is listed per entry — what
            # can still go wrong, where, its trigger, what would detect it and
            # whether a test in this change covers it. Nothing renders for an
            # empty block, so an ordinary summary is unchanged; degradation
            # flags stay where failure_mode_summary_flags appended them (the
            # verdict's own summary string), untouched by this section.
            if self.verdict.failure_modes:
                lines.append("\nFailure modes (what can still go wrong):")
                for fm in self.verdict.failure_modes:
                    coverage = (
                        "covered in this PR" if fm.covered_in_this_pr else "NOT covered in this PR"
                    )
                    lines.append(
                        f"  — {fm.what or 'unnamed'}"
                        f" (at {fm.where or 'unknown location'});"
                        f" trigger: {fm.trigger or 'unspecified'};"
                        f" detected by: {fm.detected_by or 'nothing — uncovered'};"
                        f" {coverage}"
                    )

        # GR-214: the coverage-honesty block — the review's declared blind
        # spots render beside the verdict items so a reader never mistakes
        # silence for coverage. Nothing renders when the verdict carries no
        # block, so an ordinary summary is unchanged.
        not_reviewed = getattr(self.verdict, "not_reviewed", None)
        if isinstance(not_reviewed, NotReviewed):
            lines.append("\nNot reviewed (coverage honesty):")
            reason = (not_reviewed.reason or "").strip() or "no reason recorded"
            lines.append(f"  basis: {reason}")
            for area in not_reviewed.areas:
                lines.append(f"  — {area.strip()}")

        if self.quality_snapshot and not self.pipeline_result.get("stages"):
            from engine.quality_metrics import format_quality_snapshot

            # quality_snapshot is stored through Tier1Result.extra (dict[str, object]),
            # so its static type here is `object`; the snapshot is a dict by
            # construction (read_quality_snapshot -> dict[str, Any]).
            snapshot = cast("dict[str, Any]", self.quality_snapshot)
            quality_line = format_quality_snapshot(snapshot)
            if quality_line:
                lines.append(f"\n{quality_line}")

        if self.risk_rows:
            lines.append("\nAdvisory risk rows (ungraded):")
            for row in self.risk_rows:
                lines.append(f"  — {row['kind']}: {row['reason']}")
                lines.append(f"    Paths: {', '.join(row['paths'])}")

        # GR-217: the advisory injection flags render beside the verdict so a
        # reader sees attempts to steer the judge inside the reviewed change.
        # Nothing renders on a flag-free run, so ordinary summaries are
        # byte-identical.
        if self.injection_flags:
            lines.append("\nAdvisory injection flags (untrusted-input scan):")
            for flag in self.injection_flags:
                lines.append(f"  — {flag['label']}: {flag['snippet']}")

        # DF-GITREINS-POC-83: a run with skipped lanes is a DEGRADED (partial)
        # run, and this is the LAST line — the one scripted consumers parse.
        # Never let it read as an unqualified pass: a fresh-install dogfood
        # printed `Overall: PASS ✓` while lint/tests/lsp had all skipped, so
        # exit-code-0 consumers saw full coverage that never ran. The marker is
        # a suffix, so `"Overall: PASS" in stdout` keeps working for readers
        # that never expected it.
        overall = f"Overall: {'PASS ✓' if self.passed else 'FAIL ✗'}"
        degraded_reasons = self._degraded_lane_reasons()
        if degraded_reasons:
            overall = f"{overall} [DEGRADED — skipped: {_format_degraded_detail(degraded_reasons)}]"
        lines.append(f"\n{overall}")
        return "\n".join(lines)


def judge_result_to_dict(task_id: str, workdir: str, result: Any) -> dict[str, Any]:  # noqa: ANN401 - legacy and pipeline result shapes
    """Standard judge result dict shared by MCP judge.status and CLI --status.

    Shape: task_id / passed / workdir / tier1_passed / verdict / items /
    summary (items only present when a Tier 2 verdict exists). Handles
    both result shapes: the legacy path (``result.tier2``) and the
    pipeline path (verdict buried in ``pipeline_result.stages[].steps[].data``).
    """
    d: dict[str, Any] = {
        "task_id": task_id,
        "passed": result.passed,
        "workdir": workdir,
        "tier1_passed": result.tier1.passed if result.tier1 else None,
    }
    # GR-166: `passed` alone cannot tell a judged pass from a Tier 1-only one,
    # and 49 of 297 stored passes were the latter. Every machine-readable
    # status carries the class so a consumer never has to infer it.
    from engine.gate import PASS_CLASS_TIER1_ONLY, pass_class

    result_class = pass_class(result)
    d["pass_class"] = result_class
    d["tier2_skipped"] = result_class == PASS_CLASS_TIER1_ONLY
    quality_snapshot = getattr(result, "quality_snapshot", None)
    if quality_snapshot is not None:
        d["quality_snapshot"] = quality_snapshot
    # GR-146: surface the Tier-1 data-protection evidence (counts + redacted
    # findings) in the judge status dict, so the machine-readable verdict names
    # what the shared policy detected. Values are already scrubbed by the lane.
    tier1 = getattr(result, "tier1", None)
    if tier1 is not None:
        data_protection = (getattr(tier1, "extra", None) or {}).get("data_protection")
        if data_protection is not None:
            d["data_protection"] = data_protection
    tier2 = result.tier2
    if tier2 is None and result.pipeline_result:
        tier2 = _find_pipeline_verdict(result.pipeline_result)
    # GR-175: review scope and criterion source ride every machine-readable
    # status — present only when the run carries the stamp, so results built
    # without one (pre-GR-175 verdicts, fakes) read exactly as before
    # (absent, never null).
    review_scope = getattr(result, "review_scope", None)
    if isinstance(review_scope, str) and review_scope:
        d["review_scope"] = review_scope
        scope_excludes = getattr(result, "scope_excludes", None)
        if isinstance(scope_excludes, list) and scope_excludes:
            d["scope_excludes"] = [str(entry) for entry in scope_excludes]
    criterion_source = criterion_source_for_verdict(tier2) if review_scope else None
    if criterion_source:
        d["criterion_source"] = criterion_source
    if tier2:
        d["verdict"] = tier2.verdict
        # TRBL-135 (AC2): the first-class outcome rides the machine-readable
        # status too — present only when the run ended on the wall clock.
        if getattr(tier2, "outcome", None):
            d["outcome"] = str(tier2.outcome)
        d["items"] = [
            {
                # GR-205: when the item carries a rubric band, the explanation
                # (detail) serializes AHEAD of the verdict (status), the band
                # in between; band-less items keep the historical key order
                # (criterion → status → detail), so pre-existing results read
                # byte-identically.
                **(
                    {
                        "criterion": i.criterion,
                        "detail": i.detail,
                        "rubric_band": i.rubric_band,
                        "status": i.status,
                    }
                    if getattr(i, "rubric_band", None)
                    else {
                        "criterion": i.criterion,
                        "status": i.status,
                        "detail": i.detail,
                    }
                ),
                **(
                    {"resolution_probability": i.resolution_probability}
                    if getattr(i, "resolution_probability", None) is not None
                    else {}
                ),
                **({"cited_path": i.cited_path} if getattr(i, "cited_path", None) else {}),
                # GR-251: when the deterministic citation pass downgraded this
                # item, the WHY rides the machine-readable status additively —
                # the check reason and the raw citation text — so consumers can
                # tell evaluator mechanics from product defects. Absent (never
                # null) for judge-decided and non-downgraded items, so the
                # historical dict shape is untouched otherwise.
                **(
                    {
                        "citation_downgrade_reason": i.citation_downgrade_reason,
                        "citation": i.citation_downgrade_citation,
                    }
                    if getattr(i, "citation_downgrade_reason", None)
                    else {}
                ),
                **({"derived": True} if getattr(i, "derived", False) else {}),
            }
            for i in tier2.items
        ]
        d["summary"] = tier2.summary
        # GR-179: the graded failure-mode block rides the machine-readable
        # status additively — present only when the verdict carries entries,
        # so the historical dict shape is untouched otherwise.
        failure_modes = getattr(tier2, "failure_modes", None)
        if failure_modes:
            d["failure_modes"] = [
                {
                    "what": getattr(fm, "what", ""),
                    "where": getattr(fm, "where", ""),
                    "trigger": getattr(fm, "trigger", ""),
                    "detected_by": getattr(fm, "detected_by", ""),
                    "covered_in_this_pr": bool(getattr(fm, "covered_in_this_pr", False)),
                }
                for fm in failure_modes
            ]
        # GR-214: the coverage-honesty block rides the machine-readable status
        # additively — present only when the verdict carries a block, so the
        # historical dict shape is untouched otherwise (absent, never null).
        not_reviewed = getattr(tier2, "not_reviewed", None)
        if isinstance(not_reviewed, NotReviewed):
            d["not_reviewed"] = {
                "reason": not_reviewed.reason,
                "areas": list(not_reviewed.areas),
            }
        # GR-215: the advisory standards-lens block rides the machine-readable
        # status additively, alongside pass_class: the findings (each citing a
        # named repo rule) whenever the verdict carries the array, and the
        # ``standards_lens`` ran/reason record whenever the verdict carries
        # one. Advisory only — pass_class was computed above and is never
        # re-read here, so the lens cannot move the gate.
        standards_findings = getattr(tier2, "standards_findings", None)
        if isinstance(standards_findings, list):
            d["standards_findings"] = standards_findings
        standards_lens = getattr(tier2, "standards_lens", None)
        if isinstance(standards_lens, dict) and standards_lens:
            d["standards_lens"] = standards_lens
        # REVIEW-GITREINS-030: the status dict names WHO judged — model,
        # base_url_source, api_key_source — resolved from the judge's own
        # client via engine.usage.provenance_fields() and carried on the result
        # (see Judge.evaluate_task). Only the source names are stamped: never
        # the key value, never the endpoint URL. A judge without a client (or a
        # fake without identity attributes) adds nothing, so the historical
        # dict shape is byte-identical for it.
        provenance = getattr(result, "provenance", None)
        if isinstance(provenance, dict):
            for key in _PROVENANCE_KEYS:
                value = provenance.get(key)
                if isinstance(value, str) and value:
                    d[key] = value
    # GR-171: surface the author-independent second pass in the machine-
    # readable status too — findings (severity, file:line, detection) plus
    # reviewer vs commit-author identity and the self_review flag. Absent
    # when the pass did not run, so the historical dict shape is untouched.
    review = getattr(result, "second_pass_review", None)
    if isinstance(review, dict) and review:
        d["review"] = review
    # GR-199: the independent second-opinion block rides the machine-readable
    # status additively — present ONLY when a second judgment was made (FAIL
    # or tier1-only primary outcomes). It is recorded evidence for the human
    # reviewer: the merge gate reads the primary verdict + pass_class and
    # never consults this block.
    second_opinion = getattr(result, "second_opinion", None)
    if isinstance(second_opinion, dict) and second_opinion:
        d["second_opinion"] = dict(second_opinion)
    # GR-216: advisory-only risk rows reach the status dict additively. They
    # are derived after pass/pass_class and never participate in either.
    from engine.risk_rows import risk_rows_for_result

    risk_rows = risk_rows_for_result(workdir, result)
    if risk_rows:
        d["risk_rows"] = risk_rows
        risk_lines = ["Advisory risk rows (ungraded):"]
        for row in risk_rows:
            risk_lines.append(f"  — {row['kind']}: {row['reason']}")
            risk_lines.append(f"    Paths: {', '.join(row['paths'])}")
        existing_summary = d.get("summary", "")
        d["summary"] = "\n".join(filter(None, [existing_summary, *risk_lines]))
    # GR-217: the tier-2 run's advisory injection flags ride the machine-
    # readable status additively — the labels + snippets the zero-LLM scan
    # found inside the run's fenced untrusted segments. Key absent when the
    # list is empty, so flag-free results serialize byte-identically; the
    # field never participates in pass / pass_class.
    injection_flags = getattr(result, "injection_flags", None)
    if isinstance(injection_flags, list) and injection_flags:
        d["injection_flags"] = [
            {"label": str(f.get("label", "")), "snippet": str(f.get("snippet", ""))}
            for f in injection_flags
            if isinstance(f, dict)
        ]
    return d


def _find_pipeline_verdict(pipeline_result: dict[str, Any]) -> Verdict | None:
    """Extract the structured ai_eval verdict from a compiled pipeline result."""
    for stage in (pipeline_result.get("stages") or {}).values():
        for step in stage.get("steps") or []:
            data = step.get("data") or {}
            if data.get("verdict"):
                items = [
                    VerdictItem(
                        criterion=i.get("criterion"),
                        status=i.get("status"),
                        detail=i.get("detail"),
                        derived=bool(i.get("derived", False)),
                        # GR-205: the band rides the reconstruction the same
                        # way derived does, so a reader of the reconstructed
                        # verdict (status dict, persistence) sees the band the
                        # grade cited. Absent → None, historical shape.
                        rubric_band=i.get("rubric_band") or None,
                    )
                    for i in (data.get("items") or [])
                ]
                # TRBL-135 (AC1/AC2): the reconstructed verdict keeps the
                # run's first-class outcome and context census, so a reader
                # of the reconstructed object (merge gate, status dict,
                # persistence) sees the timeout and the prompt/diff sizes
                # the evaluator recorded. Absent → None, historical shape.
                stats = data.get("context_stats")
                # GR-214: the coverage-honesty block rides the reconstruction
                # the same way outcome/context_stats do, so a reader of the
                # reconstructed verdict sees the review's declared blind
                # spots. Absent → None, never fabricated.
                nr_raw = data.get("not_reviewed")
                not_reviewed = None
                if isinstance(nr_raw, dict):
                    areas = [str(a) for a in (nr_raw.get("areas") or []) if str(a).strip()]
                    if str(nr_raw.get("reason", "") or "").strip() or areas:
                        not_reviewed = NotReviewed(
                            reason=str(nr_raw.get("reason", "") or ""),
                            areas=areas,
                        )
                # GR-215: the advisory standards-lens block reconstructs the
                # same way, so the reconstructed verdict (status dict,
                # persistence) carries the findings and the ran/reason record
                # exactly as the live evaluator produced them. Absent → None,
                # never fabricated.
                sf_raw = data.get("standards_findings")
                lens_raw = data.get("standards_lens")
                return Verdict(
                    verdict=str(data.get("verdict")),
                    items=items,
                    summary=str(data.get("summary", "")),
                    outcome=data.get("outcome") if isinstance(data.get("outcome"), str) else None,
                    context_stats=dict(stats) if isinstance(stats, dict) else None,
                    not_reviewed=not_reviewed,
                    standards_findings=(list(sf_raw) if isinstance(sf_raw, list) else None),
                    standards_lens=(
                        dict(lens_raw) if isinstance(lens_raw, dict) and lens_raw else None
                    ),
                )
    return None
