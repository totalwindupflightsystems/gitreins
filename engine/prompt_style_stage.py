"""Frozen, offline prompt-style rules for skill frontmatter (GR-236)."""

import hashlib
import re
from pathlib import Path
from typing import Any

import yaml

PROMPT_STYLE_RULES_VERSION = "1.0.0"
PROMPT_STYLE_RULES = """name-slug:
  field: name
  pattern: '^[a-z0-9]+(?:-[a-z0-9]+)*$'
  max_length: 64
  message: Name must be a lowercase hyphenated slug of at most 64 characters.
description-trigger:
  field: description
  pattern: '^Use when .+\\. .+\\.$'
  max_length: 60
  message: Description must start with Use when, describe behavior, and fit 60 characters.
"""
PROMPT_STYLE_RULES_SHA256 = "871279bf656f96378e67cee1bb6159a08e54af55a953427cca1f95a3f0b0fe24"


def load_prompt_style_rules() -> dict[str, Any]:
    """Verify the checked-in pin before loading the rules used to grade."""
    actual = hashlib.sha256(PROMPT_STYLE_RULES.encode("utf-8")).hexdigest()
    if actual != PROMPT_STYLE_RULES_SHA256:
        raise ValueError("prompt-style rules hash mismatch")
    return yaml.safe_load(PROMPT_STYLE_RULES)


def grade_prompt_style(workdir: str, paths: list[str]) -> list[dict[str, Any]]:
    """Grade explicit repo-relative files; unreadable inputs fail closed."""
    rules = load_prompt_style_rules()
    if not paths:
        raise ValueError("prompt-style stage requires explicit paths")
    root = Path(workdir).resolve()
    findings: list[dict[str, Any]] = []
    for path in paths:
        if not isinstance(path, str) or not path:
            raise ValueError("prompt-style path must be a non-empty string")
        target = (root / path).resolve()
        if not target.is_relative_to(root) or target == root:
            raise ValueError(f"prompt-style path outside workdir: {path}")
        # read_text uses universal newlines, so CRLF delimiters are normalized here.
        text = target.read_text(encoding="utf-8")
        parts = text.split("\n---", 1)
        if not text.startswith("---\n") or len(parts) != 2:
            raise ValueError(f"missing YAML frontmatter: {path}")
        metadata = yaml.safe_load(parts[0][4:])
        if not isinstance(metadata, dict):
            raise ValueError(f"invalid YAML frontmatter: {path}")
        for rule_id, rule in rules.items():
            value = metadata.get(rule["field"])
            if (
                not isinstance(value, str)
                or len(value) > rule["max_length"]
                or not re.fullmatch(rule["pattern"], value)
            ):
                findings.append({"rule_id": rule_id, "file": path, "message": rule["message"]})
    return findings
