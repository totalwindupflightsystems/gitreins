"""Per-judgment token and cost attribution for the judgment viewer (JVIEW-006).

``.gitreins/usage.jsonl`` records one telemetry line per evaluation step
(``ts``, ``tokens_in``, ``tokens_out``, ``cache_read``, ``cache_write``,
``step``) and carries no task id, so attribution is by TIME: a line belongs to
the verdict whose ``evaluated_at`` is the earliest one at or after the line's
timestamp. Every line is therefore charged to at most one verdict — the viewer
never double-counts a judge run across two rows — and a line that precedes no
verdict (a pre-commit judge pass, an evaluation whose verdict was never
persisted) stays unattributed instead of being blamed on an unrelated verdict.

Costs come from the checkout's own price configuration, because a token count is
a measurement and a price is a setting:

.. code-block:: yaml

    usage:
      model: deepseek-v4-flash        # optional; defaults to defaults.model
      price_per_1m_input: 0.28        # USD per 1M input tokens
      price_per_1m_output: 0.42       # USD per 1M output tokens

With no prices configured the reader reports the tokens and ``priced: False``;
the viewer then shows the counts and says the cost is unpriced instead of
inventing a rate for a provider's current price list. ``tokens_in`` already
includes cache reads (per the telemetry contract), so a cost is charged on
``tokens_in`` and ``tokens_out`` only — ``cache_read``/``cache_write`` are
carried alongside for the reader's own arithmetic.

The write side lives here too (:func:`append_usage_row`), next to the reader that
has to parse the schema: the judge pipeline appends its ``tier2`` step inline
(``engine/pipeline.py``) and the resolution gate appends its ``resolution`` step
through this helper, both into the SAME file, so one module owns the shape.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

USAGE_FILE = "usage.jsonl"
CONFIG_FILE = "config.yaml"

DEFAULT_PRICE_CONFIG: dict[str, Any] = {
    "model": "",
    "price_per_1m_input": 0.0,
    "price_per_1m_output": 0.0,
}

_TOKENS = ("tokens_in", "tokens_out", "cache_read", "cache_write")

# Run-scoped token accumulator for the CLI completion record (OBS-GITREINS-2).
# ``append_usage_row`` is the single accounting path every LLM step's tokens
# already flow through (judge ``tier2`` rows, the resolution gate's
# ``resolution`` rows), so it increments this as it writes its ledger row —
# there is deliberately no second accounting path. The CLI dispatcher resets
# it before a run and takes it after (the same per-dispatch discipline as
# ``engine.eval_cap.reset_cap_trip``), so a long-lived in-process caller (the
# MCP server) can never attribute an older run's tokens to a newer one.
_run_tokens: list[int] = [0, 0]


def reset_run_tokens() -> None:
    """Forget any earlier run's counts — the CLI dispatcher calls this per run."""
    _run_tokens[0] = 0
    _run_tokens[1] = 0


def take_run_tokens() -> tuple[int, int]:
    """The ``(tokens_in, tokens_out)`` accumulated since the last reset, then reset.

    Taking consumes the counts: the next run always starts from zero.
    """
    counts = (_run_tokens[0], _run_tokens[1])
    reset_run_tokens()
    return counts


# Judge-provenance fields (REVIEW-GITREINS-030): credential-free identity for
# the LLMClient that produced the tokens — resolved model name plus WHERE the
# base URL and the API key were resolved FROM (LLMClient.describe()'s fields,
# never the values). Optional on append_usage_row; a caller (the resolution
# gate) that cannot attribute its client simply omits them and the row keeps
# its pre-provenance shape — old readers and old rows stay compatible.
_PROVENANCE_FIELDS = ("model", "base_url_source", "api_key_source")


def _provenance(value: object) -> str | None:
    """A credential-free provenance string as the schema stores it, else None.

    Only a non-empty string survives; anything else (None, numbers, a dict) is
    dropped entirely so a malformed value can never put a non-string key into
    the JSON line — and never a secret, because callers pass the *source*
    fields off the client, not key material.
    """
    if not isinstance(value, str) or not value:
        return None
    return value


def provenance_fields(client: Any) -> dict[str, str]:
    """Credential-free identity of an ``LLMClient``-shaped object.

    Returns ``{"model": …, "base_url_source": …, "api_key_source": …}`` from
    the same attributes ``LLMClient.describe()`` renders, so a usage row can
    name the judge WITHOUT its endpoint URL or any key material. A client that
    lacks the attributes (an old fake in a test, a duck-typed stand-in) simply
    contributes no fields.
    """
    fields: dict[str, str] = {}
    for name in _PROVENANCE_FIELDS:
        value = _provenance(getattr(client, name, None))
        if value is not None:
            fields[name] = value
    return fields


