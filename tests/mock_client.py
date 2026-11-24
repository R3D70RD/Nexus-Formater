"""A fake LLM backend for exercising the pipeline without a real Ollama
server. Implements the same `.chat(system_prompt, user_prompt) -> str`
interface as OllamaClient so it can be swapped in via dependency injection."""
from __future__ import annotations

import json
import re

from nexus_formatter.ollama_client import OllamaError

NOTE_RE = re.compile(
    r'>>>NOTE_START id=(\d{4}) file="([^"]*)"<<<\n(.*?)\n>>>NOTE_END id=\1<<<',
    re.DOTALL,
)


class MockOllamaClient:
    """Echoes back a plausible atomic note for each note in the prompt.

    drop_ids: note ids to silently omit from the response, simulating a
        model that "forgets" a note in a batch (exercises the fallback
        to individual processing).
    truncate_ids: note ids whose entry is cut off mid-JSON, simulating
        hitting the output token limit.
    low_rating_ids: note ids that should be returned with rating < 6.
    """

    def __init__(self, drop_ids=None, truncate_ids=None, low_rating_ids=None,
                 marker_mode=False):
        self.drop_ids = set(drop_ids or [])
        self.truncate_ids = set(truncate_ids or [])
        self.low_rating_ids = set(low_rating_ids or [])
        # Emit the legacy marker-delimited format instead of JSON, to
        # exercise the parser's fallback path.
        self.marker_mode = marker_mode
        self.calls = 0
        self.last_done_reason = None

    def chat(self, system_prompt: str, user_prompt: str) -> str:
        self.calls += 1
        self.last_done_reason = "stop"
        notes = []
        for m in NOTE_RE.finditer(user_prompt):
            note_id, filename, content = int(m.group(1)), m.group(2), m.group(3)
            if note_id in self.drop_ids:
                continue
            if note_id in self.truncate_ids:
                # Simulate hitting the output token limit mid-JSON. The
                # response is cut off, so only the notes completed *before*
                # this one survive as valid JSON. done_reason=length tells
                # the processor the rest were lost to truncation.
                self.last_done_reason = "length"
                return json.dumps({"notes": notes})
            title = filename.rsplit(".", 1)[0]
            rating = 4 if note_id in self.low_rating_ids else 8
            if self.marker_mode:
                notes.append({
                    "id": note_id,
                    "frontmatter": {
                        "type": "concept",
                        "domain": "computer-networking",
                        "tags": [title.lower()],
                        "aliases": [title],
                    },
                    "body": (
                        f"# {title}\n\n"
                        f"## Purpose\n"
                        f"Explains {title}, derived from: {content.strip()[:40]}...\n\n"
                        f"## Key Ideas\n- Core point about {title}\n\n"
                        f"## Related Concepts\n- [[Networking]]\n\n"
                        f"## Search Keywords\n{title}, {title.lower()}"
                    ),
                    "rating": rating,
                    "missing_info": "nothing major" if rating >= 6 else "thin source",
                })
                continue
            notes.append({
                "id": note_id,
                "frontmatter": {
                    "type": "concept",
                    "domain": "computer-networking",
                    "tags": [title.lower()],
                    "aliases": [title],
                },
                "body": (
                    f"# {title}\n\n"
                    f"## Purpose\n"
                    f"Explains {title}, derived from: {content.strip()[:40]}...\n\n"
                    f"## Key Ideas\n- Core point about {title}\n\n"
                    f"## Related Concepts\n- [[Networking]]\n\n"
                    f"## Search Keywords\n{title}, {title.lower()}"
                ),
                "rating": rating,
                "missing_info": "nothing major" if rating >= 6 else "thin source",
            })
        if self.marker_mode:
            return self._render_markers(notes)
        return json.dumps({"notes": notes})

    @staticmethod
    def _render_markers(notes) -> str:
        """Render notes in the legacy marker-delimited format."""
        parts = []
        for n in notes:
            fm = n["frontmatter"]
            fm_yaml = (
                f"---\n"
                f"type: {fm['type']}\n"
                f"domain: {fm['domain']}\n"
                f"tags:\n" + "".join(f"  - {t}\n" for t in fm["tags"]) +
                f"aliases:\n" + "".join(f"  - {a}\n" for a in fm["aliases"]) +
                f"---\n"
            )
            parts.append(
                f'>>>NOTE_START id={n["id"]:04d} file="x.md"<<<\n'
                f"{fm_yaml}\n{n['body']}\n\n"
                f">>>QUALITY_RATING<<<\n"
                f"Rating: {int(n['rating'])}/10\n"
                f"Missing: {n['missing_info']}\n"
                f'>>>NOTE_END id={n["id"]:04d}<<<'
            )
        return "\n\n".join(parts)


class AlwaysFailClient:
    """Simulates a fully unreachable / broken Ollama server."""

    def chat(self, system_prompt: str, user_prompt: str) -> str:
        raise OllamaError("server is down")
