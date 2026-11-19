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

"""How an export writes the secrets it holds: masked, or sealed (``enc:v1:``) so they open only on a CoreHub with the
same storage key. Never in clear text.

One :class:`SecretWriter` per export. Without "Include secrets" every secret is masked. With it:

1. CoreHub seals them when it can (2.3.2 and later, for a SUPER_ADMIN): its own storage key is by definition the one
   its import opens them with;
2. else the Automator seals them itself, with the storage key it was given (see ``utils.storage_key``), and so it does
   when a seal call to a CoreHub that seals fails (for that call and the rest of the export);
3. else they are masked, and the export says why.

Sealed with a key given for the export, which may not be CoreHub's, the export says that its values open only with
exactly that key. Never a word about the key itself: no fingerprint, no comparison with the configured key.

A secret CoreHub did not show (``<hidden>``, a masked Courier header: it shows them to a SUPER_ADMIN only) cannot be
sealed by anyone: it is masked, and an export "with secrets" says how many were.

The secrets of one file are taken while the file is built and written in one go when it is complete
(:class:`SecretBatch`): CoreHub seals a whole file with one call, as each call costs a key derivation. Every call of
one export after the first names the salt of the first answer, so that the export has one salt, as one the Automator
seals itself: an import derives at most ``utils.sealed_secrets.MAX_DERIVATIONS`` keys.
"""

import copy
import logging
from typing import Any, Dict, List, Optional, Tuple

import corehub_seal
from courier_support import MASKED_HEADER_VALUE
from utils import sealed_secrets
from utils.sealed_secrets import COREHUB_HIDDEN_SECRET, MASKED_SECRET, Sealer, is_masked, is_sealed, write_secrets
from utils.storage_key import StorageKey, given_storage_key, resolve_storage_key

logger = logging.getLogger(__name__)

# The field path a secret is sealed with, wherever the file holds it.
SMTP_PASSWORD_FIELD = "smtp.password"
COURIER_HEADER_FIELD = "courier.endpoint.headers.{index}.valueTemplate"
# The client secret of the OIDC configuration of a full CoreHub backup. CoreHub 2.3.2+ opens it on PUT /oidc/configuration.
OIDC_CLIENT_SECRET_FIELD = "oidc.clientSecret"

# The note an archive carries when its secrets are not all sealed, or sealed with the public default key.
WARNINGS_FILE_NAME = "secrets-warnings.txt"

# How a writer writes a secret.
MASK = "mask"
LOCAL = "local"
REMOTE = "remote"

DEFAULT_KEY_WARNING = (
    "The secrets are sealed with the default Core Hub storage key, which is public: anyone who has this export can "
    "open them. Keep the export as safe as the secrets themselves."
)
# What an export sealed with a key given for it says: that key may not be the one of any Core Hub.
GIVEN_KEY_NOTE = (
    "The secrets are sealed with the storage key given for this export: they open only with exactly that key. A Core "
    "Hub opens them only if that is its storage key; else give that same key with the import."
)
_HOW_TO_SEAL = (
    "To export them sealed, give the Automator the Core Hub storage key (GLUESYNC_STORAGE_KEY, or the "
    "bootstrap-core-hub.json of Core Hub), or export from a Core Hub 2.3.2 or later signed in as a SUPER_ADMIN."
)
# A user who is not a SUPER_ADMIN is not shown the secrets: no storage key helps.
_HOW_TO_SEAL_AS_SUPER_ADMIN = "To export them, export signed in as a SUPER_ADMIN."

# One item of a batch: the field path, the clear text, and what to write when it is masked.
_Item = Tuple[str, str, str]


class _Pending:
    """Where a secret taken by a batch is written once the batch is resolved."""

    __slots__ = ("index",)

    def __init__(self, index: int):
        self.index = index


