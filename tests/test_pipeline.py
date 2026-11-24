"""End-to-end tests for the processing pipeline, using a mock LLM backend
so no real Ollama server is required."""
from pathlib import Path

from nexus_formatter.config import Config
from nexus_formatter.parsing import (
    PROMPT_VERSION,
    body_hash,
    derive_source_title,
    parse_batch_response,
    parse_response,
    strip_code_fences,
)
from nexus_formatter.processor import run
from tests.mock_client import AlwaysFailClient, MockOllamaClient

PROMPT = "(test system prompt)"


def make_config(tmp_path, **overrides):
    input_dir = tmp_path / "raw"
    input_dir.mkdir()
    defaults = dict(
        input_dir=input_dir,
        output_dir=tmp_path / "processed",
        review_dir=tmp_path / "review",
        log_dir=tmp_path / "logs",
        state_dir=tmp_path / "processed" / ".nexus_state",
        prompt_template_path=Path("prompt_template.md"),
        system_prompt=PROMPT,
        model="mock-model",
        base_url="http://localhost:11434",
        temperature=0.2,
        timeout=30,
        max_retries=3,
        backoff_base=0.01,
        max_notes_per_batch=5,
        max_chars_per_batch=6000,
        force=False,
        dry_run=False,
        only=None,
        verbose=False,
    )
    defaults.update(overrides)
    return Config(**defaults), input_dir


def write_note(input_dir, name, content):
    (input_dir / name).write_text(content, encoding="utf-8")


def test_batches_small_notes_and_writes_frontmatter(tmp_path):
    config, input_dir = make_config(tmp_path, max_notes_per_batch=3)
    write_note(input_dir, "TCP.md", "TCP is a reliable transport protocol...")
    write_note(input_dir, "UDP.md", "UDP is a connectionless transport protocol...")
    write_note(input_dir, "DNS.md", "DNS resolves names to IP addresses...")

    client = MockOllamaClient()
    stats = run(config, client=client)

    assert stats == {"success": 3, "failed": 0, "skipped": 0, "total": 3}
    assert client.calls == 1  # all 3 tiny notes fit in a single batch

    tcp_out = (config.output_dir / "TCP.md").read_text(encoding="utf-8")
    assert tcp_out.startswith("---\n")
    assert "type: concept" in tcp_out
    assert "status: atomic" in tcp_out
    assert 'source: ''[[TCP]]''' in tcp_out
    assert "created:" in tcp_out
    assert "modified:" in tcp_out
    assert "needs_review" not in tcp_out
    assert "# TCP" in tcp_out

    original = (input_dir / "TCP.md").read_text(encoding="utf-8")
    assert "TCP is a reliable transport protocol" in original  # original untouched

    diff_path = config.review_dir / "TCP.diff"
    assert diff_path.exists()


def test_second_run_skips_unchanged_notes(tmp_path):
    config, input_dir = make_config(tmp_path)
    write_note(input_dir, "TCP.md", "TCP content")
    client = MockOllamaClient()

    run(config, client=client)
    assert client.calls == 1

    stats = run(config, client=client)
    assert client.calls == 1  # no new call made
    assert stats["skipped"] == 1
    assert stats["success"] == 0


def test_changed_note_is_reprocessed(tmp_path):
    config, input_dir = make_config(tmp_path)
    write_note(input_dir, "TCP.md", "v1 content")
    client = MockOllamaClient()
    run(config, client=client)

    write_note(input_dir, "TCP.md", "v2 content, quite different now")
    stats = run(config, client=client)
    assert client.calls == 2
    assert stats["success"] == 1


def test_dropped_note_in_batch_falls_back_to_individual_retry(tmp_path):
    config, input_dir = make_config(tmp_path, max_notes_per_batch=3)
    write_note(input_dir, "TCP.md", "TCP content")
    write_note(input_dir, "UDP.md", "UDP content")

    client = MockOllamaClient(drop_ids={2})  # model "forgets" the 2nd note once
    stats = run(config, client=client)

    assert stats["success"] == 2
    assert client.calls == 2  # 1 batch call + 1 fallback call for the dropped note
    assert (config.output_dir / "UDP.md").exists()


