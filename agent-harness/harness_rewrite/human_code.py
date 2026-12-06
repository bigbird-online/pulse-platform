"""The human's approval, in a native conversation, of content the Agent showed.

Exploratory completion (an evidence mapping) and a project launch (origin and definition)
are approved this way, through the conversation itself; there is no other channel.

- The kernel renders the content as a fenced `pulse-confirm` block: its first line
  `code: <confirmation code>`, then one line per field (`preview`). A native call without
  a human reference returns this block (`needs_confirmation`) and writes nothing.
- The Agent pastes the block into its reply. The Host reads only that block in the Agent's
  visible reply right before the human's latest message: exactly one block, its code field
  this command's code, and its lines equal to this command's lines (trailing whitespace
  aside). Text outside the block, codes quoted in a definition included, is never read.
- The human approves by replying with the code alone, optionally after 确认, 同意 or approve
  (`approves`). A refusal, a question or any other words around the code approve nothing.

An external entry's platform confirmation covers the whole command instead.
"""

from __future__ import annotations

import json
import re

from .model import Rejected

FENCE = "pulse-confirm"
APPROVAL = r"(?:确认|同意|approve)?\s*"


def one_line(value: object) -> str:
    """A field value on one line of the block (line breaks shown as ⏎)."""
    return str(value).replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ⏎ ")


def preview(code: str, lines: list[str]) -> str:
    return "\n".join(["```" + FENCE, f"code: {code}", *lines, "```"])


def blocks(reply: str) -> list[list[str]]:
    """The pulse-confirm blocks of a reply, each as its lines without trailing whitespace."""
    found: list[list[str]] = []
    current: list[str] | None = None
    for raw in reply.splitlines():
        line = raw.rstrip()
        if current is None:
            if line.strip() == "```" + FENCE:
                current = []
        elif line.strip() == "```":
            found.append(current)
            current = None
        else:
            current.append(line)
    return found


def approves(answer: str, code: str) -> bool:
    """The human's whole message is the code, optionally after 确认, 同意 or approve."""
    return re.fullmatch(APPROVAL + re.escape(code), answer.strip(), re.IGNORECASE) is not None


def answer_text(raw: bytes) -> str:
    """The human's own words in a Host-held native input record."""
    message = json.loads(raw)["source"]["message"]
    return message if isinstance(message, str) else ""


def ask(code: str, lines: list[str], what: str) -> str:
    return (
        f"Show the human this block exactly as it is, and ask them to reply with {code} alone "
        f"(or 确认 {code}) to approve this {what}; then submit the same command with their reply as "
        f"the top-level human_input_ref:\n{preview(code, lines)}"
    )


def check(reply: str, answer: str, code: str, lines: list[str], what: str) -> str:
    if not approves(answer, code):
        raise Rejected(
            "source_invalid",
            f"The human's latest message is not an explicit approval of this {what}: only a reply "
            f"of {code} alone (or 确认 {code}) approves. " + ask(code, lines, what),
        )
    found = blocks(reply)
    if len(found) != 1:
        raise Rejected(
            "source_invalid",
            f"Your reply before the human's answer must show exactly one ```{FENCE} block, not "
            f"{len(found)}. " + ask(code, lines, what),
        )
    expected = [f"code: {code}", *(line.rstrip() for line in lines)]
    shown = found[0]
    if shown[:1] != expected[:1]:
        raise Rejected(
            "source_invalid",
            f"The ```{FENCE} block you showed is for another {what} (its first line is "
            f"{(shown or [''])[0]!r}). " + ask(code, lines, what),
        )
    if shown != expected:
        line = next((e for s, e in zip(shown, expected) if s != e), None) or (
            "a missing line" if len(shown) < len(expected) else "an extra line")
        raise Rejected(
            "source_invalid",
            f"The ```{FENCE} block you showed differs from this {what} at {line!r}. "
            + ask(code, lines, what),
        )
    return code