class SecretWriter:
    """Writes the secrets of one export: masked, sealed here, or sealed by CoreHub. Collects what the export should
    say about them in ``warnings`` (each one is logged once too)."""

    def __init__(self, mode: str, *, storage_key: Optional[StorageKey] = None, token: Optional[str] = None,
                 fetch: Any = None, warnings: Optional[List[str]] = None, key_given: bool = False):
        self.mode = mode
        self._warnings: List[str] = []
        # How many secrets CoreHub did not show, so that nobody could seal them (an export "with secrets" only).
        self._withheld = 0
        # The key the Automator seals with (sealing remotely: when a seal call fails), and whether it was given for
        # this export rather than configured on the Automator.
        self._storage_key = storage_key
        self._key_given = key_given
        self._sealer: Optional[Sealer] = None
        self._token = token
        self._fetch = fetch
        # The salt CoreHub drew for the first seal call of this export: every later call names it.
        self._salt: Optional[str] = None
        for message in warnings or ():
            self.warn(message)

    @classmethod
    def masking(cls, warnings: Optional[List[str]] = None) -> "SecretWriter":
        return cls(MASK, warnings=warnings)

    @classmethod
    def sealing_locally(cls, storage_key: StorageKey, given: bool = False) -> "SecretWriter":
        """Sealed here with ``storage_key``, ``given`` for this export (else configured on the Automator)."""
        return cls(LOCAL, storage_key=storage_key, key_given=given, warnings=_local_warnings(storage_key, given))

    @classmethod
    def sealing_on_corehub(cls, token: str, fetch: Any = None, fallback: Optional[StorageKey] = None,
                           given: bool = False) -> "SecretWriter":
        """Sealed by CoreHub; when a seal call fails, sealed here with ``fallback`` (``given`` for this export, else
        configured on the Automator), or masked without one."""
        return cls(REMOTE, token=token, fetch=fetch, storage_key=fallback, key_given=given)

    @property
    def warnings(self) -> List[str]:
        """What the export should say about its secrets: the warnings, then how many CoreHub did not show."""
        return self._warnings + ([withheld_warning(self._withheld)] if self._withheld else [])

    def warn(self, message: str) -> None:
        if message not in self._warnings:
            self._warnings.append(message)
            logger.warning(message)

    def batch(self) -> "SecretBatch":
        return SecretBatch(self)

    def write_all(self, items: List[_Item]) -> List[str]:
        """What is written for each ``(field, clear text, mask)`` of ``items``, in order."""
        self._note_withheld(items)
        written: List[Optional[str]] = [self._written_unsealed(text, mask) for _, text, mask in items]
        to_seal = [index for index, value in enumerate(written) if value is None]
        if to_seal:
            sealed = self._seal([(items[index][0], items[index][1]) for index in to_seal])
            for index, value in zip(to_seal, sealed):
                written[index] = value if value is not None else items[index][2]
        return [value if value is not None else MASKED_SECRET for value in written]

    def _note_withheld(self, items: List[_Item]) -> None:
        """Count the secrets of ``items`` CoreHub did not show, when the export was asked to include them."""
        if self.mode == MASK:
            return
        withheld = sum(1 for _, text, _ in items if _is_withheld(text))
        if withheld:
            self._withheld += withheld
            logger.warning("Core Hub did not show %d secret(s) of this export: masked", withheld)

    def _written_unsealed(self, text: str, mask: str) -> Optional[str]:
        """What is written for ``text`` without sealing it: None when it is a clear secret to seal."""
        if self.mode == MASK or _is_withheld(text):
            return mask
        if is_sealed(text):
            return text
        return None

    def _seal(self, pairs: List[Tuple[str, str]]) -> List[Optional[str]]:
        if self.mode == LOCAL:
            return self._seal_locally(pairs)
        return self._seal_on_corehub(pairs)

    def _seal_locally(self, pairs: List[Tuple[str, str]]) -> List[Optional[str]]:
        if self._sealer is None:
            self._sealer = Sealer(self._storage_key.value)
        return [self._sealer.seal(text, field) for field, text in pairs]

    def _seal_on_corehub(self, pairs: List[Tuple[str, str]]) -> List[Optional[str]]:
        try:
            sealed, default_key = corehub_seal.seal(pairs, self._token, fetch=self._fetch, salt=self._salt)
        except corehub_seal.SealError as error:
            return self._after_failed_seal(pairs, error)
        if default_key:
            self.warn(DEFAULT_KEY_WARNING)
        if self._salt is None and sealed:
            self._salt = sealed_secrets.salt_of(sealed[0])
        return list(sealed)

    def _after_failed_seal(self, pairs: List[Tuple[str, str]], error: Exception) -> List[Optional[str]]:
        """What is written for ``pairs`` CoreHub did not seal: sealed here with the key the Automator has, and so is
        the rest of the export; masked without one. The warning says which (never where the key is)."""
        failed = f"Core Hub did not seal {len(pairs)} secret(s)"
        if self._storage_key is None:
            self.warn(f"{failed}, which are masked instead: {error}. Export again to have them sealed.")
            return [None] * len(pairs)
        whose = "given for this export" if self._key_given else "configured on the Automator"
        self.warn(f"{failed}: {error}. The Automator sealed them, and the rest of this export, with the storage key "
                  f"{whose} instead.")
        self.mode = LOCAL
        for message in _local_warnings(self._storage_key, self._key_given):
            self.warn(message)
        return self._seal_locally(pairs)


