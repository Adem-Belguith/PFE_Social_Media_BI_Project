"""
Express FM — Source-boundary validation
========================================
Pydantic models for the *raw* post envelope as it arrives from each platform
export. The goal is to fail loud at extract time if a payload is malformed —
missing the `metrics` block, wrong types, etc. — instead of producing silent
drops deep inside the cleaning passes.

Philosophy
----------
- One bad post should NOT tank a 2,000-post load. We collect per-record
  validation failures and let the pipeline continue with the survivors.
- Each failure is reported with file path + post id + the exact pydantic
  error so a future debug session takes 30 seconds, not 30 minutes.
- These models are intentionally PERMISSIVE about content (range checks,
  business rules) and STRICT about shape (required fields, correct types).
  Business-rule checks live in the 9-pass cleaning engine, not here.

When this fires
---------------
- Required field missing (`metrics`, `published_at`, `platform`, `id`)
- A field has the wrong shape (e.g. `metrics` is a string instead of dict)
- A metric is unparseable as a number even after `float()` coercion

When this DOES NOT fire (by design)
-----------------------------------
- An impossible-but-syntactically-valid value (e.g. reach > impressions) —
  that's handled by `pass_logical_checks` with audit trail.
- An out-of-range value (e.g. clicks > 1M) — handled by `pass_range_clamp`.
- Whitespace / unicode issues — handled by `pass_string_normalisation`.
- Near-duplicates — handled by `pass_deduplication`.
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class RawPostMetrics(BaseModel):
    """Shape of the `metrics` block on every incoming post.

    All numeric fields accept either int or float — the cleaning engine will
    coerce them to the right Python type in pass_type_coercion.
    """

    model_config = ConfigDict(extra="allow")  # tolerate extra unknown metrics

    impressions:               int | float
    reach:                     int | float
    likes:                     int | float
    comments:                  int | float
    shares:                    int | float
    saves:                     int | float
    clicks:                    int | float
    video_views:               int | float
    watch_time_seconds:        int | float
    avg_view_duration_seconds: float
    engagement_total:          int | float
    engagement_rate:           float
    ctr:                       float


class RawPostAudience(BaseModel):
    model_config = ConfigDict(extra="allow")
    top_city: str | None = None
    country:  str | None = None


class RawPostEnvelope(BaseModel):
    """Shape of one post as it lands in the JSON file.

    `id` (rather than `post_id`) is the field used in the raw payloads — it
    gets renamed by `pass_schema_fix` once cleaning starts.
    """

    model_config = ConfigDict(extra="allow")

    id:           str = Field(..., min_length=1)
    platform:     str = Field(..., min_length=1)
    program:      str = Field(..., min_length=1)
    category:     str | None = None
    title:        str = Field(..., min_length=1)
    description:  str | None = None
    published_at: str = Field(..., min_length=1)
    hashtags:     list[str] = Field(default_factory=list)
    audience:     RawPostAudience | None = None
    metrics:      RawPostMetrics


@dataclass
class ValidationFailure:
    source_file: str
    post_index:  int
    post_id:     str
    error:       str

    def to_audit_dict(self) -> dict:
        return {
            "post_id":   self.post_id,
            "pass":      "source_validation",
            "field":     self.source_file,
            "old_value": f"index={self.post_index}",
            "new_value": self.error[:200],
            "action":    "DROPPED",
            "severity":  "ERROR",
        }


def validate_raw_records(
    raw_records: list[dict],
    source_file: str,
) -> tuple[list[dict], list[ValidationFailure]]:
    """Validate a batch of raw records against the envelope schema.

    Returns
    -------
    (valid, failures)
        - valid: list of records that passed validation, ready for the
          9-pass cleaning engine. The records are returned as plain dicts
          (not pydantic models) so the cleaning passes can mutate them.
        - failures: list of `ValidationFailure` records, one per rejected
          record. Caller is responsible for logging them to the audit table.
    """
    valid: list[dict] = []
    failures: list[ValidationFailure] = []

    for idx, raw in enumerate(raw_records):
        if not isinstance(raw, dict):
            failures.append(ValidationFailure(
                source_file=source_file,
                post_index=idx,
                post_id="<not-a-dict>",
                error=f"expected dict, got {type(raw).__name__}",
            ))
            continue

        try:
            RawPostEnvelope.model_validate(raw)
        except ValidationError as exc:
            # Pull a usable identifier even if validation failed.
            pid = raw.get("id") or raw.get("post_id") or "<unknown>"
            # Pydantic's error format is verbose; surface the first error
            # location + message for log brevity.
            first = exc.errors()[0]
            loc = ".".join(str(p) for p in first.get("loc", []))
            failures.append(ValidationFailure(
                source_file=source_file,
                post_index=idx,
                post_id=str(pid),
                error=f"{loc}: {first.get('msg', 'invalid')}",
            ))
            continue

        valid.append(raw)

    return valid, failures


__all__ = [
    "RawPostEnvelope",
    "RawPostMetrics",
    "RawPostAudience",
    "ValidationFailure",
    "validate_raw_records",
]
