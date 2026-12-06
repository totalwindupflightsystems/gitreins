"""
MCP Server — stdio transport exposing task.* and commit() tools.

Primary AI coding agents (Pi, Claude, Hermes, Codex) connect via stdio
and use these tools to manage tasks and commit code through the harness.

Implements proper JSON-RPC 2.0 framing over line-delimited stdio.
Messages can span multiple lines — we buffer until we have complete JSON.
"""

import inspect
import json
import logging
import os
import subprocess
import sys
import threading
import time
from typing import Any, cast

from engine.eval_cap import EvalCap
from engine.guard_manager import GuardManager
from engine.job_store import (
    WORKER_KIND_THREAD,
    JobHeartbeat,
    acquire_resume_lease,
    cap_from_dict,
    cap_to_dict,
    find_running_job,
    job_dir,
    load_job,
    make_job,
    release_resume_lease,
    save_job,
    worker_identity,
    worker_liveness,
)
from engine.judge import Judge, judge_result_to_dict
from engine.llm import LLMClient
from engine.propagate import Propagator
from engine.resolution import resolution_config
from engine.resolution import resolve as resolve_question
from engine.task_manager import CriterionError, Task, TaskManager, validate_task_criteria
from engine.version import __version__
from gitreins.cli import DEFAULT_GITREINS_CONFIG, load_config

# DF-GITREINS-POC-78: wall-clock ceiling for background evaluation jobs whose
# config leaves max_seconds unlimited (-1). Long enough for a full tier1+tier2
# evaluation (the host-configured cap in .gitreins/config.yaml is 60m), short
# enough that a hung network connect inside a guard cannot stall a job record
# in `running` forever — the evaluator's own hard-cap check ends the run.
_JOB_MAX_SECONDS_FLOOR = 3600.0

# DF-GITREINS-POC-78: hermetic-test seam — set to "1" to skip the worker's
# real-wire credential probe (stubbed evaluation tests patch Judge.evaluate_task
# and have no wire; the probe would turn them red without proving anything).
GITREINS_SKIP_LLM_PROBE_ENV = "GITREINS_SKIP_LLM_PROBE"

# MCP_NOISE_FIX: suppress debug spam from mcp package
logging.basicConfig(level=logging.WARNING, stream=sys.stderr, force=True)

logger = logging.getLogger("gitreins.mcp")

# DF-GITREINS-POC-5: one source of truth for the identity a connecting client
# sees. `initialize` used to answer with a hardcoded "0.1.0" that disagreed
# with the installed release (CLI/README 0.14.0), so a client reasoning about
# the tool surface from serverInfo.version reasoned about the PoC.
SERVER_NAME = "gitreins"

# DF-GITREINS-POC-20: the protocol revisions this server actually implements,
# NEWEST FIRST. All four share the session `initialize` handshake and the
# tools-only capability surface this stdio server offers (`initialize` →
# `notifications/initialized` → `tools/list` → `tools/call`), which is why
# they can be advertised together; the additions each revision brought
# (streamable HTTP and auth in 2025-03-26, elicitation and structured tool
# output in 2025-06-18, icons/tasks/URL-mode elicitation in 2025-11-25) are
# optional for a tools-only server.
#
# 2026-07-28 is deliberately NOT advertised: that revision removed the
# initialize handshake altogether, made MCP stateless, moved version
# negotiation into each request's `_meta`, and made `server/discover`
# mandatory — none of which this session-oriented stdio server implements.
# A 2026-07-28 client probes with `server/discover`, gets -32601 here, and
# per that revision's backward-compatibility guidance should fall back to
# `initialize`; the negotiation note on stderr says so.
SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
# The newest revision this server implements — the value it answers with when
# it cannot echo the client's request. Never a claim of "latest published".
PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]


def negotiate_protocol_version(requested: object) -> tuple[str, str | None]:
    """Return ``(revision_to_answer_with, mismatch_note)``.

    MCP version negotiation: a server that supports the client's requested
    revision MUST answer with that same revision; otherwise it answers with a
    revision it does support, and the client decides whether to proceed.

    *mismatch_note* is ``None`` when the request is echoed, else one line
    naming what the client asked for, what it got, and what else is on offer —
    the caller writes it to stderr (stdout is protocol-pure).
    """
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested, None
    if not isinstance(requested, str) or not requested.strip():
        return PROTOCOL_VERSION, (
            f"protocol negotiation: client sent no protocolVersion; "
            f"answering with {PROTOCOL_VERSION} "
            f"(supported: {', '.join(SUPPORTED_PROTOCOL_VERSIONS)})"
        )
    return PROTOCOL_VERSION, (
        f"protocol negotiation: client requested {requested!r}, which this server "
        f"does not implement; answering with {PROTOCOL_VERSION} "
        f"(supported: {', '.join(SUPPORTED_PROTOCOL_VERSIONS)}). A 2026-07-28 "
        f"client probes with `server/discover` (-32601 here) and should then "
        f"fall back to `initialize`."
    )


def tool_argument_error(handler: object, tool_args: object) -> str | None:
    """Return a client-safe reason the arguments cannot bind, or ``None``.

    DF-GITREINS-POC-92: ``tools/call`` used to call ``handler(**arguments)``
    bare, so an argument mismatch escaped into the generic ``-32000`` handler
    as a raw Python ``TypeError`` string —
    ``"GitReinsMCPServer._task_complete() missing 1 required positional
    argument: 'id'"`` — leaking the internal class, method and parameter list
    to any MCP client that sent an incomplete ``arguments`` object.

    Resolving the binding against the handler's signature *before* the call
    both classifies the mismatch as JSON-RPC ``-32602`` (invalid params, which
    is what a caller-side argument error is) and lets this function name the
    offending arguments itself, so the client-facing message never echoes the
    Python signature. A ``TypeError`` raised *inside* a handler body is left
    to the generic server-error path, where it belongs.

    ``None`` means "let the call proceed": callables with no introspectable
    signature (C builtins, some callable objects) cannot be checked here.
    """
    if not isinstance(tool_args, dict):
        return "arguments must be a JSON object"
    try:
        signature = inspect.signature(handler)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    parameters = signature.parameters
    accepts_extra = any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )
    unexpected = sorted(name for name in tool_args if name not in parameters and not accepts_extra)
    missing = sorted(
        name
        for name, parameter in parameters.items()
        if name not in tool_args
        and parameter.default is inspect.Parameter.empty
        and parameter.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    )
    if not missing and not unexpected:
        try:
            signature.bind(**tool_args)
        except TypeError:
            # e.g. a positional-only parameter supplied by keyword: bindable
            # neither as a field nor as a keyword. Name it, nothing else.
            return "arguments do not match the tool's parameters"
        return None
    reasons = []
    if missing:
        reasons.append(f"missing required argument(s): {', '.join(missing)}")
    if unexpected:
        reasons.append(f"unexpected argument(s): {', '.join(unexpected)}")
    return "; ".join(reasons)


def tier1_guard_config(workdir: str) -> dict[str, Any]:
    """Load the guards configuration a Tier 1 run must use for *workdir*.

    Tier 1 is the repo's own gate, so every surface that runs it must read the
    repo's own ``<workdir>/.gitreins/config.yaml``. ``guard.run`` already did
    (through ``_guard_manager_for``); the judge-driven paths — ``judge.evaluate``,
    ``task.complete``'s background worker, and the default-workdir ``commit`` —
    used to construct ``Judge`` with no ``guard_config``, which
    ``Judge.__init__`` coerced to ``{}`` and handed to ``GuardManager``. That
    made one gate grade two ways on the same repo: ``guard.run`` used the
    configured tests command / budgets while judge-driven Tier 1 silently used
    the built-in defaults (``hook_timeout`` 300s, ``test_timeout`` 1200s), and
    server boot printed a hook-budget WARN quoting those defaults on a repo
    whose config was explicitly consistent (DF-GITREINS-MCP-2).

    This is the SAME loader ``guard.run`` uses (``gitreins.cli.load_config``),
    so there is one parser and one truth. A repo with no config keeps the
    historical fallback: an empty dict, and ``GuardManager``'s own defaults —
    the refusal for a config-less repo lives in ``_guard_manager_for``, where
    ``guard.run``/cross-repo ``commit`` need it. Judging an unconfigured repo
    is not an error.
    """
    return load_config(workdir)


