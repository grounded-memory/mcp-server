# SPDX-License-Identifier: Apache-2.0
"""Re-check recorded evidence against the current source text."""

import unicodedata


def normalize_text(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def match_status(source: str, quote: str) -> str:
    if quote in source:
        return "verbatim"
    normalized_quote = normalize_text(quote)
    if normalized_quote and normalized_quote in normalize_text(source):
        return "normalizedMatch"
    return "notFound"


def verify_evidence_quote(
    source_text: str | None, quote: str | None, recorded_status: str | None = None
) -> dict:
    if not quote:
        return {"checkedStatus": "missingQuote", "passed": False, "matchesRecorded": False}
    if not source_text:
        return {"checkedStatus": "sourceUnavailable", "passed": False, "matchesRecorded": False}
    computed = match_status(source_text, quote)
    return {
        "checkedStatus": computed,
        "recordedStatus": recorded_status,
        "passed": computed in ("verbatim", "normalizedMatch"),
        "matchesRecorded": recorded_status is None or recorded_status == computed,
    }