def test_truncated_batch_fails_without_individual_retry(tmp_path):
    config, input_dir = make_config(tmp_path, max_notes_per_batch=3)
    write_note(input_dir, "TCP.md", "TCP content")
    write_note(input_dir, "UDP.md", "UDP content")

    client = MockOllamaClient(truncate_ids={2})
    stats = run(config, client=client)

    # Only the truncated note fails; the clean one still succeeds.
    assert stats["success"] == 1
    assert stats["failed"] == 1
    # No pointless individual retry for the truncated note.
    assert client.calls == 1
    assert not (config.output_dir / "UDP.md").exists()
    failed_csv = (config.log_dir / "failed.csv").read_text(encoding="utf-8")
    assert "UDP.md" in failed_csv
    assert "done_reason=length" in failed_csv


def test_force_reprocesses_even_when_unchanged(tmp_path):
    config, input_dir = make_config(tmp_path)
    write_note(input_dir, "TCP.md", "TCP content")
    client = MockOllamaClient()
    run(config, client=client)

    config.force = True
    stats = run(config, client=client)
    assert client.calls == 2
    assert stats["success"] == 1


def test_api_failure_marks_notes_as_failed(tmp_path):
    config, input_dir = make_config(tmp_path)
    write_note(input_dir, "TCP.md", "TCP content")

    stats = run(config, client=AlwaysFailClient())
    assert stats["failed"] == 1
    assert not (config.output_dir / "TCP.md").exists()
    failed_csv = (config.log_dir / "failed.csv").read_text(encoding="utf-8")
    assert "TCP.md" in failed_csv


def test_empty_notes_are_skipped_without_calling_llm(tmp_path):
    config, input_dir = make_config(tmp_path)
    write_note(input_dir, "EMPTY.md", "   \n\n\t\n")
    write_note(input_dir, "TCP.md", "TCP content")

    client = MockOllamaClient()
    stats = run(config, client=client)

    assert client.calls == 1  # only the non-empty note was sent
    assert stats["success"] == 1
    assert stats["skipped"] == 1
    assert not (config.output_dir / "EMPTY.md").exists()


def test_parse_batch_response_tolerates_code_fences(tmp_path):
    batch = {1: tmp_path / "a.md"}
    raw = (
        "```json\n"
        '{"notes": [{"id": 1, "frontmatter": {"type": "concept"}, '
        '"body": "# A", "rating": 8, "missing_info": ""}]}\n'
        "```"
    )
    parsed = parse_batch_response(raw, batch)
    assert 1 in parsed
    assert parsed[1]["body"] == "# A"
    assert parsed[1]["rating"] == 8.0


def test_parse_batch_response_ignores_prose_outside_json(tmp_path):
    batch = {1: tmp_path / "a.md"}
    raw = (
        "Sure, here is the note you asked for:\n\n"
        '{"notes": [{"id": 1, "frontmatter": {"type": "concept"}, '
        '"body": "# A", "rating": 8, "missing_info": ""}]}\n\n'
        "Let me know if you need anything else!"
    )
    parsed = parse_batch_response(raw, batch)
    assert 1 in parsed
    assert parsed[1]["body"] == "# A"


def test_parse_batch_response_returns_empty_on_invalid_json(tmp_path):
    batch = {1: tmp_path / "a.md"}
    assert parse_batch_response("not json at all", batch) == {}


def test_parse_response_falls_back_to_markers(tmp_path):
    batch = {1: tmp_path / "a.md"}
    raw = (
        '>>>NOTE_START id=0001 file="a.md"<<<\n'
        "---\ntype: concept\ndomain: networking\n---\n\n# A\n\nbody\n\n"
        ">>>QUALITY_RATING<<<\nRating: 7/10\nMissing: none\n"
        ">>>NOTE_END id=0001<<<"
    )
    parsed = parse_response(raw, batch)
    assert 1 in parsed
    assert parsed[1]["body"].startswith("# A")
    assert parsed[1]["rating"] == 7.0


