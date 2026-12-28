from __future__ import annotations

SEMI_STRUCTURED_PLATFORMS = ("duckdb",)
SEMI_STRUCTURED_PLATFORM_REFUSAL = (
    "The Semi-Structured SQL lifecycle requires DuckDB. Use read_external or run_documents "
    "for capability-qualified readers."
)


def semi_structured_refusal(*, platform: str | None) -> str | None:
    if platform and str(platform).lower() not in SEMI_STRUCTURED_PLATFORMS:
        return SEMI_STRUCTURED_PLATFORM_REFUSAL
    return None
