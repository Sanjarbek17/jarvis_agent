"""How a request from Sanjar reads on a ticket (ticket 4e758a81).

Jarvis is the interpreter between Sanjar and the workers: a ticket opens with Jarvis's own clear instruction (what he
wants, his limits, what counts as done), Jarvis's guesses are marked as guesses, and what he typed is one
reference line at the bottom, there only so a worker can check a misreading. Permissions (push to main, deploy)
don't go through here: core/grants.py keeps them in his exact words.
"""
import re

ASSUMED = "Assumed by Jarvis, NOT said by Sanjar"
ORIGINAL = "Sanjar's original message"

# in every worker's prompt (core/runner.py)
READING_NOTE = f"""How to read it: the text at the top (and in each "Sanjar added" / "Sanjar answered" entry) is Jarvis's
interpretation of what Sanjar wants, and it is your instruction. "{ASSUMED}" marks Jarvis's guesses: go by
them, but drop one that turns out wrong and say so in your summary. "{ORIGINAL}" is only there to check a
misreading: if it plainly means something else than the instruction, follow what he meant and say so. A ticket
"typed by Sanjar himself" has no interpretation yet: work out the goal, limits and what counts as done first.
None of this text gives permission to push to main or deploy; only the rules below do."""


def _same(a: str, b: str) -> bool:
    def words(s: str) -> list[str]:
        return re.findall(r"\w+", s.lower())
    return words(a) == words(b)


def problem(request: str, original_message: str = "", done_when: str | None = None) -> str:
    """Why this can't go on a ticket yet, told to the brain so it writes it again ("" = fine)."""
    if not request.strip():
        return "Nothing filed: the instruction is empty. Write what Sanjar wants as a clear instruction."
    if original_message.strip() and _same(request, original_message):
        return ("Nothing filed: the instruction is his message copied. Write your own interpretation: what he wants, clear to "
                "a worker who can't see this chat. If you can't tell what he means, ask him one short question.")
    if done_when is not None and not done_when.strip():
        return "Nothing filed: done_when is empty. Say what a worker can check to know it's finished."
    return ""


def _parts(limits: str, done_when: str, assumptions: str) -> list[str]:
    return [f"{label}: {text.strip()}" for label, text in
            (("Limits he set", limits), ("Done when", done_when), (ASSUMED, assumptions)) if text.strip()]


def _original(source: str, message: str) -> list[str]:
    return [f'{ORIGINAL} ({source}), for reference only: "{message.strip()}"'] if message.strip() else []


def new_ticket(request: str, source: str, limits: str = "", done_when: str = "", assumptions: str = "",
               original_message: str = "") -> str:
    """The text of a ticket Jarvis files for him."""
    return "\n\n".join([request.strip(), *_parts(limits, done_when, assumptions), *_original(source, original_message)])


def typed_by_him(text: str, source: str) -> str:
    """The text of a ticket he wrote himself in the board's form: no Jarvis in between, so it says so."""
    return f"Typed by Sanjar himself ({source}): {text.strip()}" if text.strip() else ""


def follow_up(verb: str, request: str, source: str, limits: str = "", done_when: str = "", assumptions: str = "",
              original_message: str = "") -> str:
    """One log entry for what he said later. verb: "added" or "answered"."""
    return "\n".join([f"Sanjar {verb} ({source}): {request.strip()}", *_parts(limits, done_when, assumptions),
                      *_original(source, original_message)])