def test_parse_response_prefers_json_when_both_present(tmp_path):
    batch = {1: tmp_path / "a.md"}
    raw = (
        '{"notes": [{"id": 1, "frontmatter": {"type": "concept"}, '
        '"body": "# JSON", "rating": 9, "missing_info": ""}]}\n'
        '>>>NOTE_START id=0001 file="a.md"<<<\n# MARKER\n>>>NOTE_END id=0001<<<'
    )
    parsed = parse_response(raw, batch)
    assert parsed[1]["body"] == "# JSON"


def test_marker_mode_end_to_end(tmp_path):
    config, input_dir = make_config(tmp_path)
    write_note(input_dir, "TCP.md", "TCP content")
    client = MockOllamaClient(marker_mode=True)
    stats = run(config, client=client)
    assert stats["success"] == 1
    out = (config.output_dir / "TCP.md").read_text(encoding="utf-8")
    assert "status: atomic" in out
    assert "# TCP" in out


def test_parse_batch_response_accepts_flat_single_note_shape(tmp_path):
    # Some models ignore the {"notes": [...]} contract and emit a flat object.
    batch = {1: tmp_path / "a.md"}
    raw = (
        '{"id": "0001", "file": "a.md", "title": "A", '
        '"content": "# A\\n\\nbody", "quality_rating": "8/10", '
        '"missing_info": "none"}'
    )
    parsed = parse_batch_response(raw, batch)
    assert 1 in parsed
    assert parsed[1]["body"] == "# A\n\nbody"
    assert parsed[1]["rating"] == 8.0
    assert parsed[1]["missing_info"] == "none"


def test_derive_source_title_prefers_h1(tmp_path):
    p = tmp_path / "raw.md"
    assert derive_source_title(p, "# Real Title\n\nbody") == "Real Title"
    assert derive_source_title(p, "no heading here") == "raw"


def test_body_hash_is_stable_and_whitespace_insensitive():
    assert body_hash("# A\n\nbody") == body_hash("  # A\n\nbody  \n")
    assert body_hash("# A") != body_hash("# B")


def test_strip_code_fences_only_unwraps_whole_text():
    assert strip_code_fences("```\nhello\n```") == "hello"
    # A fence in the middle of a body must be preserved.
    body = "intro\n```python\nprint(1)\n```\noutro"
    assert strip_code_fences(body) == body


def test_prompt_version_is_defined():
    assert isinstance(PROMPT_VERSION, int) and PROMPT_VERSION >= 3


def test_created_preserved_and_modified_bumps_only_on_body_change(tmp_path):
    config, input_dir = make_config(tmp_path)
    write_note(input_dir, "TCP.md", "TCP content")
    client = MockOllamaClient()

    run(config, client=client)
    first = (config.output_dir / "TCP.md").read_text(encoding="utf-8")
    assert "created:" in first and "modified:" in first

    # Force a reprocess with identical model output: modified must not bump.
    config.force = True
    run(config, client=client)
    second = (config.output_dir / "TCP.md").read_text(encoding="utf-8")
    assert _fm_field(first, "created") == _fm_field(second, "created")
    assert _fm_field(first, "modified") == _fm_field(second, "modified")


def test_low_rating_logs_warning_without_needs_review_tag(tmp_path, caplog):
    config, input_dir = make_config(tmp_path)
    write_note(input_dir, "TCP.md", "TCP content")
    client = MockOllamaClient(low_rating_ids={1})

    with caplog.at_level("WARNING"):
        run(config, client=client)

    out = (config.output_dir / "TCP.md").read_text(encoding="utf-8")
    assert "needs_review" not in out
    assert "status: atomic" in out
    assert any("Low quality rating" in r.message for r in caplog.records)


def _fm_field(text: str, key: str) -> str:
    for line in text.splitlines():
        if line.startswith(f"{key}:"):
            return line.split(":", 1)[1].strip()
    return ""
