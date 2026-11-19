# This program is part of Gluesync.
#
# Bootstrapper is dual-licensed under the following licenses:
#
# 1. GNU General Public License (GPL) Version 3
#    You may use, modify, and distribute this software under the terms of the GPL v3.
#    See the LICENSE-GPL file or <http://www.gnu.org/licenses/gpl-3.0.html> for details.
#    This option is available at no cost, but any derivative works must also be licensed under GPL v3.
#
# 2. MOLO17 Commercial License
#    Alternatively, you may use this software under the MOLO17 Commercial License,
#    which includes a warranty and permits proprietary use. Contact MOLO17 at info@molo17.com
#    for licensing terms and conditions.
#
# You must choose one of these licenses to use this software. Using this software implies
# acceptance of one of these licenses. See the accompanying LICENSE files or contact
# MOLO17 for more information.
#
# Copyright (C) 2025 MOLO17. All rights reserved.

"""Hide credentials before a request or its headers reach a log."""

import re
from typing import Any, List
from urllib.parse import urlsplit, urlunsplit

REDACTED = "***"

# A key holding any of these (case and separators ignored) is a credential: its whole value is hidden, a map or a list
# too. The connection string (a JDBC URL carries its password), the account key (``azureAccountKey``) and the access
# key are among them.
_SENSITIVE_PARTS = ("password", "passphrase", "secret", "token", "apikey", "privatekey", "authorization",
                    "storagekey", "connectionstring", "accountkey", "accesskey")
# Beyond those, a key that names a secret by CoreHub's rule (matched with case and separators ignored: ``passwd``,
# ``sshPass``, ``keystorePass``, ``credential``...) hides a single value (a text or a number) and every value of a list
# under it, as the export seals them; a map under it (``hostCredentials``, ``customHostCredentials``) holds a
# connection, whose host and port stay readable, and is redacted key by key, as CoreHub's rule recurses into maps. A
# flag stays readable (``hasCredential: true``, ``bypass: false``). The rule is the one of
# ``utils.sealed_secrets.SECRET_KEY_PATTERN`` (a test keeps them equal): it is not imported from there, as the
# Bootstrapper's bundle has this module and not that one.
SECRET_KEY_PATTERN = re.compile(
    r"pass(word)?|secret|token|private_?key|credential|api_?key|access_?key|account_?key|connection_?string",
    re.IGNORECASE,
)
# The custom headers of a webhook: each value is a credential whatever the header's name (``X-Hook-Key``), as the
# export counts them; the names stay readable.
_HEADER_MAP_KEYS = frozenset({"customheaders"})
# The URL of a webhook: its user part (``https://user:pass@...``, ``https://TOKEN@...``) and its query string
# (``?token=...``, ``?sig=...``) may be a credential, as the export counts them (url_carries_credential), and so may
# its path (Slack, Teams and Discord put the credential there), which no rule can tell apart: the log hides all three,
# only the scheme, host and port stay readable.
_URL_KEYS = frozenset({"webhookurl"})
# A text that may quote such a URL: the error message of a webhook delivery log or dead letter, where Core Hub keeps
# what its HTTP client said of a delivery that failed ("Request timeout has expired [url=https://.../in?token=...,
# request_timeout=30000 ms]"). The URLs it quotes are redacted as a webhook's URL, the rest of it stays readable.
_TEXT_WITH_URL_KEYS = frozenset({"errormessage"})
# A URL quoted in a text: a scheme, ``://``, and what follows up to a blank, a quote or an angle bracket; a comma
# ends it only before a blank (Core Hub's HTTP client writes "[url=..., request_timeout=...]").
_URL_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://(?:[^\s\"'<>,]|,(?!\s))+")
# Punctuation that ends a sentence or closes a bracket around a URL, rather than being part of it.
_TRAILING_PUNCTUATION = ".,;:!?)]"


def _normalized(key: Any) -> str:
    return str(key).lower().replace("_", "").replace("-", "")


def _is_sensitive(key: Any) -> bool:
    """Whether ``key`` names a credential (a key of a map, or the name of a header)."""
    normalized = _normalized(key)
    return any(part in normalized for part in _SENSITIVE_PARTS) or SECRET_KEY_PATTERN.search(normalized) is not None


def _holds_credential(value: Any) -> bool:
    """A flag (``includeSecrets: true``, ``hasApiKey: false``, ``hasCredential: true``) or an empty value says
    nothing secret."""
    return not (value is None or isinstance(value, bool))


# Keys that carry the secret of a name/value pair: an API key auth ({"type": "ApiKey", "name": ..., "value": ...}),
# a header whose name is a credential ({"name": "Authorization", "value": "Bearer ..."}), or any header of a Courier
# endpoint ({"name": "X-Hook-Key", "valueTemplate": ...}).
_PAIR_VALUE_KEYS = ("value", "valueTemplate")

# A secret and the field path it is sealed for, as the seal request of Core Hub carries it ({"field": ..., "value": ...}).
_SEALED_FIELD_KEYS = frozenset({"field", "value"})


