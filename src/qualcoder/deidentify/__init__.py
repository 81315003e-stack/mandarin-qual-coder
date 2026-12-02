"""本機去識別化模組。"""

from qualcoder.deidentify.engine import (
    CandidateStatus,
    DeidentificationResult,
    MappingOccurrence,
    MappingTable,
    RedactionCandidate,
    apply_redactions,
    generate_candidates,
    restore_document,
    restore_text,
)
from qualcoder.deidentify.rules import (
    CATEGORY_LABELS_ZH,
    EntityCategory,
    UserEntityLists,
    detect_rule_matches,
    detect_user_list_matches,
    resolve_overlaps,
)
from qualcoder.deidentify.storage import (
    export_mapping_summary_rows,
    format_deidentified_text,
    load_deidentified_document,
    load_mapping_table,
    save_deidentification_outputs,
    save_deidentified_document,
    save_mapping_table,
)

__all__ = [
    "CATEGORY_LABELS_ZH",
    "CandidateStatus",
    "DeidentificationResult",
    "EntityCategory",
    "MappingOccurrence",
    "MappingTable",
    "RedactionCandidate",
    "UserEntityLists",
    "apply_redactions",
    "detect_rule_matches",
    "detect_user_list_matches",
    "export_mapping_summary_rows",
    "format_deidentified_text",
    "generate_candidates",
    "load_deidentified_document",
    "load_mapping_table",
    "resolve_overlaps",
    "restore_document",
    "restore_text",
    "save_deidentification_outputs",
    "save_deidentified_document",
    "save_mapping_table",
]
