"""Read-only preview of the judge's pipeline and protected review policy."""

from dataclasses import asdict
from pathlib import Path
from typing import Any

from engine.llm import LLMClient
from engine.pipeline import load_pipeline_config
from engine.review_contract import (
    GitPolicySource,
    ReviewLoadContext,
    load_review_contract,
    resolve_review_policy,
)


def explain_config(
    workdir: str, base_ref: str = "origin/main", head_ref: str = "HEAD"
) -> dict[str, Any]:
    """Resolve the same inputs as Judge without running any stage or provider request.

    Gate outcomes depending on future stage results or findings are unknown, not
    passes. The hash is the protected review contract's hash, not a hash of
    the separate working-tree pipeline configuration.
    """
    root = Path(workdir)
    source = GitPolicySource(root)
    try:
        changed = source.changed_files(base_ref, head_ref)
    except OSError:
        if not (root / ".gitreins" / "review.yaml").exists():
            # Judge falls back to its legacy route when no review file exists.
            changed = ()
            policy = None
        else:
            changed = ()
            policy = resolve_review_policy(
                load_review_contract(ReviewLoadContext(root, base_ref, head_ref, base_ref, source)),
                changed_files=changed,
            )
    else:
        policy = resolve_review_policy(
            load_review_contract(ReviewLoadContext(root, base_ref, head_ref, base_ref, source)),
            changed_files=changed,
        )
    config = load_pipeline_config(workdir)
    client = LLMClient()
    gates: list[dict[str, Any]] = []
    if policy is None:
        gates.append(
            {
                "id": "review_policy",
                "status": "skip",
                "reason": "Judge uses the legacy route when policy resolution is unavailable.",
            }
        )
    else:
        errors = [item.message for item in policy.diagnostics if item.severity == "error"]
        gates.append(
            {
                "id": "review_policy",
                "status": "fail" if errors else "pass",
                "reason": (
                    "; ".join(errors) if errors else "Protected policy resolved without errors."
                ),
            }
        )
        for criterion in policy.verdict.criteria:
            gates.append(
                {
                    "id": f"criterion:{criterion.id}",
                    "status": "unknown",
                    "reason": "Requires a graded judge result.",
                    "blocking": criterion.blocking,
                }
            )
    for stage in config.get("pipeline", {}).get("stages", []):
        condition = stage.get("condition")
        triggers = stage.get("on", ["pre-eval", "pre-commit"])
        if policy is not None and not policy.passed:
            status, reason = (
                "skip",
                "Protected policy errors stop the judge before pipeline execution.",
            )
        elif "pre-eval" not in triggers:
            status, reason = "skip", "Stage does not match the pre-eval trigger."
        elif condition == "false":
            status, reason = "skip", "Stage condition is false."
        elif condition in (None, "", "true", "always"):
            status, reason = (
                "unknown",
                "Stage would run; its outcome requires execution.",
            )
        else:
            status, reason = (
                "unknown",
                "Condition requires task or prior stage results.",
            )
        steps = stage.get("steps") or [stage]
        for step in steps:
            gates.append(
                {
                    "id": step.get("id", stage.get("id")),
                    "stage": stage.get("id"),
                    "type": step.get("type"),
                    "condition": condition,
                    "status": status,
                    "reason": reason,
                    "on_fail": step.get("on_fail"),
                }
            )
    return {
        "review_policy": asdict(policy) if policy is not None else None,
        "config_hash": policy.config_hash if policy is not None else None,
        "changed_files": changed,
        "model": client.model,
        "provider": client.provider,
        "pipeline": config.get("pipeline", {}),
        "gate_evaluations": gates,
        "finding_trace": "Not available: no findings exist until a judge runs.",
        "note": "No guards or model requests executed; pending gates are not passing verdicts.",
    }