def _is_courier_header(value: dict) -> bool:
    """A header of a Courier endpoint: its value is a credential whatever the header's name (``X-Hook-Key``,
    ``X-Signature``, ``Cookie``), as the export seals every one of them; the name stays readable."""
    return "name" in value and "valueTemplate" in value


def _is_secret_pair(value: dict) -> bool:
    return (str(value.get("type", "")).lower() == "apikey" or _is_sensitive(value.get("name", ""))
            or set(value) == _SEALED_FIELD_KEYS or _is_courier_header(value))


def url_carries_credential(url: Any) -> bool:
    """Whether a URL carries a credential that shows: a user part (``https://user:pass@host``, and a user alone too,
    ``https://TOKEN@host``, as services take a token there) or a query string (``?token=...``, ``?code=...``,
    ``?sig=...``). One in its path (Slack, Teams) cannot be told apart: the export counts these (see
    ``export_secrets``), and the log hides them and every path as well (:func:`redact`)."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parts = urlsplit(url.strip())
        return bool(parts.username or parts.password or parts.query)
    except ValueError:  # not a URL (an invalid port, a bad IPv6 host): nothing to tell
        return False


def _redact_url(url: str) -> str:
    """``url`` with its user part, its path and its query string hidden (see :func:`url_carries_credential`)."""
    try:
        parts = urlsplit(url)
        has_user = bool(parts.username or parts.password)
    except ValueError:  # not a URL: nothing to keep readable
        return REDACTED
    netloc = parts.netloc
    if has_user:
        netloc = f"{REDACTED}@{netloc.rpartition('@')[2]}"
    path = f"/{REDACTED}" if _has_path(parts.path) else parts.path
    return urlunsplit((parts.scheme, netloc, path, REDACTED if parts.query else "", parts.fragment))


def _has_path(path: str) -> bool:
    """Whether a URL's ``path`` says more than its root, and so may hold a credential (Slack, Teams, Discord)."""
    return bool(path.strip("/"))


def _url_to_hide(url: str) -> bool:
    """Whether the log hides part of ``url``: a credential that shows, or a path that may be one."""
    return url_carries_credential(url) or _has_path(urlsplit(url).path)


_OPENING_BRACKETS = {")": "(", "]": "["}


def _closes_own_bracket(head: str) -> bool:
    """Whether the last character of ``head``, a closing bracket, closes one opened in it (an IPv6 host)."""
    opening = _OPENING_BRACKETS.get(head[-1])
    return opening is not None and head.count(opening) >= head.count(head[-1])


def _without_trailing_punctuation(url: str) -> str:
    """``url`` as quoted in a text, without the punctuation after it (a full stop, a bracket it closes)."""
    end = len(url)
    while end and url[end - 1] in _TRAILING_PUNCTUATION and not _closes_own_bracket(url[:end]):
        end -= 1
    return url[:end]


def urls_in_text(text: Any) -> List[str]:
    """The URLs ``text`` quotes (an error message of Core Hub's HTTP client: ``[url=https://..., ...]``)."""
    if not isinstance(text, str):
        return []
    return [_without_trailing_punctuation(match.group(0)) for match in _URL_IN_TEXT.finditer(text)]


def _redact_urls_in_text(text: str) -> str:
    """``text`` with the user part, the path and the query string of every URL it quotes hidden."""

    def redacted(match: "re.Match[str]") -> str:
        quoted = match.group(0)
        url = _without_trailing_punctuation(quoted)
        tail = quoted[len(url):]
        try:
            urlsplit(url)
        except ValueError:  # not a URL after all: nothing of it to keep readable, as for a webhook's URL
            return REDACTED + tail
        # one with nothing to hide is left as it is quoted (urlunsplit would rewrite it: an empty query dropped)
        return (_redact_url(url) if _url_to_hide(url) else url) + tail

    return _URL_IN_TEXT.sub(redacted, text)


def _redact_entry(key: Any, item: Any, secret_pair: bool = False) -> Any:
    """``item``, the value of ``key`` (of a map, or of the list under ``key``), redacted."""
    if not _holds_credential(item):
        return item
    normalized = _normalized(key)
    if any(part in normalized for part in _SENSITIVE_PARTS) or (secret_pair and key in _PAIR_VALUE_KEYS):
        return REDACTED
    if isinstance(item, dict):
        if normalized in _HEADER_MAP_KEYS:
            return {name: REDACTED if _holds_credential(value) else value for name, value in item.items()}
        return redact(item)
    if isinstance(item, (list, tuple)):
        # each value of the list is the key's, as the export seals it
        return [_redact_entry(key, element) for element in item]
    if normalized in _URL_KEYS and isinstance(item, str):
        return _redact_url(item)
    if normalized in _TEXT_WITH_URL_KEYS and isinstance(item, str):
        return _redact_urls_in_text(item)
    return REDACTED if SECRET_KEY_PATTERN.search(normalized) else item


def redact(value: Any) -> Any:
    """A copy of ``value`` (dicts and lists, at any depth) with every credential hidden."""
    if isinstance(value, dict):
        secret_pair = _is_secret_pair(value)
        return {key: _redact_entry(key, item, secret_pair) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value
