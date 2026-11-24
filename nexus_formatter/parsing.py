"""Builds the marker-delimited prompt sent to the LLM, and parses the
JSON response back into per-note content + frontmatter."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml

NOTE_RE = re.compile(
    r'>>>NOTE_START\s+id=(\d{4})[^\n<]*<<<(.*?)>>>NOTE_END\s+id=\1<<<',
    re.DOTALL,
)
NOTE_START_RE = re.compile(r'>>>NOTE_START\s+id=(\d{4})[^\n<]*<<<')
NOTE_END_RE = re.compile(r'>>>NOTE_END\s+id=(\d{4})<<<')
QUALITY_MARKER = ">>>QUALITY_RATING<<<"
RATING_RE = re.compile(r'Rating:\s*(\d+(?:\.\d+)?)\s*/\s*10', re.IGNORECASE)
FRONTMATTER_RE = re.compile(r'^---\s*\n(.*?)\n---\s*\n?(.*)$', re.DOTALL)
FENCED_BLOCK_RE = re.compile(r'^```[^\n]*\n(.*?)\n```\s*$', re.DOTALL)
H1_RE = re.compile(r'^#\s+(.+?)\s*$', re.MULTILINE)

# Bump when the output contract in prompt_template.md changes in a way the
# parser needs to know about. Kept here so tests can assert on it.
PROMPT_VERSION = 3


def build_user_prompt(batch: Dict[int, Path]) -> str:
    parts = []
    for note_id, path in batch.items():
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            content = path.read_text(encoding="utf-8", errors="replace")
        parts.append(
            f'>>>NOTE_START id={note_id:04d} file="{path.name}"<<<\n'
            f'{content.strip()}\n'
            f'>>>NOTE_END id={note_id:04d}<<<'
        )
    return "\n\n".join(parts)


def strip_code_fences(text: str) -> str:
    """Remove a single wrapping ```...``` fence if the whole text is fenced.

    Models frequently wrap their output in a fence despite instructions not
    to. Only unwraps when the fence spans the entire (stripped) text, so
    legitimate fenced code inside a note body is left alone.
    """
    stripped = text.strip()
    m = FENCED_BLOCK_RE.match(stripped)
    if m:
        return m.group(1).strip()
    return stripped


def is_empty_note(text: str) -> bool:
    """True if a note body is empty or whitespace-only (after fence stripping)."""
    return not strip_code_fences(text).strip()


class TruncatedResponseError(Exception):
    """Raised when the model's response contains an unterminated note block.

    This almost always means the model hit its output token limit
    (done_reason=length) and was cut off mid-note. Retrying the same prompt
    will truncate again, so callers should not retry.
    """

    def __init__(self, message: str, missing_ids: list):
        super().__init__(message)
        self.missing_ids = missing_ids


def find_unterminated_ids(raw: str, batch: Dict[int, Path]) -> list:
    """Return ids that have a >>>NOTE_START<<< but no matching >>>NOTE_END<<<.

    With JSON output this is a best-effort heuristic: if the model was cut
    off mid-JSON, the whole response fails to parse and every id in the
    batch is treated as missing by the caller. This helper is retained for
    the case where the model emits markers in prose despite instructions.
    """
    started = {int(m.group(1)) for m in NOTE_START_RE.finditer(raw)}
    ended = {int(m.group(1)) for m in NOTE_END_RE.finditer(raw)}
    return sorted(i for i in started - ended if i in batch)


def _extract_json_object(raw: str) -> Optional[dict]:
    """Best-effort extraction of a JSON object from a model response.

    Tolerates a wrapping code fence and leading/trailing prose by slicing
    from the first `{` to the last `}`. Returns None if no valid JSON object
    can be recovered.
    """
    text = strip_code_fences(raw)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    candidate = text[start:end + 1]
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _coerce_rating(value) -> Optional[float]:
    """Accept 8, 8.0, "8", or "8/10" and return a float (or None)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        m = re.search(r"(\d+(?:\.\d+)?)", value)
        if m:
            return float(m.group(1))
    return None


def _normalize_entry(entry: dict) -> Optional[dict]:
    """Coerce one model-emitted note into the canonical internal shape.

    Tolerates the flat shape some models emit instead of the documented
    nested one, e.g.:
        {"id": "0001", "title": "...", "content": "...",
         "quality_rating": "8/10", "missing_info": "none"}
    """
    if not isinstance(entry, dict):
        return None
    try:
        note_id = int(entry.get("id"))
    except (TypeError, ValueError):
        return None

    fm = entry.get("frontmatter")
    if not isinstance(fm, dict):
        # Flat shape: pull metadata from top-level keys.
        fm = {
            "type": entry.get("type", "concept"),
            "domain": entry.get("domain", "general"),
            "tags": entry.get("tags", []),
            "aliases": entry.get("aliases", []),
        }

    body = entry.get("body")
    if not isinstance(body, str):
        # Flat shape: the body is under "content".
        body = entry.get("content")
    if not isinstance(body, str):
        body = ""

    rating = _coerce_rating(entry.get("rating", entry.get("quality_rating")))
    missing = entry.get("missing_info")
    if not isinstance(missing, str):
        missing = ""

    return {
        "id": note_id,
        "frontmatter": fm,
        "body": strip_code_fences(body),
        "rating": rating,
        "missing_info": missing.strip(),
    }


