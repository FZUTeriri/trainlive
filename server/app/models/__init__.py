"""领域模型与契约校验。"""
from .records import (  # noqa: F401
    SCHEMA_VERSION,
    EnvelopeError,
    clock_offset_ms,
    corrected_ts_ms,
    iso_from_ms,
    ms_from_iso,
    new_id,
    now_ms,
    validate_envelope,
)