def _local_warnings(storage_key: StorageKey, given: bool) -> List[str]:
    """What an export sealed here with ``storage_key`` (``given`` for it, else configured on the Automator) says."""
    return ([DEFAULT_KEY_WARNING] if storage_key.is_default else []) + ([GIVEN_KEY_NOTE] if given else [])


class SecretBatch:
    """The secrets of one file: taken while the file is built, written in one go by :meth:`resolve`."""

    def __init__(self, writer: SecretWriter):
        self._writer = writer
        self._items: List[_Item] = []

    def take(self, field: str, text: str, mask: str = MASKED_SECRET) -> Any:
        """A stand-in for ``text``, the secret held at ``field``; ``mask`` is written when it is not sealed."""
        self._items.append((field, text, mask))
        return _Pending(len(self._items) - 1)

    def resolve(self, node: Any) -> Any:
        """A copy of ``node`` with every stand-in replaced by what is written for its secret."""
        values = self._writer.write_all(self._items) if self._items else []
        return _substitute(node, values)


def _is_withheld(text: str) -> bool:
    """Whether CoreHub sent a placeholder in place of a secret: ``<hidden>``, or a run of asterisks."""
    return text == COREHUB_HIDDEN_SECRET or is_masked(text)


def withheld_warning(count: int) -> str:
    """What an export "with secrets" says about the secrets CoreHub did not show."""
    return (f"Core Hub did not show {count} secret(s) to this user (it shows them to a SUPER_ADMIN only): they are "
            f"masked, not exported, and nothing could seal them. {_HOW_TO_SEAL_AS_SUPER_ADMIN}")


def _substitute(node: Any, values: List[str]) -> Any:
    if isinstance(node, _Pending):
        return values[node.index]
    if isinstance(node, dict):
        return {key: _substitute(value, values) for key, value in node.items()}
    if isinstance(node, list):
        return [_substitute(value, values) for value in node]
    return node


def _dicts(items: Any) -> List[Dict[str, Any]]:
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _take_header_values(endpoint: Dict[str, Any], batch: SecretBatch) -> None:
    headers = endpoint.get("headers")
    for index, header in enumerate(headers if isinstance(headers, list) else []):
        value = header.get("valueTemplate") if isinstance(header, dict) else None
        if isinstance(value, str) and value:
            # CoreHub keeps the stored value of a header sent back masked: the Courier mask, not the export's. One
            # CoreHub already masked is taken too: the batch counts it as not shown.
            header["valueTemplate"] = batch.take(COURIER_HEADER_FIELD.format(index=index), value, MASKED_HEADER_VALUE)


def write_courier_block(block: Dict[str, Any], batch: SecretBatch) -> Dict[str, Any]:
    """A copy of the ``courier`` block of an agent with its outbound header values taken by ``batch``."""
    written = copy.deepcopy(block)
    for collection in _dicts(written.get("collections")):
        for endpoint in _dicts(collection.get("endpoints")):
            _take_header_values(endpoint, batch)
    return written


