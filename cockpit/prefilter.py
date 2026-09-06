"""ripgrep prefilter for search.

Scanning every transcript in Python costs a second or so today and grows with your
history. ripgrep can narrow the field first — but it searches the *raw JSON*, where the
text has been escaped, so it is only usable when a query is guaranteed to appear
byte-for-byte in the file.

The failure mode to design against is a **false negative**: a session ripgrep fails to
match is dropped silently, and you never learn the result was missing. False positives
are harmless, because candidates are still parsed and filtered properly afterwards.
So the gate below is deliberately conservative — when in doubt, no prefilter and every
session is scanned, exactly as before.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path

#: Printable ASCII except `"` and `\`, the two characters JSON escapes inside a string.
#: Anything outside this range may be stored escaped — `…` is written `…`, a newline
#: as `\n` — so a raw-bytes search for it would miss transcripts that do contain it.
_SAFE_PROBE = re.compile(r"^[\x20-\x21\x23-\x5b\x5d-\x7e]+$")

#: Below this length a probe matches almost everything, so it buys nothing.
_MIN_PROBE_LEN = 3

#: Keep argv comfortably inside the OS limit on very large histories.
_BATCH = 500


def safe_probe(query: str, *, regex: bool, synthesized_kinds: bool) -> str | None:
    """Return a literal safe to search raw JSON with, or None to scan everything.

    ``regex`` queries are refused because the pattern would be applied to JSON rather
    than to message text — ``^`` would anchor to the start of a record, not a message.

    ``synthesized_kinds`` covers turns whose text cockpit assembles rather than reads
    verbatim (tool_use is rendered as ``"<name> <json input>"``), which by definition
    cannot be found in the file as written.
    """
    if regex or synthesized_kinds:
        return None
    if len(query) < _MIN_PROBE_LEN:
        return None
    return query if _SAFE_PROBE.match(query) else None


def rg_candidates(
    files: Iterable[tuple[str, Path]],
    probe: str,
    *,
    ignore_case: bool = False,
) -> set[str] | None:
    """Session ids whose transcript contains ``probe``, or None if unavailable.

    None means "could not narrow" — the caller must fall back to scanning everything.
    An empty set is a real answer: nothing matched.
    """
    if shutil.which("rg") is None:
        return None

    by_path = {str(path): sid for sid, path in files}
    if not by_path:
        return set()

    paths = list(by_path)
    found: set[str] = set()

    for start in range(0, len(paths), _BATCH):
        batch = paths[start : start + _BATCH]
        cmd = ["rg", "--files-with-matches", "--fixed-strings", "--no-messages"]
        if ignore_case:
            cmd.append("--ignore-case")
        cmd += ["--", probe, *batch]

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode > 1:  # 0 = matches, 1 = no matches, 2+ = failure
            return None

        for line in result.stdout.splitlines():
            sid = by_path.get(line.strip())
            if sid:
                found.add(sid)

    return found
