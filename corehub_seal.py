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

"""CoreHub as the sealer and opener of the ``enc:v1:`` secrets, for an export or an import given no storage key (the
key configured on the Automator never seals an export: see ``export_secrets``).

A CoreHub with the metadata export (one that has ``POST /metadata/secrets/seal``; which Gluesync release ships it is
not decided, so no version is named) seals secrets for a SUPER_ADMIN and opens the sealed values it receives on the
agent credentials, specific configuration, SMTP and OIDC PUTs. Whatever the user's role, it also reads its placeholder
``<hidden>`` in an agent's credentials and specific configuration as "keep the secret stored here" (see
``import_secrets``): a seal route that answers, even 403, tells it is one. What it does is asked once per CoreHub
and token, with an empty seal request, which derives no key.

Each seal call draws a new salt unless it names one (``salt``, standard Base64 of 16 bytes): the calls of one export
name the salt of its first answer, so that the whole export has one salt (an import derives at most
``utils.sealed_secrets.MAX_DERIVATIONS`` keys).
"""

import hashlib
import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

import commons
from courier_support import status_of
from utils.sealed_secrets import is_sealed, salt_of

logger = logging.getLogger(__name__)

SEAL_PATH = "/metadata/secrets/seal"
# CoreHub seals at most this many values in one call.
MAX_VALUES_PER_CALL = 10_000

# What the probe finds out.
SEALS = "seals"  # CoreHub seals for this user, and opens what it receives
NOT_SUPER_ADMIN = "not-super-admin"  # CoreHub seals, but only for a SUPER_ADMIN
UNSUPPORTED = "unsupported"  # a CoreHub without the metadata export (an older one)
UNREACHABLE = "unreachable"  # no definite answer: CoreHub could not be reached, or answered with an error

# What an older CoreHub (404, 405) or a user who is not a SUPER_ADMIN (403) gets: expected, not a failure to log.
_PROBE_ANSWERS = (403, 404, 405)

FetchFn = Callable[..., Any]

# (CoreHub base URL, digest of the token, request function) -> what the probe found. Only a definite answer is kept:
# a CoreHub that could not be asked is asked again next time. The request function keeps each test's fake CoreHub
# apart, as commons._COREHUB_VERSION_BY_URL does; the token is kept as a digest, never as itself.
_SEAL_SUPPORT_BY_HUB: Dict[Tuple[str, str, Any], str] = {}


class SealError(RuntimeError):
    """CoreHub did not seal the secrets it was given. The message never holds a secret, nor CoreHub's answer."""


def reset_seal_support_cache() -> None:
    """Forget what the CoreHubs answered so far (tests, or a CoreHub upgraded during a run)."""
    _SEAL_SUPPORT_BY_HUB.clear()


def _is_html_page(answer: Any) -> bool:
    """Whether an answer is the UI's HTML page: an older CoreHub sends unknown paths to its UI."""
    text = answer.decode("utf-8", "replace") if isinstance(answer, bytes) else str(answer)
    return text.lstrip()[:200].lower().startswith(("<!doctype html", "<html"))


def _probe(token: str, fetch: FetchFn) -> Tuple[str, bool]:
    """What CoreHub answers to an empty seal request, and whether that answer is definite."""
    try:
        answer = fetch(SEAL_PATH, method="POST", token=token, body={"values": []},
                       expected_error_statuses=_PROBE_ANSWERS)
    except Exception as error:  # pylint: disable=broad-except
        status = status_of(error)
        if status == 403:
            return NOT_SUPER_ADMIN, True
        if status in (404, 405):
            return UNSUPPORTED, True
        logger.warning("Could not ask Core Hub whether it seals secrets (%s): taken as no", _failure(status))
        return UNREACHABLE, False
    if isinstance(answer, dict) and isinstance(answer.get("values"), list):
        return SEALS, True
    if isinstance(answer, (str, bytes)) and _is_html_page(answer):
        return UNSUPPORTED, True
    logger.warning("Core Hub answered the seal probe with something unexpected: taken as no seal")
    return UNREACHABLE, False


def seal_support(token: str, fetch: Optional[FetchFn] = None) -> str:
    """Whether the CoreHub in use seals and opens secrets for ``token``: SEALS, NOT_SUPER_ADMIN, UNSUPPORTED, or
    UNREACHABLE when it gave no definite answer (asked again next time)."""
    fetch = fetch or commons.fetch_core_hub
    base_url = getattr(commons.active_core_hub_client(), "base_url", commons.CORE_HUB_URL)
    key = (str(base_url), hashlib.sha256(str(token or "").encode("utf-8")).hexdigest(), fetch)
    if key in _SEAL_SUPPORT_BY_HUB:
        return _SEAL_SUPPORT_BY_HUB[key]
    support, definite = _probe(token, fetch)
    logger.info("Core Hub seal support (POST %s): %s", SEAL_PATH, support)
    if definite:
        _SEAL_SUPPORT_BY_HUB[key] = support
    return support


def _failure(status: Optional[int]) -> str:
    return f"Core Hub answered {status}" if status is not None else "Core Hub could not be reached"


def _sealed_value(item: Any, field: str) -> str:
    value = item.get("value") if isinstance(item, dict) else None
    if not is_sealed(value) or item.get("field") != field:
        raise SealError(f"Core Hub did not answer a sealed value for {field}")
    return value


def _seal_call(pairs: List[Tuple[str, str]], token: str, fetch: FetchFn,
               salt: Optional[str] = None) -> Tuple[List[str], bool]:
    body: Dict[str, Any] = {"values": [{"field": field, "value": text} for field, text in pairs]}
    if salt:
        body["salt"] = salt
    try:
        answer = fetch(SEAL_PATH, method="POST", token=token, body=body)
    except Exception as error:  # pylint: disable=broad-except
        # Not CoreHub's text: an answer to a malformed request could quote the request, secrets included.
        raise SealError(_failure(status_of(error))) from None
    values = answer.get("values") if isinstance(answer, dict) else None
    if not isinstance(values, list) or len(values) != len(pairs):
        raise SealError("Core Hub did not answer with the sealed values")
    sealed = [_sealed_value(item, field) for item, (field, _) in zip(values, pairs)]
    return sealed, answer.get("defaultStorageKey") is True


def seal(pairs: List[Tuple[str, str]], token: str, fetch: Optional[FetchFn] = None,
         salt: Optional[str] = None) -> Tuple[List[str], bool]:
    """Each ``(field, clear text)`` of ``pairs`` sealed by CoreHub, in order, and whether CoreHub sealed them with
    its public default storage key. One call (one key derivation on CoreHub) for every 10 000 values, each naming
    ``salt`` (the salt of the export's first sealed value), else the one CoreHub drew for the first call.

    Raises SealError when CoreHub does not seal them all.
    """
    fetch = fetch or commons.fetch_core_hub
    sealed: List[str] = []
    default_key = False
    for start in range(0, len(pairs), MAX_VALUES_PER_CALL):
        values, uses_default_key = _seal_call(pairs[start:start + MAX_VALUES_PER_CALL], token, fetch, salt)
        salt = salt or salt_of(values[0])
        sealed.extend(values)
        default_key = default_key or uses_default_key
    return sealed, default_key
