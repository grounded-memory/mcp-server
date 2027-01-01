"""Shared vocabulary and record helpers."""

from pathlib import Path
from urllib.parse import unquote

ENG = "https://kairose-master.github.io/engram-ontology/ns#"
OA = "http://www.w3.org/ns/oa#"
PROV = "http://www.w3.org/ns/prov#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
MINER = "https://grounded-memory.org/process-miner/ns#"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
TRUST_LEVELS = frozenset({"operatorData", "reviewedData", "untrustedData"})

Rows = list[dict[str, str | None]]


def short_name(value: str | None) -> str | None:
    if value is None:
        return None
    return unquote(value).rstrip("/#").rsplit("#", 1)[-1].rsplit("/", 1)[-1]


def data_dir(packaged: str, checkout: str) -> Path:
    package = Path(__file__).resolve().parent
    installed = package / packaged
    return installed if installed.is_dir() else package.parent.parent / checkout


def is_procedural(record: dict) -> bool:
    return record.get("candidateKind") in ("procedure", "error") or bool(record.get("activityTypes"))