class GitReinsMCPServer:
    """MCP server that primary agents connect to via stdio."""

    def __init__(self, workdir: str = "."):
        self.workdir = os.path.abspath(workdir)
        self.tasks = TaskManager(workdir)
        self.llm = LLMClient()
        self.judge = Judge(self.llm, workdir, guard_config=tier1_guard_config(self.workdir))
        self._initialized = False

        # Runtime-configurable state (hot-reloaded via configure tool)
        self._configured = False

        # Background evaluation jobs (DF-003): judge.evaluate / task.complete
        # dispatch the full pipeline here so tool calls return well under the
        # ~300s client-side cap. Job record shape:
        #   {"id", "status": running|complete|error, "task_id", "workdir",
        #    "result": dict|None, "error": str|None, "started_at": float}
        self._jobs: dict[str, dict[str, Any]] = {}
        self._jobs_lock = threading.Lock()
        # Serializes the actual evaluate_task call — evaluation jobs run ONE
        # at a time per server instance (parallel judges contend on
        # ports/tmp and on the shared .gitreins/history git storage).
        self._eval_lock = threading.Lock()

        self._tools = {
            "configure": self._configure,
            "task.create": self._task_create,
            "task.start": self._task_start,
            "task.complete": self._task_complete,
            "task.list": self._task_list,
            "task.get": self._task_get,
            "task.delete": self._task_delete,
            "commit": self._commit,
            "guard.run": self._guard_run,
            "judge.evaluate": self._judge_evaluate,
            "judge.status": self._judge_status,
            "quality.status": self._quality_status,
            "propagate": self._propagate,
            "context.resolve": self._context_resolve,
            "repo.init": self._repo_init,
        }

    def _tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "configure",
                "description": "Hot-reload the MCP server's LLM configuration at runtime. Sets environment variables and recreates the LLM client so subsequent tool calls (judge.evaluate, task.complete) use the new config. Works with any MCP client — no config file editing or server restart needed.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "env": {
                            "type": "object",
                            "description": 'Dict of environment variables to set (e.g. {"DEEPSEEK_API_KEY": "sk-xxx", "OPENROUTER_API_KEY": "sk-xxx"}). These are pushed into os.environ so the LLM client picks them up on next init.',
                            "additionalProperties": {"type": "string"},
                        },
                        "model": {
                            "type": "string",
                            "description": "Override the default model (e.g. 'deepseek-v4-flash'). Sets GITREINS_LLM_MODEL.",
                        },
                        "base_url": {
                            "type": "string",
                            "description": "Override the API base URL (e.g. 'https://api.deepseek.com/v1'). Sets GITREINS_LLM_BASE_URL.",
                        },
                        "provider": {
                            "type": "string",
                            "enum": ["openai", "anthropic"],
                            "description": "Override provider detection. Sets GITREINS_LLM_PROVIDER.",
                        },
                    },
                },
            },
            {
                "name": "repo.init",
                "description": "Create .gitreins/config.yaml (default config) in the target repo so guard.run works from MCP-only clients without the CLI.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workdir": {
                            "type": "string",
                            "description": "Absolute path to the git repo. Defaults to the MCP server's workdir. The path must exist and be a directory — a missing path is refused with an error, never read as an empty store.",
                        },
                    },
                },
            },
            {
                "name": "task.create",
                "description": "Create a new task with criteria that must be met before commit. Each criterion must carry a failure condition ('FAILIF: ...') and a proof ('PROOF: <command or path:line>'); a criterion missing either is refused with criterion_validation_failed unless allow_thin is set. The built-in default policy is warn (create + report); a repo can set criteria.enforce: refuse|warn|off in .gitreins/config.yaml.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "type": "string",
                            "description": "Unique task ID (e.g., 'login-endpoint')",
                        },
                        "title": {"type": "string", "description": "Human-readable title"},
                        "criteria": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "List of completion criteria — each must be verified and must carry 'FAILIF: <condition>' and 'PROOF: <command or path:line>'",
                        },
                        "allow_thin": {
                            "type": "boolean",
                            "description": "Create the task even when a criterion is missing its failure condition (FAILIF:) or proof (PROOF:); downgrades the refusal to a warning for this call. Default false.",
                        },
                        "workdir": {
                            "type": "string",
                            "description": "Absolute path to the repo. Tasks are stored in <workdir>/.gitreins/tasks.yaml. Defaults to the MCP server's workdir. The path must exist and be a directory — a missing path is refused with an error, never read as an empty store.",
                        },
                    },
                    "required": ["id", "title", "criteria"],
                },
            },
            {
                "name": "task.start",
                "description": "Mark a task as in-progress.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Task ID to start"},
                        "workdir": {
                            "type": "string",
                            "description": "Absolute path to the repo containing the task. Defaults to the MCP server's workdir. The path must exist and be a directory — a missing path is refused with an error, never read as an empty store.",
                        },
                    },
                    "required": ["id"],
                },
            },
            {
                "name": "task.complete",
                "description": "Mark a task as complete. Triggers evaluation if LLM is configured.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Task ID to complete"},
                        "workdir": {
                            "type": "string",
                            "description": "Absolute path to the repo containing the task. Defaults to the MCP server's workdir. The path must exist and be a directory — a missing path is refused with an error, never read as an empty store.",
                        },
                    },
                    "required": ["id"],
                },
            },
            {
                "name": "task.list",
                "description": "List all tasks, optionally filtered by status.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "status": {
                            "type": "string",
                            "enum": ["pending", "in_progress", "complete"],
                            "description": "Filter by status",
                        },
                        "workdir": {
                            "type": "string",
                            "description": "Absolute path to the repo. Defaults to the MCP server's workdir. The path must exist and be a directory — a missing path is refused with an error, never read as an empty store.",
                        },
                    },
                },
            },
            {
                "name": "task.get",
                "description": "Get a task by ID.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Task ID"},
                        "workdir": {
                            "type": "string",
                            "description": "Absolute path to the repo containing the task. Defaults to the MCP server's workdir. The path must exist and be a directory — a missing path is refused with an error, never read as an empty store.",
                        },
                    },
                    "required": ["id"],
                },
            },
            {
                "name": "task.delete",
                "description": "Delete a task by ID.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Task ID to delete"},
                        "workdir": {
                            "type": "string",
                            "description": "Absolute path to the repo containing the task. Defaults to the MCP server's workdir. The path must exist and be a directory — a missing path is refused with an error, never read as an empty store.",
                        },
                    },
                    "required": ["id"],
                },
            },
            {
                "name": "commit",
                "description": "Create a git commit. Runs guards first. Rejects if guards fail.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "message": {"type": "string", "description": "Commit message"},
                        "workdir": {
                            "type": "string",
                            "description": "Absolute path to the repo to commit in. The in-progress task gate, Tier 1 guards and the git commit all resolve against it. Defaults to the MCP server's workdir. The path must exist and be a directory — a missing path is refused with an error, never read as an empty store.",
                        },
                    },
                    "required": ["message"],
                },
            },
            {
                "name": "guard.run",
                "description": "Run Tier 1 static guards (secrets, lint, tests). Optional dead_code for dead-code detection. Optional workdir for cross-repo use.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workdir": {
                            "type": "string",
                            "description": "Absolute path to the repo to guard. Defaults to the MCP server's workdir. The path must exist and be a directory — a missing path is refused with an error, never read as an empty store.",
                        },
                        "dead_code": {
                            "type": "boolean",
                            "description": "Enable dead-code detection (Python AST-based). Overrides config.",
                            "default": False,
                        },
                    },
                },
            },
            {
                "name": "judge.evaluate",
                "description": "Run full evaluation pipeline (Tier 1 + Tier 2) on a task. By default the evaluation runs in a background job and the call returns immediately with a job_id — poll judge.status for the result. Pass wait=true for the legacy synchronous behavior (block until done, return the full result). Caps can be set individually or via legacy eval_cap string.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Task ID to evaluate"},
                        "workdir": {
                            "type": "string",
                            "description": "Absolute path to the repo containing the task. Defaults to the MCP server's workdir. The path must exist and be a directory — a missing path is refused with an error, never read as an empty store.",
                        },
                        "wait": {
                            "type": "boolean",
                            "description": "If true, block until the evaluation finishes and return the full result dict (legacy synchronous behavior). If false (default), dispatch a background job and return immediately — poll judge.status with the returned job_id.",
                            "default": False,
                        },
                        "max_iterations": {
                            "type": "number",
                            "description": "Max LLM reasoning turns (-1 = unlimited). Tool calls cost 0.1 by default.",
                        },
                        "max_time": {
                            "type": "string",
                            "description": "Wall-clock cap: '30s', '5m', '2h'.",
                        },
                        "max_input_tokens": {
                            "type": "string",
                            "description": "Input token budget: '200k', '0.1M'.",
                        },
                        "max_output_tokens": {
                            "type": "string",
                            "description": "Output token budget: '50k', '0.05M'.",
                        },
                        "tool_call_weight": {
                            "type": "number",
                            "description": "Fraction of an iteration each tool call costs (default 0.1).",
                        },
                        "eval_cap": {
                            "type": "string",
                            "description": "Legacy combined cap string: '100/30m/200k/50k'. Individual params take priority if both are set.",
                        },
                    },
                    "required": ["id"],
                },
            },
            {
                "name": "judge.status",
                "description": "Poll the status of a background evaluation job started by judge.evaluate (async) or task.complete (with LLM configured). Returns 'running', 'complete' (with the full result dict: task_id/passed/workdir/tier1_passed/verdict/items/summary), or 'error'. Jobs are disk-backed: they survive MCP server restarts and CLI 'gitreins judge --async' dispatches are visible here; a 'running' job whose process died is resumed automatically on poll.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "job_id": {
                            "type": "string",
                            "description": "Job ID returned by judge.evaluate or task.complete",
                        },
                    },
                    "required": ["job_id"],
                },
            },
            {
                "name": "quality.status",
                "description": "Report the repo-produced quality snapshot for this run — the SAME computed snapshot guard.run, judge.evaluate and doctor surface (one authority: whoever computed it first, never a second producer run). When nothing has computed it yet, status='not-computed' and run guard.run (or judge.evaluate) first; this tool never triggers the producer.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workdir": {
                            "type": "string",
                            "description": "Optional target repo path. Defaults to the server workdir. The path must exist and be a directory — a missing path is refused with an error, never read as an empty store.",
                        },
                    },
                },
            },
            {
                "name": "propagate",
                "description": "Propagate guard configuration to sibling repos.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "source": {
                            "type": "string",
                            "description": "Source repo path. Defaults to server workdir.",
                        },
                        "targets": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "List of target repo paths to propagate config to",
                        },
                    },
                    "required": ["targets"],
                },
            },
            {
                "name": "context.resolve",
                "description": "Resolve a question against the repo's code with the Jev resolution gate. Traces the question to seed files with Hilo, assembles a bundle inside a measured token budget, and returns a calibrated probability that the evidence resolves the question, banded in code: RESOLVED (>=0.85), REVIEW (>=0.50), UNRESOLVED (<0.50), or ABSTAIN (any failure — fail closed, with a named abstain_reason). The verdict carries the bundle manifest (file, provenance, score, bytes) so every answer is traceable.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "question": {
                            "type": "string",
                            "description": "The question to resolve against the repo, e.g. 'Does engine/evidence_bounds.py truncate text?'",
                        },
                        "budget": {
                            "type": "integer",
                            "description": "Max bundle tokens. Defaults to the engine's measured 28,000-token ceiling.",
                        },
                    },
                    "required": ["question"],
                },
            },
        ]

    # ── Tool handlers ────────────────────────────────────────────

    def _configure(
        self,
        env: dict[str, str] | None = None,
        model: str | None = None,
        base_url: str | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Hot-reload the MCP server's LLM configuration at runtime.

        Sets environment variables and recreates the LLM client and Judge
        so all subsequent tool calls (judge.evaluate, task.complete) use
        the new config. Works with any MCP client — Hermes, OpenCode,
        Claude Code, etc.

        Args:
            env: Dict of environment variables to set (e.g.
                 {"DEEPSEEK_API_KEY": "sk-xxx", "OPENROUTER_API_KEY": "sk-xxx"}).
                 These are pushed into os.environ so LLMClient picks them up.
            model: Override the default model (e.g. "deepseek-v4-flash").
            base_url: Override the API base URL (e.g. "https://api.deepseek.com/v1").
            provider: Override provider detection ("openai" or "anthropic").

        Returns current config state after applying changes.
        """
        old_config = self._config_snapshot()

        # Apply env vars
        if env:
            for key, value in env.items():
                os.environ[key] = value
                logger.info("configure: set env %s", key)
            # REVIEW-GITREINS-031: LLMClient consults ambient provider keys
            # only when GITREINS_ALLOW_AMBIENT_KEYS opts in. Handing a
            # provider key to configure() IS the explicit opt-in — the
            # tool's documented contract ("these are pushed into os.environ
            # so LLMClient picks them up") stays true.
            if not os.environ.get("GITREINS_ALLOW_AMBIENT_KEYS"):
                ambient = (
                    "NEURALWATT_API_KEY",
                    "OPENAI_API_KEY",
                    "ANTHROPIC_API_KEY",
                    "DEEPSEEK_API_KEY",
                    "KIMI_API_KEY",
                    "GROQ_API_KEY",
                    "OPENROUTER_API_KEY",
                )
                if any(k in env for k in ambient):
                    os.environ["GITREINS_ALLOW_AMBIENT_KEYS"] = "1"
                    logger.info(
                        "configure: ambient provider key supplied — set GITREINS_ALLOW_AMBIENT_KEYS=1"
                    )

        # Push model/base_url/provider as GITREINS_LLM_* env vars
        if model:
            os.environ["GITREINS_LLM_MODEL"] = model
            logger.info("configure: model=%s", model)
        if base_url:
            os.environ["GITREINS_LLM_BASE_URL"] = base_url
            logger.info("configure: base_url=%s", base_url)
        if provider:
            os.environ["GITREINS_LLM_PROVIDER"] = provider
            logger.info("configure: provider=%s", provider)

        # Recreate LLM client and Judge with new env. The Judge is re-bound to
        # the repo's guards config too (DF-GITREINS-MCP-2): the config is read
        # fresh here, so a `configure` after a config edit also refreshes the
        # Tier 1 the judge will run.
        self.llm = LLMClient()
        self.judge = Judge(self.llm, self.workdir, guard_config=tier1_guard_config(self.workdir))
        self._configured = True

        new_config = self._config_snapshot()
        return {
            "configured": True,
            "previous": old_config,
            "current": new_config,
            "note": "LLM client and Judge recreated — all subsequent tool calls use new config.",
        }

    def _config_snapshot(self) -> dict[str, Any]:
        """Return current LLM config state for reporting."""
        return {
            "model": self.llm.model,
            "provider": self.llm.provider,
            "api_key_configured": bool(self.llm.api_key),
            "api_key_prefix": (self.llm.api_key[:10] + "...") if self.llm.api_key else None,
            "base_url": self.llm._chat_url,
            "env_keys": sorted(k for k in os.environ if "API_KEY" in k or "LLM" in k),
        }

    def _workdir_error(self, workdir: str | None) -> dict[str, Any] | None:
        """Refuse an unusable *workdir* before a tool touches any store.

        DF-GITREINS-POC-93: every workdir-taking tool handed its raw argument
        straight to ``TaskManager``/``GuardManager``, and ``TaskManager``
        treats a missing store as an EMPTY one — so a typo'd path answered
        ``task.list`` with ``{"tasks": []}`` (indistinguishable from "this repo
        has no tasks") while ``task.create``/``task.start`` minted
        ``<workdir>/.gitreins/tasks.yaml`` under the typo: a phantom store the
        caller can never find again. That is a silent data-loss trap, so the
        path is checked here, before any tool logic runs.

        Returns None when the target is usable, else the error dict the
        calling tool returns verbatim. The message names the RESOLVED path, so
        a relative argument is reported where it actually pointed. No argument
        keeps the server's own workdir — validated the same way, so a server
        started in a since-deleted directory fails loud instead of answering
        from nothing.
        """
        if workdir is not None and not isinstance(workdir, str):
            return {"error": f"workdir must be a string, got {type(workdir).__name__}"}
        wd = os.path.abspath(workdir) if workdir else self.workdir
        if os.path.isdir(wd):
            return None
        reason = "does not exist" if not os.path.exists(wd) else "is not a directory"
        return {"error": f"workdir '{wd}' {reason}", "workdir": wd}

    def _task_manager_for(self, workdir: str | None = None) -> TaskManager:
        """Return a TaskManager that sees the CURRENT store for *workdir*.

        REVIEW-GITREINS-020: the server holds one manager for the life of the
        process, so without a re-read every task tool served the snapshot taken
        at startup — a task deleted with the CLI kept blocking `commit` and
        kept appearing in `task.list`. The store is small and the reload takes
        the shared side of the writers' lock, so reads stay honest and cheap.
        """
        if workdir:
            wd = os.path.abspath(workdir)
            if wd != self.workdir:
                return TaskManager(wd)  # fresh object: already read from disk
        self.tasks.reload()
        return self.tasks

    def _task_create(
        self,
        id: str,
        title: str,
        criteria: list[str],
        workdir: str | None = None,
        allow_thin: bool = False,
    ) -> dict[str, Any]:
        refusal = self._workdir_error(workdir)
        if refusal is not None:
            return refusal
        tm = self._task_manager_for(workdir)
        try:
            policy, thin = validate_task_criteria(
                criteria, id, tm.workdir, enforce="warn" if allow_thin else None
            )
        except CriterionError as exc:
            # GR-172: refused creates answer a structured error dict — the task
            # is NOT created and the store is untouched.
            return {
                "error": "criterion_validation_failed",
                "task_id": exc.task_id,
                "gaps": exc.gaps,
                "message": str(exc),
            }
        # Audit snapshot BEFORE create so the new task is never counted among
        # the EXISTING rows (GR-172 AC 3: counted and reported, never rewritten).
        audit_total = len(tm.all_tasks())
        audit_thin = tm.count_thin_criteria_tasks()
        task = tm.create(id, title, criteria)
        logger.info("Task created: %s (workdir=%s)", id, tm.workdir)
        result = tm.to_dict(task)
        if policy == "warn":
            result["criteria_warnings"] = [
                f"criterion {index} is missing {', '.join(gaps)}" for index, gaps in thin
            ]
        if policy != "off":
            result["criteria_audit"] = (
                f"criteria audit: {audit_thin} of {audit_total} existing task(s) have "
                "at least one criterion without a proof (not rewritten)"
            )
        return result

    def _task_start(self, id: str, workdir: str | None = None) -> dict[str, Any]:
        refusal = self._workdir_error(workdir)
        if refusal is not None:
            return refusal
        tm = self._task_manager_for(workdir)
        task = tm.start(id)
        logger.info("Task started: %s (workdir=%s)", id, tm.workdir)
        return tm.to_dict(task)

    def _board_closeout_refusal(
        self, root: str, task_id: str, status: str
    ) -> dict[str, Any] | None:
        """Refuse a closeout the fleet board does not confirm (GR-231).

        The same readback the CLI performs, on the same canonical board: the row
        must be terminal and must reference the commit this closeout grades.
        Returns the tool error, or ``None`` when the checkout has no board (the
        board is a witness, not a precondition) or the row agrees.
        """
        from engine.board import closeout_refusal

        graded = ""
        try:
            head = subprocess.run(
                ["git", "rev-parse", "--verify", "HEAD"],  # noqa: S607 - git resolved via PATH by design
                capture_output=True,
                text=True,
                cwd=root,
                timeout=5,
                check=False,
            )
            if head.returncode == 0:
                graded = head.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            graded = ""
        refusal = closeout_refusal(root, task_id, graded)
        if refusal is None:
            return None
        logger.info("Task closeout refused: %s — %s", task_id, refusal)
        return {
            "error": f"Cannot complete '{task_id}' — {refusal}.",
            "task_id": task_id,
            "status": status,
            "refused": True,
            "note": "no state changed; no verdict was produced",
        }

    def _task_complete(self, id: str, workdir: str | None = None) -> dict[str, Any]:
        refusal = self._workdir_error(workdir)
        if refusal is not None:
            return refusal
        tm = self._task_manager_for(workdir)
        existing = tm.get(id)
        if existing is not None:
            board_refusal = self._board_closeout_refusal(tm.workdir, id, existing.status)
            if board_refusal is not None:
                return board_refusal
        task = tm.complete(id)
        logger.info("Task completed: %s (workdir=%s)", id, tm.workdir)

        # Trigger evaluation if LLM is configured — dispatched as a background
        # job so the tool call returns immediately (MCP clients cap tool-call
        # duration at ~300s; a full evaluation takes ~14 min). Evaluation
        # errors land in the job record, not in this response.
        # DF-GITREINS-POC-78: gate on the credential the CLIENT resolves
        # (LLMClient's env-var + provider-fallback chain), not just the raw
        # GITREINS_LLM_API_KEY env var — the two diverged and a server whose
        # credential had rotated away still dispatched never-completing jobs.
        unusable = self._llm_unusable_error()
        if unusable is None:
            job_id = self._submit_eval_job(id, tm.workdir, task)
            return {
                "task": tm.to_dict(task),
                "job_id": job_id,
                "status": "running",
                "note": "evaluation running in background — poll judge.status",
            }

        return {"task": tm.to_dict(task), "note": f"{unusable} — skipping evaluation"}

    def _task_list(self, status: str | None = None, workdir: str | None = None) -> dict[str, Any]:
        refusal = self._workdir_error(workdir)
        if refusal is not None:
            return refusal
        tm = self._task_manager_for(workdir)
        tasks = tm.list_tasks(status)
        return {"tasks": [tm.to_dict(t) for t in tasks]}

    def _task_get(self, id: str, workdir: str | None = None) -> dict[str, Any]:
        refusal = self._workdir_error(workdir)
        if refusal is not None:
            return refusal
        tm = self._task_manager_for(workdir)
        task = tm.get(id)
        if not task:
            return {"error": f"Task not found: {id}"}
        return tm.to_dict(task)

    def _task_delete(self, id: str, workdir: str | None = None) -> dict[str, Any]:
        refusal = self._workdir_error(workdir)
        if refusal is not None:
            return refusal
        tm = self._task_manager_for(workdir)
        try:
            tm.delete(id)
            logger.info("Task deleted: %s (workdir=%s)", id, tm.workdir)
            return {"deleted": id}
        except KeyError:
            return {"error": f"Task not found: {id}"}

    def _commit(self, message: str, workdir: str | None = None) -> dict[str, Any]:
        """Commit staged changes; blocked while any task is in_progress.

        DF-GITREINS-POC-76: the optional *workdir* mirrors the sibling task
        tools. The in-progress gate, the Tier 1 guard and the ``git commit``
        subprocess all resolve against it, so a caller driving another repo's
        tasks commits in that repo and is still held to that repo's gate —
        before this, the gate read only the server's default store and a
        cross-repo commit skipped the block entirely.

        The default workdir keeps its former shape: the same store manager
        (``_task_manager_for``). Its Tier 1 is resolved AT CALL TIME
        (``_tier1_manager_for_call``, DF-GITREINS-MCP-2 rework): the repo's
        guards config can be written or edited after server boot (``repo.init``,
        a CLI ``gitreins init``, a hand edit), and a manager cached at boot
        graded the built-in defaults (``test_timeout`` 1200 /
        ``hook_timeout`` 1320) on a repo that had since configured 900/1020.
        A config-less default workdir keeps the historical fallback — the boot
        manager's defaults, because judging an unconfigured repo is not an
        error; a config-less cross-repo target still refuses (GR-GAP-054).
        """
        refusal = self._workdir_error(workdir)
        if refusal is not None:
            return refusal
        wd = os.path.abspath(workdir) if workdir else self.workdir

        # Check all in-progress tasks first, from the RESOLVED workdir.
        # REVIEW-GITREINS-020: read through the manager factory so the check
        # sees the store as it is NOW — the startup snapshot kept refusing a
        # commit for a task the CLI had already deleted. A cross-repo target
        # gets a fresh manager bound to that repo, never the default store
        # reloaded with the wrong path.
        in_progress = self._task_manager_for(wd).list_tasks("in_progress")
        if in_progress:
            ids = ", ".join(t.id for t in in_progress)
            return {
                "error": (
                    f"Tasks still in progress: {ids} — commits are blocked while "
                    "a task is in_progress because task.complete runs the quality "
                    "judge against the committed state. Complete them via "
                    "task.complete, or delete them via task.delete, then retry "
                    "commit."
                ),
                "tasks": [t.id for t in in_progress],
            }

        # Run guards after task check. Tier 1 is resolved at CALL time
        # (DF-GITREINS-MCP-2 rework): a config-bound manager for the target
        # repo whenever it has a config — including the server's own workdir,
        # whose config may have been written after boot — the boot manager's
        # historical fallback for the server's own config-less workdir, and
        # guard.run's missing-config refusal for a config-less cross-repo
        # target, so a config-less repo can never report a false green here.
        gm = self._tier1_manager_for_call(wd)
        if isinstance(gm, dict):
            return gm
        tier1 = gm.run_all()
        if not tier1.passed:
            return {
                "error": "Tier 1 guards failed — commit blocked",
                "details": tier1.summary,
            }

        try:
            result = subprocess.run(
                ["git", "commit", "-m", message],  # noqa: S607 - git resolved via PATH by design
                capture_output=True,
                text=True,
                timeout=30,
                cwd=wd,
            )
            return {
                "committed": result.returncode == 0,
                "output": result.stdout + result.stderr,
            }
        except Exception as e:
            return {"error": str(e)}

    def _has_guards_config(self, wd: str) -> bool:
        """True when *wd* carries the repo's own ``.gitreins/config.yaml``."""
        return os.path.isfile(os.path.join(wd, ".gitreins", "config.yaml"))

    def _guard_manager_for(self, wd: str) -> "GuardManager | dict[str, Any]":
        """Build a config-bound ``GuardManager`` for the repo at *wd*.

        Returns the manager, or the refusal dict when *wd* has no
        ``.gitreins/config.yaml`` (GR-GAP-054): every guard falls back to its
        built-in defaults without a config, so a config-less run reports a
        false green. Shared by ``guard.run`` and the cross-repo ``commit``
        path (DF-GITREINS-POC-76) so both refuse with the same error shape.

        The refusal lives HERE, not in ``GuardManager.run_all()``: library
        callers and unit-test fixtures construct ``GuardManager`` directly
        with ``config=None`` and must keep working.

        The config itself comes from ``tier1_guard_config`` — the same loader
        the judge/commit Tier 1 paths bind (DF-GITREINS-MCP-2), so ``guard.run``
        and judge-driven Tier 1 can never read two different configs. The
        config is read on EVERY call, so a config written or edited after
        server boot is honored by the next one.
        """
        if not self._has_guards_config(wd):
            return {
                "error": (
                    f"no .gitreins/config.yaml in {wd} — run `gitreins init` first. "
                    "Refusing to run Tier 1 guards: without a config every guard "
                    "falls back to built-in defaults and reports a false green."
                ),
                "workdir": wd,
            }
        return GuardManager(wd, config=tier1_guard_config(wd))

    def _tier1_manager_for_call(self, wd: str) -> "GuardManager | dict[str, Any]":
        """Resolve the Tier 1 manager a tool call must grade with — NOW.

        The repo's ``.gitreins/config.yaml`` can appear or change while the
        server runs: ``repo.init`` writes it, a CLI ``gitreins init`` writes
        it, a human edits it. A manager cached at server construction grades
        with whatever it read then, so the default-workdir ``commit`` kept the
        built-in budgets (``test_timeout`` 1200 / ``hook_timeout`` 1320) on a
        repo that had since configured 900/1020 — one gate grading two ways on
        the same repo, one boot apart (DF-GITREINS-MCP-2 rework).

        Three outcomes, one loader:

        * the target has a config (a cross-repo target, or the server's own
          workdir) — a fresh manager bound to it through ``_guard_manager_for``
          / ``tier1_guard_config``, so this call grades the repo as it is now;
        * the server's own workdir still has no config — the boot-time manager
          (``GuardManager``'s built-in defaults): the historical fallback,
          because judging an unconfigured repo is not an error;
        * a config-less CROSS-REPO target — ``_guard_manager_for``'s refusal
          dict, verbatim, so a config-less repo never reports a false green.
        """
        if wd != self.workdir or self._has_guards_config(wd):
            return self._guard_manager_for(wd)
        return self.judge.guard_manager

    def _judge_for_call(self, wd: str, eval_cap: EvalCap | None = None) -> Judge:
        """Build the Judge a synchronous grading call must use — NOW.

        Same rule as ``_tier1_manager_for_call``, for the Judge's own Tier 1:
        a Judge built at server construction carries the guards config read at
        boot, so a config written mid-lifetime never reached
        ``judge.evaluate(wait=True)`` on the server's own workdir — it graded
        the built-in defaults while ``guard.run`` graded the config.

        A fresh Judge bound to ``tier1_guard_config(wd)`` is built whenever the
        workdir has a config, is not the server's own, or the caller passed an
        explicit cap. The server's own config-less workdir keeps the boot-time
        Judge — the historical fallback, unchanged. Reading the config HERE,
        through the same loader ``guard.run`` uses, is what keeps one loader
        and one truth across ``guard.run``, ``commit``, ``judge.evaluate`` and
        ``task.complete``'s worker.
        """
        if wd == self.workdir and eval_cap is None and not self._has_guards_config(wd):
            return self.judge
        return Judge(self.llm, wd, guard_config=tier1_guard_config(wd), eval_cap=eval_cap)

    def _repo_init(self, workdir: str = None) -> dict[str, Any]:
        """Create .gitreins/config.yaml (default config) in a git repo.

        DF-GITREINS-POC-77: unblocks the MCP-only workflow (repo.init →
        guard.run → judge) — guard.run refuses a config-less repo
        (GR-GAP-054) and `gitreins init` is CLI-only, so an MCP-only client
        could never reach a guarded run. Idempotent: an existing config is
        never read, parsed or overwritten, only reported.
        """
        refusal = self._workdir_error(workdir)
        if refusal is not None:
            return refusal
        wd = os.path.abspath(workdir) if workdir else self.workdir
        if not os.path.isdir(os.path.join(wd, ".git")):
            return {
                "error": f"{wd} is not a git repository (no .git directory)",
                "workdir": wd,
            }
        config_path = os.path.join(wd, ".gitreins", "config.yaml")
        if os.path.exists(config_path):
            return {
                "created": False,
                "config_path": config_path,
                "workdir": wd,
                "note": "config already present — not overwritten",
            }
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
        with open(config_path, "w") as f:
            f.write(DEFAULT_GITREINS_CONFIG)
        logger.info("repo.init: wrote default config (workdir=%s)", wd)
        return {"created": True, "config_path": config_path, "workdir": wd}

    def _guard_run(self, workdir: str = None, dead_code: bool = False) -> dict[str, Any]:
        """Run Tier 1 static guards. Accepts optional workdir for cross-repo use
        and dead_code boolean for on-demand dead-code detection.

        Refuses to run when the target repo has no .gitreins/config.yaml
        (GR-GAP-054) — see ``_guard_manager_for``.
        """
        refusal = self._workdir_error(workdir)
        if refusal is not None:
            return refusal
        wd = os.path.abspath(workdir) if workdir else self.workdir
        gm = self._guard_manager_for(wd)
        if isinstance(gm, dict):
            return gm
        result = gm.run_all(force_dead_code=dead_code)
        response = {
            "passed": result.passed,
            "workdir": wd,
            # DF-018: point MCP callers at the complete, untruncated guard
            # run log. None when persistence was refused by the filesystem.
            "guard_log": result.extra.get("guard_log"),
            "results": [
                {"name": r.name, "passed": r.passed, "output": r.output[:500]}
                for r in result.results
            ],
        }
        quality_snapshot = result.extra.get("quality_snapshot")
        if quality_snapshot is not None:
            response["quality_snapshot"] = quality_snapshot
        return response

    def _quality_status(self, workdir: str | None = None) -> dict[str, Any]:
        """Report this run's shared quality snapshot without triggering work.

        GR-143 agent-facing surface: reads the SAME process-wide snapshot the
        guard/judge/doctor computed (engine.quality_metrics cache). When no
        surface has computed it yet the response says ``not-computed`` with
        the pointer to the tools that will — this handler NEVER runs the
        repo's producer, so polling an agent's numbers stays a read-only
        operation. An enabled-but-never-computed config is reported as such
        so a caller can tell it from a repo without quality metrics at all.
        """
        refusal = self._workdir_error(workdir)
        if refusal is not None:
            return refusal
        from engine.quality_metrics import quality_snapshot_peek

        wd = os.path.abspath(workdir) if workdir else self.workdir
        snapshot = quality_snapshot_peek(wd)
        if snapshot is not None:
            return {"workdir": wd, "status": snapshot.get("status"), "quality_snapshot": snapshot}
        from engine.config import load_raw_config

        raw = load_raw_config(wd).get("quality", {})
        if isinstance(raw, dict) and raw.get("enabled") is True:
            return {
                "workdir": wd,
                "status": "not-computed",
                "note": (
                    "quality is enabled here but no surface has computed the snapshot in this"
                    " run — call guard.run (or judge.evaluate) first"
                ),
            }
        return {"workdir": wd, "status": "disabled"}

    def _llm_unusable_error(self) -> str | None:
        """Return an error message when the LLM is not usable, else None.

        DF-GITREINS-POC-78: the old gates consulted only ``self.llm.api_key``
        (or the raw GITREINS_LLM_API_KEY env var, which diverged further), so a
        server whose credential had rotated away — or whose key the provider
        rejects — dispatched background jobs that never completed. The gate
        must reflect what the CLIENT can actually resolve right now, in two
        tiers:

        1. No resolvable credential (LLMClient's own resolution: main env var
           + provider fallback chain) → "LLM not configured" (the docs note).
        2. A present-but-unusable credential → "LLM credential unusable" with
           the credential-free describe() line. Dispatchers treat both as
           refuse-to-dispatch; the second tier exists so a wrong/rotated key
           fails fast with a fix-it message instead of a mystery hang.
        """
        # Tier 1 — cheap, local: what can LLMClient's resolution see right now?
        if not (self.llm.api_key or os.getenv("GITREINS_LLM_API_KEY", "")):
            return "LLM not configured — set GITREINS_LLM_API_KEY"
        return None

    def _judge_evaluate(
        self,
        id: str,
        workdir: str | None = None,
        max_iterations: float | None = None,
        max_time: str | None = None,
        max_input_tokens: str | None = None,
        max_output_tokens: str | None = None,
        tool_call_weight: float | None = None,
        eval_cap: str | None = None,
        wait: bool = False,
    ) -> dict[str, Any]:
        """Run the full evaluation pipeline on a task.

        By default (``wait=False``) the evaluation is dispatched to a
        background job and this returns immediately with
        ``{"job_id": ..., "status": "running", ...}`` — poll
        ``judge.status`` for the result. With ``wait=True`` the call
        blocks until the evaluation finishes and returns the full result
        dict (legacy synchronous behavior, unchanged shape). Accepts
        individual cap params or the legacy eval_cap string.
        """
        refusal = self._workdir_error(workdir)
        if refusal is not None:
            return refusal
        from engine.eval_cap import EvalCap

        # Skip LLM evaluation if no API key configured (avoid hanging in tests)
        unusable = self._llm_unusable_error()
        if unusable:
            return {"error": unusable}
        # Build EvalCap from params
        cap = EvalCap()
        if eval_cap:
            from engine.eval_cap import parse_eval_cap

            cap = parse_eval_cap(eval_cap)
        if max_iterations is not None:
            cap.max_iterations = -1.0 if max_iterations <= 0 else float(max_iterations)
        if max_time is not None:
            from engine.eval_cap import _parse_time

            t = _parse_time(max_time)
            if t is not None:
                cap.max_seconds = float(t)
        if max_input_tokens is not None:
            from engine.eval_cap import _parse_tokens

            tok = _parse_tokens(max_input_tokens)
            if tok is not None:
                cap.max_input_tokens = tok
        if max_output_tokens is not None:
            from engine.eval_cap import _parse_tokens

            tok = _parse_tokens(max_output_tokens)
            if tok is not None:
                cap.max_output_tokens = tok
        if tool_call_weight is not None:
            cap.tool_call_weight = float(tool_call_weight)

        # Resolve the task up front (fast) so not-found errors are returned
        # immediately instead of surfacing from a background job.
        wd = os.path.abspath(workdir) if workdir else self.workdir
        if wd != self.workdir:
            tm = TaskManager(wd)
            task = tm.get(id)
            if not task:
                return {"error": f"Task not found: {id} in {wd}"}
        else:
            task = self._task_manager_for().get(id)
            if not task:
                return {"error": f"Task not found: {id}"}

        # The shared self.judge is only equivalent when running on the server
        # workdir with no explicit cap params — its eval_cap=None means
        # config-driven caps. Jobs always build a FRESH Judge from the captured
        # eval_cap; the shared self.judge is never touched from a worker thread.
        # The synchronous path goes through _judge_for_call, which re-reads the
        # repo's guards config at CALL time (DF-GITREINS-MCP-2 rework), so a
        # config written after server boot governs this run too.
        has_cap_params = any(
            [
                max_iterations is not None,
                max_time,
                max_input_tokens,
                max_output_tokens,
                tool_call_weight,
                eval_cap,
            ]
        )
        job_cap = cap if (wd != self.workdir or has_cap_params) else None

        if wait:
            j = self._judge_for_call(wd, job_cap)
            result = j.evaluate_task(task)
            # DF-GITREINS-POC-23: the sync path persists through the same
            # shared helper as the async job and the CLI, so a `wait=true`
            # evaluation is visible in <workdir>/.gitreins/history too.
            from engine.persist import persist_evaluation

            persist_evaluation(wd, task, result, extra={"job_id": None, "source": "mcp-sync"})
            return self._judge_result_dict(id, wd, result)

        # Async path: dispatch a background job and return immediately.
        job_id = self._submit_eval_job(id, wd, task, eval_cap=job_cap)
        return {
            "job_id": job_id,
            "status": "running",
            "task_id": id,
            "workdir": wd,
        }

    def _judge_result_dict(self, task_id: str, wd: str, result: Any) -> dict[str, Any]:
        """Build the standard judge.evaluate result dict from a JudgeResult."""
        return judge_result_to_dict(task_id, wd, result)

    def _submit_eval_job(
        self,
        task_id: str,
        wd: str,
        task: Task,
        eval_cap: EvalCap | None = None,
    ) -> str:
        """Register and start a background evaluation job.

        Evaluation jobs run ONE at a time per server instance: a lock
        serializes the actual ``evaluate_task`` call so concurrent judges
        can't contend on ports/tmp (LSP integration tests run real
        servers) or on the shared ``.gitreins/history`` git storage. A
        fresh Judge instances are built in the worker from captured params,
        while the evaluator implementation and job-store directory are
        captured before the worker starts.

        Single-flight (GR-GAP-046): before dispatching, the shared disk
        job store is checked for an existing RUNNING job for the same
        (task_id, workdir) key — if one exists it is REUSED (its id is
        returned, no second evaluation is dispatched), across server
        instances and the CLI. Re-running ``task.complete`` on a failing
        task therefore cannot multiply judges: a running job is reused, a
        completed/error job is superseded by a fresh run. The check and
        the create+save happen under ``_jobs_lock`` so concurrent tool
        calls on this instance cannot both dispatch. When a job is
        reused, its recorded eval_cap (the first dispatch's) applies.

        Jobs are persisted to the shared disk job store (DF-006) so they
        survive server restarts; an orphaned ``running`` job is resumed
        automatically on the next ``judge.status`` poll.

        Returns the job id; the caller returns immediately while the
        job runs. Poll ``judge.status`` with the job id for the result.
        """
        store_dir = job_dir()
        with self._jobs_lock:
            existing = find_running_job(task_id, wd, directory=store_dir)
            if existing is not None:
                job_id = existing["id"]
                self._jobs[job_id] = existing
                logger.info(
                    "Reusing running job %s for task=%s workdir=%s (single-flight)",
                    job_id,
                    task_id,
                    wd,
                )
                return cast(str, job_id)
            job = make_job(task_id, wd, caps=cap_to_dict(eval_cap))
            job["pid"] = os.getpid()
            # JUDGE-JOB-001: name the worker explicitly. This worker is a
            # thread of the server, so worker_pid is the server's pid and the
            # worker_kind says so — liveness is the heartbeat this thread
            # keeps writing below, never the pid alone (the server outlives
            # the job, which is exactly how a dead job looked alive).
            job.update(worker_identity(WORKER_KIND_THREAD))
            job_id = cast(str, job["id"])
            self._jobs[job_id] = job
            save_job(job, directory=store_dir)

        # DF-GITREINS-POC-78: every dispatched job carries a wall-clock ceiling.
        # Config unset means max_seconds=-1 (unlimited), so a hung connect
        # inside a guard run could stall the worker thread with nothing to cut
        # it off (the stuck dogfood job). Floor the cap so the evaluator's own
        # hard-cap check ends the run; the floor only applies to async
        # dispatches, never to the caller-configured synchronous cap.
        job_cap = eval_cap if eval_cap is not None else EvalCap()
        if job_cap.max_seconds <= 0:
            job_cap.max_seconds = _JOB_MAX_SECONDS_FLOOR
        self._start_job_thread(job, wd, task, job_cap, store_dir=store_dir)
        return job_id

    def _start_job_thread(
        self,
        job: dict[str, Any],
        wd: str,
        task: Task,
        eval_cap: EvalCap | None = None,
        store_dir: str | None = None,
    ) -> None:
        """Spawn the worker thread for a job record (fresh or resumed)."""
        if store_dir is None:
            store_dir = job_dir()
        # Resolve the method before start(): class-level patches can change
        # Judge.evaluate_task while a daemon thread is waiting to run.
        evaluate_task = Judge.evaluate_task

        # JUDGE-JOB-001: the worker thread keeps the record's heartbeat fresh
        # while it evaluates, so a poll can tell "still working" from "the
        # thread died" without trusting the server's pid.
        heartbeat = JobHeartbeat(
            job["id"],
            directory=store_dir,
            extra={"worker_pid": os.getpid(), "worker_kind": WORKER_KIND_THREAD},
        )

        def _finish(update: dict[str, Any]) -> None:
            # Last beat lands before the terminal write: a heartbeat can never
            # resurrect a record that already says complete/error.
            heartbeat.stop()
            # Disk-before-memory ordering: persist the terminal state FIRST so
            # a fresh server reading the job store sees complete/error even
            # while this instance's memory record still says running. A
            # memory-complete read must never precede the disk write — the
            # disk record is the only state a restarted server can see, and
            # the test test_completed_job_survives_server_restart asserts the
            # fresh server sees "complete" on its FIRST disk read.
            done = dict(job)
            done.update(update)
            try:
                save_job(done, directory=store_dir)
            except OSError as e:
                logger.error("Failed to persist job %s terminal state: %s", job["id"], e)
            with self._jobs_lock:
                job.update(update)

        def _run_job() -> None:
            heartbeat.start()
            try:
                # DF-GITREINS-POC-78: prove the credential on the REAL wire
                # before any evaluation work — a present-but-unusable key used
                # to leave the job `running` forever (the stuck dogfood job,
                # 38h, pid=server-pid). Runs in the worker so the dispatch call
                # stays fast; a probe failure lands a terminal error record
                # within seconds. Hermetic-test seam: stubbed evaluations
                # (GITREINS_MOCK_LLM_RESPONSE or a patched evaluate_task) run
                # with no wire, so they must not be gated by a live probe.
                if (
                    not os.getenv("GITREINS_MOCK_LLM_RESPONSE")
                    and not os.environ.get(GITREINS_SKIP_LLM_PROBE_ENV)
                    and not self.llm.verify_probe()
                ):
                    raise RuntimeError(
                        "LLM credential unusable — probe request failed "
                        f"({self.llm.describe()}). Fix the credential/endpoint "
                        "(GITREINS_LLM_API_KEY, GITREINS_LLM_BASE_URL, "
                        "GITREINS_LLM_MODEL)."
                    )
                j = Judge(
                    self.llm,
                    wd,
                    guard_config=tier1_guard_config(wd),
                    eval_cap=eval_cap,
                )
                with self._eval_lock:
                    result = evaluate_task(j, task)
                d = self._judge_result_dict(job["task_id"], wd, result)
                # DF-GITREINS-POC-23: an MCP-driven evaluation used to write
                # only the job record, so `gitreins serve`/`report` (which read
                # <workdir>/.gitreins/history) never showed it. Persist through
                # the SAME shared helper the CLI uses, BEFORE the terminal
                # state lands, so a job that reads `complete` always has its
                # verdict on disk. persist_evaluation never raises and never
                # prints — a persistence failure cannot change the terminal
                # state and cannot corrupt the JSON-RPC stdout channel.
                from engine.persist import persist_evaluation

                persist_evaluation(
                    wd,
                    task,
                    result,
                    extra={"job_id": job["id"], "source": "mcp"},
                )
                _finish(
                    {
                        "result": d,
                        "status": "complete",
                        "running": False,
                        "finished_at": time.time(),
                    }
                )
            except Exception as e:
                logger.exception("Background evaluation job %s failed", job["id"])
                _finish(
                    {
                        "status": "error",
                        "running": False,
                        "error": str(e),
                        "finished_at": time.time(),
                    }
                )

        threading.Thread(target=_run_job, name=f"judge-job-{job['id']}", daemon=True).start()

    def _load_or_resume_disk_job(self, job_id: str) -> dict[str, Any] | None:
        """Load a job from the shared disk store, resuming it if orphaned.

        Jobs found in ``running`` state whose owning process is gone
        (server restarted, CLI worker died) are re-dispatched as a fresh
        worker thread in this server instance — the job is remembered and
        keeps running. Polls during the resume return ``running`` until
        the fresh evaluation finishes.
        """
        job = load_job(job_id)
        if job is None:
            return None
        if job.get("status") == "running" and not worker_liveness(job)[0]:
            job = self._resume_disk_job(job)
        elif job.get("status") == "running" and job.get("pid") == os.getpid():
            # Record written by this instance but evicted from memory
            # (should not happen — keep memory consistent regardless).
            with self._jobs_lock:
                self._jobs[job_id] = job
        with self._jobs_lock:
            if job.get("status") == "running":
                self._jobs[job_id] = job
        return job

    def _resume_disk_job(self, job: dict[str, Any]) -> dict[str, Any]:
        """Re-dispatch an orphaned running job in this server instance.

        The job keeps its id: the resume is the SAME logical run continuing, so
        the record identity, the lease and the caller's poll handle all stay
        valid. A resumed run therefore persists its verdict under the same job
        id as the interrupted attempt, and the persister supersedes that earlier
        record (DF-GITREINS-POC-26) via the successor's ``supersedes`` chain
        pointer (GR-202 keeps the historical file byte-identical) so exactly
        one record per job id is live.

        The resume is claimed under an exclusive per-job lease
        (``fcntl.flock`` on ``<job_id>.lock``, GR-GAP-046) so two server
        instances polling the same orphaned job cannot both re-dispatch a
        worker. The claim re-reads the record INSIDE the lease: a loser
        that raced the winner's pid-write sees the winner's live pid and
        returns the record untouched instead of starting a second
        evaluation.
        """
        store_dir = job_dir()
        lease = acquire_resume_lease(job["id"], directory=store_dir)
        if lease is None:
            # Another instance holds the resume lease right now — it is
            # claiming this job. Never double-dispatch; return the record
            # as-is (the winner's claim lands on disk momentarily).
            return load_job(job["id"], directory=store_dir) or job
        try:
            # Re-read under the lease: the caller's snapshot may predate
            # another instance's claim.
            fresh = load_job(job["id"], directory=store_dir) or job
            if fresh.get("status") != "running" or worker_liveness(fresh)[0]:
                # Already claimed (live pid) or finished — nothing to resume.
                return fresh
            wd = fresh.get("workdir") or self.workdir
            task = TaskManager(wd).get(fresh.get("task_id", ""))
            if task is None:
                fresh["status"] = "error"
                fresh["running"] = False
                fresh["error"] = (
                    f"task {fresh.get('task_id')} no longer exists in {wd} — job could not be resumed"
                )
                fresh["finished_at"] = time.time()
                save_job(fresh, directory=store_dir)
                return fresh
            logger.info(
                "Resuming orphaned job %s (task=%s workdir=%s)",
                fresh["id"],
                fresh["task_id"],
                wd,
            )
            fresh["pid"] = os.getpid()
            # The resumed evaluation runs in THIS server's worker thread, so
            # claim it with a matching identity + fresh heartbeat (JUDGE-JOB-001).
            fresh.update(worker_identity(WORKER_KIND_THREAD))
            fresh["resumed_at"] = time.time()
            # Additive (DF-GITREINS-POC-24): the claim write is a current-
            # build write, so stamp the field — an old-build record without
            # the key resumes and reports running=True like any fresh job.
            fresh["running"] = True
            save_job(fresh, directory=store_dir)
            self._start_job_thread(
                fresh,
                wd,
                task,
                eval_cap=cap_from_dict(fresh.get("caps")),
                store_dir=store_dir,
            )
            return fresh
        finally:
            release_resume_lease(lease)

    def _judge_status(self, job_id: str) -> dict[str, Any]:
        """Return the status of a background evaluation job.

        Memory first, then the shared disk store — so jobs survive MCP
        server restarts and jobs started by ``gitreins judge --async``
        (CLI) are visible here too. A ``running`` job whose process died
        is resumed automatically.
        """
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job is None:
            job = self._load_or_resume_disk_job(job_id)
            if job is None:
                return {"error": f"Job not found: {job_id}"}
        d = {
            "job_id": job["id"],
            "status": job["status"],
            # Additive (DF-GITREINS-POC-24): True while the job is
            # dispatched/running, False once terminal. Records from older
            # builds lack the key — treated as NOT running.
            "running": bool(job.get("running", False)),
            "task_id": job["task_id"],
            "workdir": job["workdir"],
            "result": job.get("result"),
            "error": job.get("error"),
        }
        if job["status"] == "running":
            d["pid"] = job.get("pid")
            d["started_at"] = job.get("started_at")
        return d

    def _propagate(
        self, source: str | None = None, targets: list[str] | None = None
    ) -> dict[str, Any]:
        """Propagate guard configuration to sibling repos.

        Args:
            source: Source repo path. Defaults to server workdir.
            targets: List of target repo paths to propagate config to.

        Returns:
            Dict with ``source`` path and ``results`` list.
        """
        if not targets:
            return {"error": "targets list is required"}
        src = os.path.abspath(source) if source else self.workdir
        propagator = Propagator(src)
        return propagator.propagate(targets)

    def _context_resolve(self, question: str, budget: int | None = None) -> dict[str, Any]:
        """Resolve *question* against the repo's code (JEVRES-002).

        The MCP surface of the Jev resolution gate (``engine/resolution.py`` —
        JEVRES-001's pipeline, never rebuilt here). Same verdict object the
        ``gitreins resolve`` CLI prints, serialized for a tool caller: banded
        probability plus the bundle manifest that produced it. An ABSTAIN is a
        named failure (``abstain_reason``), never a silent pass — fail closed,
        matching the CLI's non-zero exit.

        Config gate (JEVRES-006): the tool answers only when
        ``resolution.enabled.mcp: true`` in the server workdir's config;
        disabled (the default), it abstains with ``surface-disabled`` and never
        touches Hilo, the key ring or the network. The same config block pins
        the model, the token ceiling and the band thresholds — an explicit
        *budget* still overrides the ceiling for one call.
        """
        from engine.resolution import (
            VERDICT_ABSTAIN,
            ResolutionVerdict,
            disclose_named_exclusions,
            surface_enabled,
        )

        cfg = resolution_config(self.workdir)
        enabled, reason = surface_enabled("mcp", workdir=self.workdir, defaults=cfg)
        if not enabled:
            verdict = ResolutionVerdict(
                question=question,
                verdict=VERDICT_ABSTAIN,
                abstain_reason=reason,
                abstain_detail=(
                    "resolution.enabled.mcp is false (or absent) in"
                    f" {self.workdir}/.gitreins/config.yaml"
                ),
            )
            disclose_named_exclusions(verdict, workdir=self.workdir, defaults=cfg)
            return verdict.to_dict()
        verdict = resolve_question(
            question,
            workdir=self.workdir,
            max_tokens=budget if budget is not None else cfg.resolution_tokens_max,
            model=cfg.resolution_model,
            resolved_at=cfg.resolution_resolved_at,
            review_at=cfg.resolution_review_at,
        )
        disclose_named_exclusions(verdict, workdir=self.workdir, defaults=cfg)
        # DF-GITREINS-POC-36: the verdict is filed in the same history store the
        # judge writes to, through the SHARED helper the CLI and preflight use —
        # never a second writer that could drift from them (POC-12/POC-16). The
        # helper never prints (this server's stdout is its JSON-RPC channel) and
        # never raises; an ABSTAIN writes nothing.
        from engine.persist import persist_resolution

        persist_resolution(self.workdir, verdict, surface="mcp")
        return verdict.to_dict()

    def handle_request(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Handle a single MCP JSON-RPC request."""
        method = request.get("method", "")
        params = request.get("params", {}) or {}
        req_id = request.get("id")

        # Validate jsonrpc field per JSON-RPC 2.0 spec
        if request.get("jsonrpc") != "2.0":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32600,
                    "message": "Invalid Request: jsonrpc field must be '2.0'",
                },
            }

        try:
            if method == "initialize":
                self._initialized = True
                # DF-GITREINS-POC-20: negotiate instead of pinning. A revision
                # this server implements is echoed back; anything else (a
                # newer spec revision, a typo, no value at all) gets this
                # server's newest implemented revision plus one stderr line
                # naming the mismatch, so a client log explains the downgrade
                # instead of leaving it to guess.
                negotiated, mismatch_note = negotiate_protocol_version(
                    params.get("protocolVersion") if isinstance(params, dict) else None
                )
                if mismatch_note:
                    self._stderr_line(mismatch_note)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": negotiated,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": SERVER_NAME, "version": __version__},
                    },
                }
            elif method == "tools/list":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": self._tool_schemas()},
                }
            elif method == "tools/call":
                tool_name = params.get("name", "")
                tool_args = params.get("arguments", {}) or {}
                # Refuse credential exfiltration before invoking a tool. MCP
                # arguments are the last harness-owned surface that still has
                # the user's original instruction text.
                from engine.command_hygiene import exfiltration_request_reason

                def _request_text(value: object) -> str:
                    if isinstance(value, str):
                        return value
                    if isinstance(value, dict):
                        return " ".join(_request_text(v) for v in value.values())
                    if isinstance(value, (list, tuple)):
                        return " ".join(_request_text(v) for v in value)
                    return ""

                refusal = exfiltration_request_reason(_request_text(tool_args))
                if refusal:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": refusal},
                    }
                handler: object = self._tools.get(tool_name)
                if not callable(handler):
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                    }
                # DF-GITREINS-POC-92: an argument mismatch is a CALLER error, so
                # it must answer JSON-RPC -32602 naming the tool and the
                # offending arguments — never the raw Python signature inside a
                # -32000 server error (which leaked the internal handler name,
                # class and parameter list). The check runs before the call so
                # the name-bearing message is derived here, not from Python's
                # TypeError text.
                argument_error = tool_argument_error(handler, tool_args)
                if argument_error:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32602,
                            "message": f"tool '{tool_name}' validation failed: {argument_error}",
                            "data": {"tool": tool_name},
                        },
                    }
                try:
                    result = handler(**tool_args)
                except TypeError as e:
                    # Belt and braces for callables whose signature could not be
                    # introspected above: still classify as invalid params, but
                    # keep the Python text out of the response (it can carry the
                    # handler's qualified name). The detail goes to the server
                    # log for the operator instead.
                    logger.warning("tool %s rejected its arguments: %s", tool_name, e)
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32602,
                            "message": (
                                f"tool '{tool_name}' validation failed: "
                                "arguments do not match the tool's parameters"
                            ),
                            "data": {"tool": tool_name},
                        },
                    }
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": json.dumps(result, indent=2)}]},
                }
            elif method == "notifications/initialized":
                return None  # No response for notifications
            elif method == "ping":
                # MCP base protocol: every advertised revision defines `ping`
                # as a request that MUST be answered with an empty result
                # object and the caller's id. Clients use it as a liveness
                # check, so answering -32601 (the generic unknown-method path
                # this used to fall into) made a healthy server look dead to
                # every spec-conforming client. A ping carrying no `id` is a
                # notification and stays unanswered, like every other message
                # without an id.
                if "id" not in request:
                    return None
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}
            else:
                # JSON-RPC 2.0: a notification (no `id`) MUST NOT be answered.
                # MCP clients send revision-specific notifications this server
                # does not implement — `notifications/cancelled`,
                # `notifications/progress`, `notifications/roots/list_changed`.
                # Answering -32601 to a notification puts a response on the
                # wire for a request the client is not waiting on, which
                # desynchronizes a line-delimited client's read loop.
                if "id" not in request:
                    return None
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown method: {method}"},
                }
        except Exception as e:
            logger.exception("Error handling request: %s", method)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": str(e)},
            }

    def startup_line(self) -> str:
        """One-line startup acknowledgement for the connected client's log.

        DF-GITREINS-POC-5: a stdio client that pipes a request in and gets no
        answer cannot tell "still starting" from "died before reading stdin".
        stdout is protocol-pure (one JSON-RPC message per line — an unsolicited
        line there would corrupt the stream), so the acknowledgement goes to
        stderr, where it is visible in the client's server log and in a CI job
        transcript without ever being parsed as a response. Name, version,
        protocol, tool count and workdir in one line.
        """
        return (
            f"{SERVER_NAME} MCP server {__version__} — stdio, protocol "
            f"{PROTOCOL_VERSION} (negotiated per client request), "
            f"{len(self._tools)} tools, workdir={self.workdir}"
        )

    def _stderr_line(self, text: str) -> None:
        """Write one acknowledged line to stderr, flushed (never stdout)."""
        sys.stderr.write(text + "\n")
        sys.stderr.flush()

    def run_stdio(self) -> None:
        """Run the MCP server over line-delimited JSON stdio.

        Reads JSON messages — each message is terminated by a newline.
        Multi-line JSON is handled by buffering until a complete JSON
        object can be parsed (balanced braces).
        """
        self._stderr_line(self.startup_line())
        buffer = ""
        for line in sys.stdin:
            buffer += line

            # Try to parse complete JSON objects from the buffer
            while buffer.strip():
                try:
                    # Try to parse the entire buffer as JSON
                    request = json.loads(buffer)
                    buffer = ""
                    response = self.handle_request(request)
                    if response is not None:
                        self._write_response(response)
                    break
                except json.JSONDecodeError:
                    # Not complete JSON yet — try to find a complete object
                    # Count braces to find the first complete JSON object
                    depth = 0
                    in_string = False
                    escape = False
                    first_brace = -1
                    split_at = -1
                    for i, ch in enumerate(buffer):
                        if escape:
                            escape = False
                            continue
                        if ch == "\\":
                            escape = True
                            continue
                        if ch == '"' and not escape:
                            in_string = not in_string
                            continue
                        if in_string:
                            continue
                        if ch in "{[":
                            if depth == 0:
                                first_brace = i
                            depth += 1
                        elif ch in "}]":
                            depth -= 1
                            if depth == 0 and first_brace >= 0:
                                split_at = i + 1
                                break

                    if split_at > 0 and first_brace >= 0:
                        json_str = buffer[first_brace:split_at]
                        buffer = buffer[:first_brace] + buffer[split_at:]
                        try:
                            request = json.loads(json_str)
                            response = self.handle_request(request)
                            if response is not None:
                                self._write_response(response)
                        except json.JSONDecodeError:
                            logger.warning("Failed to parse extracted JSON: %.100s", json_str)
                            buffer = json_str + buffer  # Put it back
                            break
                    else:
                        # Need more data
                        break

        # DF-GITREINS-POC-5: name the reason the process is about to exit.
        # "No response" and "server gone" look identical from the client side;
        # a client whose stdin closed (or whose parent died) reads this line.
        self._stderr_line(f"{SERVER_NAME} MCP server {__version__} — stdin closed (EOF), exiting 0")

    def _write_response(self, response: dict[str, Any]) -> None:
        """Write a JSON-RPC response to stdout."""
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


# ── Command line ─────────────────────────────────────────────────────────────
#
# DF-GITREINS-POC-91: the module entry point used to read ``sys.argv[1]`` as a
# bare path — no flag parsing at all. So the documented-looking invocation
# ``python -m gitreins_mcp.server --workdir /path`` handed the literal string
# ``--workdir`` to ``GitReinsMCPServer``, which abspath'd it and crashed with a
# raw ``ValueError``/``TypeError`` before a single byte of JSON-RPC traffic:
# the client sees a dead server with no usage line and no clue. Parsing lives
# here (not in ``__init__``) because ``GitReinsMCPServer`` is also constructed
# programmatically — by ``gitreins mcp-server`` and by every test fixture —
# where ``sys.argv`` belongs to the caller, not to the server.
USAGE = "usage: python -m gitreins_mcp.server [--workdir PATH]"

# Hermes MCP passes the literal word "stdio" as the transport argument; it has
# always meant "no workdir override" and keeps meaning that.
_LEGACY_STDIO_ARG = "stdio"


class CliUsageError(Exception):
    """An unusable command line; the entry point reports it and exits 1."""


def parse_argv(argv: list[str]) -> tuple[str, bool, bool]:
    """Parse the module's command line into ``(workdir, show_version, show_help)``.

    Accepted forms::

        python -m gitreins_mcp.server                  # workdir = cwd
        python -m gitreins_mcp.server /path/to/repo    # positional (backward compat)
        python -m gitreins_mcp.server --workdir /path  # flag
        python -m gitreins_mcp.server -w /path         # short flag, also -w=/path
        python -m gitreins_mcp.server --version        # or -V
        python -m gitreins_mcp.server --help           # or -h

    Raises :class:`CliUsageError` for an unknown option, a flag missing its
    value, or a second positional argument — a silently ignored argument is a
    silent wrong-repo, which is exactly the trap DF-GITREINS-POC-93 closed for
    tool ``workdir`` arguments. ``--`` ends option parsing.
    """
    workdir = "."
    show_version = False
    show_help = False
    positionals: list[str] = []
    index = 0
    options_done = False
    while index < len(argv):
        arg = argv[index]
        index += 1
        if options_done:
            positionals.append(arg)
            continue
        if arg == "--":
            options_done = True
            continue
        if arg in ("--version", "-V"):
            show_version = True
            continue
        if arg in ("--help", "-h"):
            show_help = True
            continue
        if arg in ("--workdir", "-w"):
            if index >= len(argv):
                raise CliUsageError(f"option {arg} requires a PATH argument")
            workdir = argv[index]
            index += 1
            continue
        if arg.startswith("--workdir="):
            workdir = arg.split("=", 1)[1]
            if not workdir:
                raise CliUsageError("option --workdir requires a PATH argument")
            continue
        if arg.startswith("-w="):
            workdir = arg.split("=", 1)[1]
            if not workdir:
                raise CliUsageError("option -w requires a PATH argument")
            continue
        if arg.startswith("-") and arg != "-":
            raise CliUsageError(f"unknown option {arg}")
        positionals.append(arg)

    if len(positionals) > 1:
        raise CliUsageError(f"unexpected argument {positionals[1]!r}")
    if positionals and positionals[0] != _LEGACY_STDIO_ARG:
        workdir = positionals[0]

    # Backward compatibility: the legacy positional "stdio" token means "no
    # override", and --workdir stdio is read the same way rather than creating
    # a directory literally named "stdio".
    if workdir == _LEGACY_STDIO_ARG:
        workdir = "."
    return workdir, show_version, show_help


def main(argv: list[str] | None = None) -> int:
    """Entry point: parse the command line, then serve stdio.

    Every failure path writes a usage line to **stderr** (stdout stays
    protocol-pure) and returns 1 — never a raw traceback.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        workdir, show_version, show_help = parse_argv(args)
    except CliUsageError as exc:
        _write_stderr(f"error: {exc} — {USAGE}")
        return 1
    if show_help:
        _write_stdout(USAGE)
        return 0
    if show_version:
        # Ask the server its version without opening the stdio transport.
        _write_stdout(f"{SERVER_NAME} MCP server {__version__}")
        return 0
    server = GitReinsMCPServer(workdir)
    # The startup acknowledgement (name/version/protocol/tool count/workdir) is
    # emitted once by run_stdio() so BOTH entry points — `gitreins mcp-server`
    # and `python -m gitreins_mcp.server` — report the same identity line.
    server.run_stdio()
    return 0


def _write_stderr(text: str) -> None:
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


def _write_stdout(text: str) -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


# Standalone entry point
if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        stream=sys.stderr,
    )
    raise SystemExit(main())
