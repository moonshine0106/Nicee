"""Streaming and static credential scrubbing with 128-char pending-tail retention (§4.3)."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any

TAIL_HOLD_CHARS = 128
_MAX_SENSITIVE_HOLD_CHARS = 65536

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN\s+[A-Z0-9 _-]*?(?:KEY|SECRET|TOKEN|CERTIFICATE)[A-Z0-9 _-]*-----"
    r"[\s\S]*?"
    r"-----END\s+[A-Z0-9 _-]+-----",
    re.IGNORECASE,
)
_PEM_START_RE = re.compile(r"-----BEGIN(?:\s+[A-Z0-9 _-]*)?$", re.IGNORECASE)
_PEM_OPEN_RE = re.compile(
    r"-----BEGIN\s+[A-Z0-9 _-]*?(?:KEY|SECRET|TOKEN|CERTIFICATE)[A-Z0-9 _-]*-----",
    re.IGNORECASE,
)
_PEM_CLOSE_RE = re.compile(r"-----END\s+[A-Z0-9 _-]+-----", re.IGNORECASE)

_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}(?:\.[A-Za-z0-9_-]*)?\b")
_SENSITIVE_KV_RE = re.compile(
    r"(?i)\b((?:[a-z0-9_-]+[_-])?(?:api[_-]?key|apikey|secret|token|password|passwd|pwd|authorization|credential|private[_-]?key|access[_-]?key|session[_-]?secret))\b"
    r"(\s*[:=]\s*)"
    r"(\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
)
_AUTH_SCHEME_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_PREFIXED_SECRET_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{10,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,}|xox[baprs]-[A-Za-z0-9-]+|npm_[A-Za-z0-9]{12,}|hf_[A-Za-z0-9]{12,})\b"
)
_URL_USERINFO_RE = re.compile(
    r"(?<![a-zA-Z0-9+_.-])([a-zA-Z][a-zA-Z0-9+_.-]*://)((?:(?!://)[^\s/?#\"'<>])+)@"
)

# Active streaming sensitive-prefix state machine detectors (match incomplete tokens extending past 128 chars).
_ACTIVE_OPEN_TOKEN_RE = re.compile(
    r"(?is)"
    r"(?:"
    r"-----BEGIN\s+[A-Z0-9 _-]*"
    r"|\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]*"
    r"|\beyJ[A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]*){0,2}"
    r"|\b(?:sk-|gh[pousr]_|AKIA|AIza|xox[baprs]-|npm_|hf_)[A-Za-z0-9_-]*"
    r"|\b(?:[a-z0-9_-]+[_-])?(?:api[_-]?key|apikey|secret|token|password|passwd|pwd|authorization|credential|private[_-]?key|access[_-]?key|session[_-]?secret)\s*[:=]\s*(?:\"[^\"]*|\'[^\']*|[^\s,;&]*)"
    r"|[a-zA-Z][a-zA-Z0-9+_.-]*://[^\s/?#\"'<>@]*"
    r")$"
)


def scrub_secret_text(value: Any, *, max_len: int | None = None) -> str:
    """Scrub known credential/secret patterns (including PEM blocks and JWTs) from text."""
    if value is None:
        return ""
    text = str(value)
    if "-----BEGIN" in text or "-----begin" in text:
        text = _PEM_BLOCK_RE.sub("[REDACTED]", text)
    if "://" in text and "@" in text:
        text = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", text)
    text = _AUTH_SCHEME_RE.sub(r"\1 [REDACTED]", text)
    if "eyJ" in text:
        text = _JWT_RE.sub("[REDACTED]", text)
    text = _PREFIXED_SECRET_RE.sub("[REDACTED]", text)
    text = _SENSITIVE_KV_RE.sub(r"\1\2[REDACTED]", text)
    if max_len is not None and len(text) > max_len:
        if max_len <= 3:
            return text[:max_len]
        return text[: max_len - 3] + "..."
    return text


def _find_unterminated_sensitive_start(buf: str) -> int | None:
    """Return index where an unterminated sensitive segment starts in `buf`, or None."""
    # Check for open PEM block without closing -----END ...-----
    last_begin = -1
    for m in _PEM_OPEN_RE.finditer(buf):
        last_begin = m.start()
    if last_begin != -1:
        after_begin = buf[last_begin:]
        if not _PEM_CLOSE_RE.search(after_begin):
            return last_begin

    # Check if buffer ends with partial -----BEGIN ... header
    m_partial_begin = _PEM_START_RE.search(buf)
    if m_partial_begin is not None:
        return m_partial_begin.start()

    # Check if buffer ends inside an open sensitive token / JWT / Bearer / KV / URL userinfo
    m_open = _ACTIVE_OPEN_TOKEN_RE.search(buf)
    if m_open is not None:
        return m_open.start()
    return None


def _find_spanning_regex_start(buf: str, safe_cutoff: int) -> int | None:
    """If any known secret regex spans across `safe_cutoff`, return its start index."""
    earliest: int | None = None
    for pat in (
        _PEM_BLOCK_RE,
        _URL_USERINFO_RE,
        _AUTH_SCHEME_RE,
        _JWT_RE,
        _PREFIXED_SECRET_RE,
        _SENSITIVE_KV_RE,
    ):
        for m in pat.finditer(buf):
            if m.start() < safe_cutoff <= m.end():
                if earliest is None or m.start() < earliest:
                    earliest = m.start()
    return earliest


@dataclass
class _StreamBuffer:
    buf: str = ""
    overlong_mode: str | None = None  # None | "token" | "pem"
    overlong_tail: str = ""


class StreamScrubber:
    """Per-(run_id, stream_id) streaming credential scrubber.

    Guarantees:
    - Always retains a 128-char pending tail while streaming; never flushes the tail on
      silence timers or tool events.
    - Holds >128-char sensitive segments (PEM blocks, JWTs, Bearer/prefixed/KV tokens)
      until their closing boundary or stream completion, adjusting cutpoints so even
      already-closed secret matches never straddle the emitted slice boundary.
    - Enters continuous overlong-secret suppression mode when >64 KiB sensitive streams
      exceed the hold budget until a safe closing delimiter (`\\s` or `-----END ...-----`).
    - On normal stream completion, scrubs and flushes the final tail.
    - On abort/incomplete termination, discards the unverified tail and emits `[redacted-incomplete-tail]`.
    """

    def __init__(self, *, tail_hold_chars: int = TAIL_HOLD_CHARS) -> None:
        self._tail_hold_chars = max(128, int(tail_hold_chars))
        self._streams: dict[tuple[str, str], _StreamBuffer] = {}

    def feed(self, run_id: str, stream_id: str, chunk: str) -> str:
        """Append `chunk` for `(run_id, stream_id)` and return only safe scrubbed prefix."""
        if not chunk:
            return ""
        st = self._streams.setdefault((run_id, stream_id), _StreamBuffer())

        emitted_parts: list[str] = []
        remaining = chunk
        if st.overlong_mode == "pem":
            combined_overlong = st.overlong_tail + remaining
            m_end = _PEM_CLOSE_RE.search(combined_overlong)
            if m_end is None:
                # Keep sliding tiny tail solely to catch split `-----END ...-----` delimiter
                st.overlong_tail = combined_overlong[-64:]
                return ""
            st.overlong_mode = None
            st.overlong_tail = ""
            remaining = combined_overlong[m_end.end() :]
        elif st.overlong_mode == "token":
            m_ws = re.search(r"[\s,;\"'<>]", remaining)
            if m_ws is None:
                return ""
            st.overlong_mode = None
            st.overlong_tail = ""
            remaining = remaining[m_ws.start() :]

        st.buf += remaining
        if len(st.buf) <= self._tail_hold_chars:
            return "".join(emitted_parts)

        safe_cutoff = len(st.buf) - self._tail_hold_chars
        unterminated_at = _find_unterminated_sensitive_start(st.buf)
        if unterminated_at is not None and unterminated_at < safe_cutoff:
            # Hold from `unterminated_at` onward so >128-char secrets cannot leak!
            if len(st.buf) - unterminated_at > _MAX_SENSITIVE_HOLD_CHARS:
                prefix = st.buf[:unterminated_at]
                held = st.buf[unterminated_at:]
                is_pem = bool(_PEM_OPEN_RE.match(held) or _PEM_START_RE.match(held))
                st.overlong_mode = "pem" if is_pem else "token"
                st.overlong_tail = held[-64:] if is_pem else ""
                st.buf = "[REDACTED]"
                return scrub_secret_text(prefix)
            safe_cutoff = unterminated_at

        spanning_at = _find_spanning_regex_start(st.buf, safe_cutoff)
        if spanning_at is not None and spanning_at < safe_cutoff:
            safe_cutoff = spanning_at

        if safe_cutoff <= 0:
            return ""

        emit_raw = st.buf[:safe_cutoff]
        st.buf = st.buf[safe_cutoff:]
        return scrub_secret_text(emit_raw)

    def pending_len(self, run_id: str, stream_id: str) -> int:
        st = self._streams.get((run_id, stream_id))
        return len(st.buf) if st is not None else 0

    def finish(self, run_id: str, stream_id: str, *, completed: bool) -> str:
        """Finalize `(run_id, stream_id)`: scrub & flush on `completed=True`, redact incomplete tail on abort."""
        st = self._streams.pop((run_id, stream_id), None)
        if st is None:
            return ""
        if st.overlong_mode is not None:
            if not completed:
                prefix = scrub_secret_text(st.buf) if st.buf and st.buf != "[REDACTED]" else ""
                return prefix + "[redacted-incomplete-tail]"
            return "[REDACTED]" if st.buf == "[REDACTED]" else scrub_secret_text(st.buf)
        if not st.buf:
            return ""
        if not completed:
            unterminated_at = _find_unterminated_sensitive_start(st.buf)
            if unterminated_at is not None and unterminated_at > 0:
                safe_prefix = scrub_secret_text(st.buf[:unterminated_at])
                return safe_prefix + "[redacted-incomplete-tail]"
            return "[redacted-incomplete-tail]"
        return scrub_secret_text(st.buf)

    def abort_run(self, run_id: str) -> dict[str, str]:
        """Abort all active streams for `run_id`, redacting incomplete tails."""
        keys = [k for k in self._streams if k[0] == run_id]
        out: dict[str, str] = {}
        for k in keys:
            out[k[1]] = self.finish(k[0], k[1], completed=False)
        return out