def usage_path(workdir: str) -> str:
    """``<workdir>/.gitreins/usage.jsonl`` — the judge telemetry file."""
    return os.path.join(workdir, ".gitreins", USAGE_FILE)


def _as_number(value: object) -> float | None:  # JSON-sourced, checked below
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _counter(value: object) -> int:  # JSON-sourced, checked below
    """A token count as the schema stores it: a non-negative int, never a bool."""
    number = _as_number(value)
    if number is None or number < 0:
        return 0
    return int(number)


def append_usage_row(
    workdir: str,
    *,
    step: str,
    tokens_in: int = 0,
    tokens_out: int = 0,
    cache_read: int = 0,
    cache_write: int = 0,
    ts: float | None = None,
    model: str | None = None,
    base_url_source: str | None = None,
    api_key_source: str | None = None,
    outcome: str | None = None,
) -> bool:
    """Append one telemetry row to ``<workdir>/.gitreins/usage.jsonl``.

    The single writer of the schema described in this module's docstring: the
    row it writes is byte-for-byte the shape :func:`load_usage_rows` and
    :func:`attribute_rows` read, so a new producer (the resolution gate's
    ``resolution`` step) cannot drift from the judge's ``tier2`` rows.

    Best-effort by contract, exactly like the judge's inline append: an
    unwritable directory, a full disk or a bad value returns ``False`` and is
    never raised into the run that produced the tokens. Returns ``True`` when
    the line reached the file.

    ``ts`` defaults to now. A caller that already measured the moment passes it,
    because attribution is BY TIME (:func:`attribute_rows`): the row must land
    before the verdict it belongs to, never after it.

    ``model``/``base_url_source``/``api_key_source`` (REVIEW-GITREINS-030) are
    optional credential-free provenance: they land in the row only when given,
    so the judge's ``tier2`` rows carry the identity of the client that produced
    the tokens while the resolution gate's rows — which omit them — keep
    byte-for-byte their pre-provenance shape. Values are the *sources* (which
    env var / argument resolved the base URL and key), never the URL or key
    themselves.
    """
    tokens_in_count = _counter(tokens_in)
    tokens_out_count = _counter(tokens_out)
    row = {
        "ts": time.time() if ts is None else _as_number(ts) or time.time(),
        "tokens_in": tokens_in_count,
        "tokens_out": tokens_out_count,
        "cache_read": _counter(cache_read),
        "cache_write": _counter(cache_write),
        "step": step,
    }
    # JUDGE-TIER2-001: a failed run still spent its tokens, so its row must
    # still land — and it must say so, or an analyst reading the ledger cannot
    # tell a graded run from one that died mid-flight. Optional (absent unless
    # given) so every existing producer keeps its byte-identical row shape.
    if outcome:
        row["outcome"] = str(outcome)
    for name, value in (
        ("model", model),
        ("base_url_source", base_url_source),
        ("api_key_source", api_key_source),
    ):
        provenance = _provenance(value)
        if provenance is not None:
            row[name] = provenance
    try:
        path = usage_path(workdir)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
    except Exception:
        return False
    # The row reached the ledger: ride the same write into the run-scoped
    # accumulator the CLI completion record reads (single accounting path).
    _run_tokens[0] += tokens_in_count
    _run_tokens[1] += tokens_out_count
    # LANGFUSE-001: the opt-in remote trace export rides this SAME single
    # accounting path — one best-effort notification after the row landed,
    # never a second measurement of the run. Swallowed like every failure
    # here: telemetry can never fail or block a grade.
    try:
        from engine.langfuse import note_usage_row as _langfuse_note

        _langfuse_note(row)
    except Exception:
        pass
    return True


