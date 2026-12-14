"""Fixed paths, schema version, and environment constants for the workbench."""

SCHEMA_VERSION = 3

ENV_ROOT = "AGY_SECRETARY_ROOT"
ENV_ID = "AGY_SECRETARY_ID"
ENV_GENERATION = "AGY_SECRETARY_GENERATION"

TOPIC_DIRS = {"project": "notes", "user": "recipes", "followup": "tasks"}
FIXED_DIRS = (*TOPIC_DIRS.values(), "prs", "archive", "worktrees")
PR_INDEX = "prs/README.md"
GENERATED_MARKER = "<!-- agy-secretary:generated -->"
