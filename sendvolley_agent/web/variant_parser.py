from __future__ import annotations

# Parse the agent's `━━━ Variant N (angle) ━━━` separator format out of an
# assistant message into structured variant objects so the chat UI can
# render them as copy-to-clipboard cards.
#
# Per §6.3 the agent is instructed to use this exact separator. We parse
# defensively though: stray whitespace, missing angle, missing Subject/Body
# labels, or just plain prose-with-variant-vibes should not throw — the
# fallback is to render the message as plain text.
#
# Public surface:
#   parse_variants(text)  → ParsedMessage
#   ParsedMessage.has_variants → bool
#   ParsedMessage.preamble    → str (everything before the first separator)
#   ParsedMessage.variants    → list[Variant]
#   ParsedMessage.trailer     → str (everything after the last variant block)
#
# The chat template renders preamble + variant cards + trailer when
# `has_variants` is true, falling back to the raw text otherwise.

import re
from dataclasses import dataclass

# Note the trailing `\n?` — separators may or may not have a trailing newline
# depending on how Claude rendered them. The `(?P<angle>...)?` makes the
# angle parenthetical optional; the agent SHOULD include it, but a missing
# angle should not break parsing.
_SEPARATOR_RE = re.compile(
    r"^━━━\s*Variant\s+(?P<index>\d+)(?:\s*\((?P<angle>[^)]+)\))?\s*━━━\s*$",
    re.MULTILINE,
)

# The `[tokens: ... in / ... out]` trailer that tools/sendvolley.py appends.
# Strip it from variant content if the agent leaks it through verbatim.
_TOKENS_TRAILER_RE = re.compile(
    r"\n*\[tokens:\s*\d+\s*in\s*/\s*\d+\s*out\]\s*$",
)


@dataclass(frozen=True, slots=True)
class Variant:
    index: int
    angle: str           # may be empty if no angle was given
    subject: str         # may be empty if no Subject: line was found
    body: str            # the rest of the variant block, trimmed


@dataclass(frozen=True, slots=True)
class ParsedMessage:
    preamble: str
    variants: list[Variant]
    trailer: str

    @property
    def has_variants(self) -> bool:
        return len(self.variants) > 0


def _parse_variant_block(text: str, index: int, angle: str) -> Variant:
    """Extract subject + body from a single variant chunk. Tolerant of
    missing labels: if 'Subject:' isn't on its own line, body absorbs
    everything; if 'Body:' isn't labelled, the lines after the subject
    line become the body."""
    text = _TOKENS_TRAILER_RE.sub("", text).strip()

    subject = ""
    body = text

    # Subject line: "Subject: <one line>" — case-sensitive per Worker output.
    m = re.search(r"^Subject:\s*(.+)$", text, re.MULTILINE)
    if m:
        subject = m.group(1).strip()
        # Body: everything after a "Body:" line, OR everything after the
        # subject if there's no "Body:" label.
        body_match = re.search(r"^Body:\s*\n(.*)\Z", text, re.MULTILINE | re.DOTALL)
        if body_match:
            body = body_match.group(1).strip()
        else:
            # Take everything after the subject line.
            after = text[m.end():].lstrip("\n")
            body = after.strip()

    return Variant(index=index, angle=angle.strip(), subject=subject, body=body)


def parse_variants(text: str) -> ParsedMessage:
    """Split `text` on `━━━ Variant N (angle) ━━━` lines. Return the
    structured message; if no separators are found, `variants` is empty and
    the entire text becomes the preamble (the template falls back to
    plain-text rendering)."""
    if not text or "━━━" not in text:
        return ParsedMessage(preamble=text or "", variants=[], trailer="")

    matches = list(_SEPARATOR_RE.finditer(text))
    if not matches:
        return ParsedMessage(preamble=text, variants=[], trailer="")

    preamble = text[: matches[0].start()].rstrip()

    variants: list[Variant] = []
    for i, m in enumerate(matches):
        block_start = m.end()
        block_end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        block = text[block_start:block_end]
        try:
            idx = int(m.group("index"))
        except (TypeError, ValueError):
            idx = i + 1
        angle = m.group("angle") or ""
        variants.append(_parse_variant_block(block, idx, angle))

    # Trailer: anything after the LAST variant block, minus the tokens line
    # (already stripped per-block but we may have multiline content between
    # variants that wraps differently — be conservative).
    trailer = ""
    if variants:
        last = variants[-1]
        # If the last variant absorbed the tokens line, there's no trailer.
        # Otherwise: stuff between the last variant's content and EOF that
        # the per-block parser deliberately left behind.
        # In practice _parse_variant_block consumes to EOF, so trailer is
        # empty. Keep the field for symmetry / future flexibility.
        trailer = ""

    return ParsedMessage(preamble=preamble, variants=variants, trailer=trailer)