def load_usage_rows(workdir: str, limit: int = 5000) -> list[dict[str, Any]]:
    """Usage rows with a numeric ``ts``, oldest first; malformed lines skipped.

    A missing or unreadable file is an empty list — the same best-effort
    contract the telemetry writer holds (absence is not evidence of no judge
    run, and it is never an error).
    """
    path = usage_path(workdir)
    rows: list[dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()[-limit:]
    except OSError:
        return rows
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        if not isinstance(row, dict) or _as_number(row.get("ts")) is None:
            continue
        rows.append(row)
    rows.sort(key=lambda row: float(row["ts"]))
    return rows


def load_price_config(workdir: str) -> dict[str, Any]:
    """The ``usage:`` block of ``.gitreins/config.yaml``, merged with defaults.

    ``model`` falls back to ``defaults.model`` so a checkout that sets only the
    prices still names the model the prices belong to.
    """
    config = dict(DEFAULT_PRICE_CONFIG)
    raw: dict[str, Any] = {}
    try:
        import yaml

        with open(os.path.join(workdir, ".gitreins", CONFIG_FILE), encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
    except Exception:
        raw = {}
    usage = raw.get("usage") if isinstance(raw, dict) else None
    if isinstance(usage, dict):
        for key in ("model", "price_per_1m_input", "price_per_1m_output"):
            if key in usage:
                config[key] = usage[key]
    if not config["model"]:
        defaults = raw.get("defaults") if isinstance(raw, dict) else None
        if isinstance(defaults, dict) and defaults.get("model"):
            config["model"] = str(defaults["model"])
    for key in ("price_per_1m_input", "price_per_1m_output"):
        number = _as_number(config[key])
        config[key] = number if number is not None else 0.0
    config["model"] = str(config["model"] or "")
    return config


def prices_configured(prices: dict[str, Any]) -> bool:
    """True when the checkout names at least one non-zero rate."""
    return bool(prices.get("price_per_1m_input") or prices.get("price_per_1m_output"))


def cost_usd(tokens_in: int, tokens_out: int, prices: dict[str, Any]) -> float | None:
    """USD for one judgement, or ``None`` when the checkout configures no rate."""
    if not prices_configured(prices):
        return None
    billed = tokens_in * float(prices.get("price_per_1m_input") or 0.0)
    billed += tokens_out * float(prices.get("price_per_1m_output") or 0.0)
    return round(billed / 1_000_000, 6)


def _tokens(row: dict[str, Any], key: str) -> int:
    value = _as_number(row.get(key))
    return int(value) if value and value > 0 else 0


def attribute_rows(
    stamps: list[tuple[str, str, float]],
    rows: list[dict[str, Any]],
    prices: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """``{"<date>/<hash>": entry}`` — each usage row charged to at most one verdict.

    ``stamps`` is ``(date, hash, evaluated_at_epoch)`` per verdict, in any order;
    the earliest stamp at or after a row's ``ts`` owns it. Verdicts with no rows
    produce no entry, so a caller can distinguish "no judge telemetry" from
    "telemetry says zero".
    """
    prices = dict(DEFAULT_PRICE_CONFIG if prices is None else prices)
    ordered = sorted((s for s in stamps if _as_number(s[2]) is not None), key=lambda s: s[2])
    entries: dict[str, dict[str, Any]] = {}
    for row in rows:
        ts = _as_number(row.get("ts"))
        if ts is None:
            continue
        owner = next((stamp for stamp in ordered if float(stamp[2]) >= ts), None)
        if owner is None:
            continue
        key = f"{owner[0]}/{owner[1]}"
        entry = entries.setdefault(
            key,
            {
                "date": owner[0],
                "hash": owner[1],
                "evaluated_at": float(owner[2]),
                "rows": 0,
                "steps": [],
                "tokens_in": 0,
                "tokens_out": 0,
                "cache_read": 0,
                "cache_write": 0,
                "first_ts": ts,
                "last_ts": ts,
                "model": prices.get("model", ""),
                # GR-229: this attribution had no verdict record to read, so the
                # model it names is the checkout's configured default — named as
                # such so a consumer can tell it from a record's own model.
                "model_source": "config-default",
            },
        )
        entry["rows"] += 1
        step = row.get("step")
        if isinstance(step, str) and step and step not in entry["steps"]:
            entry["steps"].append(step)
        for token_key in _TOKENS:
            entry[token_key] += _tokens(row, token_key)
        entry["first_ts"] = min(entry["first_ts"], ts)
        entry["last_ts"] = max(entry["last_ts"], ts)
    for entry in entries.values():
        entry["cost_usd"] = cost_usd(entry["tokens_in"], entry["tokens_out"], prices)
        entry["priced"] = entry["cost_usd"] is not None
    return entries


def merge_record_usage(
    index: dict[str, dict[str, Any]],
    records: dict[str, dict[str, Any]],
    default_model: str = "",
) -> dict[str, dict[str, Any]]:
    """Fold each verdict record's own usage truth into the attributed index.

    A stored verdict record (``verdict.json``) can carry what its own
    evaluation reported — ``model``, ``input_tokens``/``output_tokens`` (served
    here as ``tokens_in``/``tokens_out``) and ``cost_usd``. Those are the
    verdict's own measurements, not estimates: the model names the client that
    produced the record and ``cost_usd`` is the cost the provider actually
    reported, so neither is replaced by the checkout's price configuration.
    The config default model is used ONLY when the record carries no model,
    and the entry then names that fallback via ``model_source:
    "config-default"`` (GR-229).

    A record that carries usage truth but owns no telemetry entry gains one
    (zero rows, the record's own tokens), so a provider-reported cost is never
    dropped from the aggregate: ``priced``/``unpriced`` count records, not
    telemetry rows. When telemetry and the record both speak, the record wins
    on the token keys it carries; the cache counters stay telemetry-owned
    because the record schema has no cache fields. Returns the mutated index.
    """
    for key, fields in records.items():
        if not any(name in fields for name in ("model", "tokens_in", "tokens_out", "cost_usd")):
            continue
        entry = index.get(key)
        if entry is None:
            date, _, verdict_hash = key.partition("/")
            epoch = fields.get("evaluated_at")
            epoch = float(epoch) if isinstance(epoch, (int, float)) else 0.0
            entry = index[key] = {
                "date": date,
                "hash": verdict_hash,
                "evaluated_at": epoch,
                "rows": 0,
                "steps": [],
                "tokens_in": 0,
                "tokens_out": 0,
                "cache_read": 0,
                "cache_write": 0,
                "first_ts": epoch,
                "last_ts": epoch,
                "model": default_model,
                "model_source": "config-default",
                "cost_usd": None,
                "priced": False,
            }
        if "model" in fields:
            entry["model"] = str(fields["model"])
            entry["model_source"] = "record"
        for name in ("tokens_in", "tokens_out"):
            if name in fields:
                entry[name] = int(fields[name])
        if "cost_usd" in fields:
            entry["cost_usd"] = float(fields["cost_usd"])
            entry["priced"] = True
    return index


def summarize(
    index: dict[str, dict[str, Any]],
    prices: dict[str, Any] | None = None,
    total_verdicts: int | None = None,
) -> dict[str, Any]:
    """Aggregate for the viewer's stats header.

    ``cost_usd`` is the priced subtotal only, and is ``None`` when nothing was
    priced (``priced == 0``) — the same absent-means-absent shape the
    per-verdict usage blocks use; ``unpriced`` counts attributed judgements
    that could not be costed and ``unattributed`` the verdicts with no
    telemetry at all, so a partial total is never presented as the whole truth.

    ``model``/``model_source`` say whose model the aggregate names: entries
    that carry their verdict record's own model all agree on exactly one, the
    aggregate echoes it with ``model_source: "record"``; when the records
    disagree with each other or with the configured default the aggregate
    refuses to pick one (``model: ""``, ``model_source: "mixed"``) and the
    per-verdict blocks stay the per-verdict truth; only when NO record carried
    a model does the aggregate fall back to the config default and name that
    fallback via ``model_source: "config-default"`` (GR-229).
    """
    prices = dict(DEFAULT_PRICE_CONFIG if prices is None else prices)
    verdicts = len(index) if total_verdicts is None else max(total_verdicts, len(index))
    record_models = {
        entry["model"]
        for entry in index.values()
        if entry.get("model_source") == "record" and entry.get("model")
    }
    if (
        record_models
        and len(record_models) == 1
        and all(entry.get("model_source") == "record" for entry in index.values())
    ):
        model = next(iter(record_models))
        model_source = "record"
    elif record_models:
        model = ""
        model_source = "mixed"
    else:
        model = str(prices.get("model", ""))
        model_source = "config-default"
    total: dict[str, Any] = {
        "judgements": len(index),
        "verdicts": verdicts,
        "unattributed": verdicts - len(index),
        "tokens_in": 0,
        "tokens_out": 0,
        "cache_read": 0,
        "cache_write": 0,
        "cost_usd": None,
        "priced": 0,
        "unpriced": 0,
        "model": model,
        "model_source": model_source,
        "prices_configured": prices_configured(prices),
    }
    for entry in index.values():
        for key in ("tokens_in", "tokens_out", "cache_read", "cache_write"):
            total[key] += entry.get(key) or 0
        if entry.get("cost_usd") is None:
            total["unpriced"] += 1
        else:
            total["cost_usd"] = round((total["cost_usd"] or 0.0) + float(entry["cost_usd"]), 6)
            total["priced"] += 1
    return total