def parse_batch_response(raw: str, batch: Dict[int, Path]) -> Dict[int, dict]:
    """Parse the model's JSON response into {note_id: note_dict}.

    Each note_dict has keys: frontmatter (dict), body (str), rating
    (Optional[float]), missing_info (str). Notes whose id is not in `batch`
    are ignored. Malformed entries are skipped.

    Accepts both the documented `{"notes": [...]}` shape and the flat
    single-note shape some models emit instead.
    """
    data = _extract_json_object(raw)
    if not data:
        return {}

    notes = data.get("notes")
    if not isinstance(notes, list):
        # Flat single-note shape: treat the whole object as one entry.
        notes = [data]

    results: Dict[int, dict] = {}
    for entry in notes:
        normalized = _normalize_entry(entry)
        if normalized is None:
            continue
        note_id = normalized["id"]
        if note_id not in batch:
            continue
        results[note_id] = {
            "frontmatter": normalized["frontmatter"],
            "body": normalized["body"],
            "rating": normalized["rating"],
            "missing_info": normalized["missing_info"],
        }
    return results


def parse_marker_response(raw: str, batch: Dict[int, Path]) -> Dict[int, dict]:
    """Fallback parser for the legacy marker-delimited output format.

    Used when the model ignores the JSON contract (older Ollama, non-Ollama
    backends, or a model that just refuses to comply). Returns the same
    shape as `parse_batch_response`.
    """
    results: Dict[int, dict] = {}
    for m in NOTE_RE.finditer(raw):
        note_id = int(m.group(1))
        if note_id not in batch:
            continue
        note_text = strip_code_fences(m.group(2))
        body, quality = note_text, ""
        if QUALITY_MARKER in note_text:
            body, quality = note_text.split(QUALITY_MARKER, 1)
        fm, body = split_frontmatter(body)
        rating = None
        rm = RATING_RE.search(quality)
        if rm:
            rating = float(rm.group(1))
        results[note_id] = {
            "frontmatter": fm,
            "body": body,
            "rating": rating,
            "missing_info": "",
        }
    return results


def parse_response(raw: str, batch: Dict[int, Path]) -> Dict[int, dict]:
    """Parse a model response, trying JSON first then falling back to markers.

    The marker fallback only runs when the JSON parse yields nothing *and*
    the raw text actually contains marker blocks -- so a genuinely empty
    JSON response (`{"notes": []}`) is not silently reinterpreted.
    """
    parsed = parse_batch_response(raw, batch)
    if parsed:
        return parsed
    if NOTE_START_RE.search(raw):
        return parse_marker_response(raw, batch)
    return parsed


def derive_source_title(input_path: Path, input_text: str) -> str:
    """Return the note's H1 title, falling back to the filename stem."""
    m = H1_RE.search(input_text)
    if m:
        title = m.group(1).strip()
        if title:
            return title
    return input_path.stem


def body_hash(body: str) -> str:
    """Stable hash of a note body, used to decide whether `modified` bumps."""
    return hashlib.sha256(body.strip().encode("utf-8")).hexdigest()


def split_frontmatter(note_body: str) -> Tuple[dict, str]:
    note_body = strip_code_fences(note_body)
    m = FRONTMATTER_RE.match(note_body)
    if not m:
        return {}, note_body.strip()
    try:
        fm = yaml.safe_load(m.group(1)) or {}
        if not isinstance(fm, dict):
            fm = {}
    except yaml.YAMLError:
        fm = {}
    return fm, m.group(2).strip()


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _kebab(value: str) -> str:
    """Lowercase kebab-case a free-form string (e.g. a domain)."""
    return re.sub(r"\s+", "-", str(value).strip().lower())


def normalize_frontmatter(
    fm: dict,
    source_title: str,
    created: Optional[str] = None,
    modified: Optional[str] = None,
) -> dict:
    """Merge LLM-provided metadata with script-controlled, trustworthy fields.

    `status`, `source`, `created`, and `modified` are set by the script,
    never trusted from the model, so they can't be hallucinated.
    """
    today = date.today().isoformat()
    return {
        "type": fm.get("type", "concept"),
        "domain": _kebab(fm.get("domain", "general")) or "general",
        "status": "atomic",
        "tags": _as_list(fm.get("tags")),
        "aliases": _as_list(fm.get("aliases")),
        "source": f'[[{source_title}]]',
        "created": created or today,
        "modified": modified or today,
    }


def render_note(frontmatter: dict, body: str) -> str:
    fm_yaml = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True, default_flow_style=False)
    # PyYAML quotes wikilinks like '[[TCP]]' because '[' starts a flow
    # sequence. Obsidian expects the unquoted form, so strip the quotes
    # for the `source` key only.
    source = frontmatter.get("source")
    if isinstance(source, str) and source.startswith("[[") and source.endswith("]]"):
        quoted = yaml.safe_dump({"source": source}, default_flow_style=False).strip()
        fm_yaml = fm_yaml.replace(quoted, f"source: {source}")
    return f"---\n{fm_yaml}---\n\n{body.strip()}\n"