def write_agent_entry(entry: Dict[str, Any], batch: SecretBatch) -> Dict[str, Any]:
    """A copy of an agent entry of ``agents-config.yaml`` with every secret taken by ``batch``: CoreHub's rule for
    the connection secrets (paths relative to the entry), and the outbound header values of its Courier block."""
    written = write_secrets(entry, batch.take)
    if isinstance(entry.get("courier"), dict):
        written["courier"] = write_courier_block(entry["courier"], batch)
    return written


def write_smtp_password(config: Dict[str, Any], batch: SecretBatch) -> Dict[str, Any]:
    """A copy of the SMTP settings with the password taken by ``batch``; CoreHub's ``<hidden>`` is masked."""
    written = dict(config)
    password = written.get("password")
    if isinstance(password, str) and password:
        written["password"] = batch.take(SMTP_PASSWORD_FIELD, password)
    return written


def write_oidc_client_secret(config: Dict[str, Any], batch: SecretBatch) -> Dict[str, Any]:
    """A copy of the OIDC configuration with its client secret taken by ``batch``; masked, it is written blank, which
    CoreHub reads as "keep the client secret you have". The blank secret of an enabled configuration is one CoreHub
    did not show (it needs one), so the batch counts it as such."""
    written = dict(config)
    secret = written.get("clientSecret")
    if isinstance(secret, str) and (secret or written.get("enabled") is True):
        written["clientSecret"] = batch.take(OIDC_CLIENT_SECRET_FIELD, secret or COREHUB_HIDDEN_SECRET, "")
    return written


_WHY_CORE_HUB_DID_NOT_SEAL = {
    corehub_seal.NOT_SUPER_ADMIN: "Core Hub shows and seals secrets only for a SUPER_ADMIN",
    corehub_seal.UNREACHABLE: ("Core Hub could not be asked whether it seals secrets (it could not be reached, or "
                               "answered with an error: see the log)"),
}


def not_sealed_warning(support: str, storage_key: Optional[StorageKey]) -> str:
    """Why an export with "Include secrets" masks them, and what to do about it."""
    reasons = [_WHY_CORE_HUB_DID_NOT_SEAL.get(support, "this Core Hub cannot seal secrets (it needs Gluesync 2.3.2 "
                                                       "or later)")]
    if storage_key is None:
        reasons.append("the Automator has no storage key")
    else:
        reasons.append("this build of the Automator cannot seal secrets itself (the 'cryptography' package is missing)")
    if support == corehub_seal.NOT_SUPER_ADMIN:
        how = _HOW_TO_SEAL_AS_SUPER_ADMIN
    elif support == corehub_seal.UNREACHABLE:
        how = f"Export again. {_HOW_TO_SEAL}"
    else:
        how = _HOW_TO_SEAL
    return f"Secrets were masked, not exported: {' and '.join(reasons)}. {how}"


def secret_writer_for_export(token: str, include_secrets: bool, storage_key: Optional[str] = None,
                             fetch: Any = None) -> SecretWriter:
    """The writer of one export. ``storage_key`` is a key given for this export: it comes before the configured one,
    to seal when CoreHub cannot, or when one of its seal calls fails. For a user who is not a SUPER_ADMIN, CoreHub does
    not show most secrets: the writer says how many."""
    if not include_secrets:
        return SecretWriter.masking()
    support = corehub_seal.seal_support(token, fetch=fetch)
    given = given_storage_key(storage_key)
    key = resolve_storage_key(given)
    usable = key if key is not None and sealed_secrets.crypto_available() else None
    if support == corehub_seal.SEALS:
        return SecretWriter.sealing_on_corehub(token, fetch, fallback=usable, given=given is not None)
    if usable is not None:
        logger.info("Sealing the secrets of this export with the storage key from %s", usable.source)
        return SecretWriter.sealing_locally(usable, given=given is not None)
    return SecretWriter.masking([not_sealed_warning(support, key)])


def warnings_note(warnings: List[str]) -> str:
    """The text of the note an archive carries about its secrets."""
    lines = ["# Read before restoring the secrets of this archive:", ""]
    lines.extend(f"- {message}" for message in warnings)
    return "\n".join(lines) + "\n"


def warnings_comment(warnings: List[str]) -> str:
    """The same warnings as YAML comment lines, for an export that is a single YAML file."""
    return "".join(f"# WARNING: {message}\n" for message in warnings)
