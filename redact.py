"""
redact.py — hide provider logins in anything that leaves the process.

Xtream providers put the username and password in every URL, and `requests` puts
the URL in every exception message. Pass exception text through redact() before
returning it to a client. The logging formatters do it for every log line.
"""
import logging
import re

_MASK = "***"

_RULES = [
    # http://user:pass@host
    (re.compile(r"(://)[^/\s@:]+:[^/\s@]+@"), rf"\1{_MASK}:{_MASK}@"),
    # ?username=…&password=…
    (re.compile(r"(?i)((?:username|password|passwd|\buser|\bpass|\btoken)=)[^&\s\"'<>)\]]+"), rf"\1{_MASK}"),
    # The same, percent-encoded inside another URL
    (re.compile(r"(?i)((?:username|password|token)%3D)(?:(?!%26)[^&\s\"'<>)\]])+"), rf"\1{_MASK}"),
    (re.compile(r"(?i)(%2F(?:live|movie|series|timeshift)%2F)[^&\s\"'<>]+%2F"), rf"\1{_MASK}%2F{_MASK}%2F"),
    # "username": "…" in a dumped API reply
    (re.compile(r"(?i)([\"'](?:username|password)[\"']\s*:\s*)(\"[^\"]*\"?|'[^']*'?)"), rf'\1"{_MASK}"'),
    # /live/USER/PASS/ID.ts
    (re.compile(r"(?i)(/(?:live|movie|series|timeshift)/)[^\s\"'<>]+/"), rf"\1{_MASK}/{_MASK}/"),
    # http://host/USER/PASS/ID, also as requests writes it: "with url: /USER/PASS/ID"
    (re.compile(r"(?i)(https?://[^/\s]+/|\burl: /)(?!(?:live|movie|series|timeshift)/)"
                r"[^/\s]+/[^\s\"'<>]+?(?=/\d+(?:\.\w+)?(?:[\s\"'?)<>,;:]|$))"), rf"\1{_MASK}/{_MASK}"),
]


def redact(value) -> str:
    text = str(value)
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    return text


class RedactingFormatter(logging.Formatter):
    """Wraps another formatter and masks its finished output, tracebacks included."""

    def __init__(self, inner: logging.Formatter):
        super().__init__()
        self._inner = inner

    def format(self, record: logging.LogRecord) -> str:
        return redact(self._inner.format(record))
