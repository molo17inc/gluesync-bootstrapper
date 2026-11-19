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
same storage key. Never in clear text, with one exception: the webhooks (``webhooks.yaml`` of a full CoreHub backup,
and the answer of ``GET /api/export/webhooks``; see below).

One :class:`SecretWriter` per export. Without "Include secrets" every secret is masked (the OIDC client secret
blank, which CoreHub reads as "keep the one you have" while its OIDC is enabled). With it:

1. a storage key given for this export (typed in the Export card, ``storage_key`` or ``storageKey`` in the body of a
   POST export route): the Automator seals them itself, with that key, and CoreHub is not asked to seal. Once it has
   sealed a value, the export says that its values open only with exactly that key (and, when the key typed is the
   public default one, that anyone can open them); an export that sealed nothing says nothing of the key. Never a word
   about the key itself: no fingerprint, no comparison with any other key;
2. else CoreHub seals them (a CoreHub that can seal secrets, the one with the metadata export, for a SUPER_ADMIN): its
   own storage key is by definition the one its import opens them with. When one of its seal calls fails, the values
   of that call and every secret after them in the export are masked, and the export says why;
3. else (a CoreHub without the metadata export, a user who is not a SUPER_ADMIN, a CoreHub that could not be asked)
   they are masked,
   and the export says why.

The key configured on the Automator (``GLUESYNC_STORAGE_KEY``, ``bootstrap-core-hub.json``: see ``utils.storage_key``)
never seals an export, as it never opens one in the web app (see ``import_secrets``). The web login takes any CoreHub:
a fake one that says it cannot seal would otherwise have the texts it serves as secrets sealed with that key (an oracle
to guess it offline) and learn from the warnings whether it is the public default; and a key typed to move pipelines
to another installation would lose, silently, to the key of the CoreHub that seals. Nor does a command-line tool seal
with a storage key: the headless importer only imports, ``ai_settings.py export --include-secrets`` seals with a
passphrase of its own, and ``courier_export.py --include-secrets`` prints the Courier header values to its operator as
CoreHub gives them (a tool apart from these exports). So nothing seals with the configured key.

A secret CoreHub did not show (``<hidden>``, a masked Courier header: it shows them to a SUPER_ADMIN only) cannot be
sealed by anyone: it is masked, and an export "with secrets" says how many were.

The secrets of one file are taken while the file is built and written in one go when it is complete
(:class:`SecretBatch`): CoreHub seals a whole file with one call, as each call costs a key derivation. Every call of
one export after the first names the salt of the first answer, so that the export has one salt, as one the Automator
seals itself: an import derives at most ``utils.sealed_secrets.MAX_DERIVATIONS`` keys.

The exception: the webhooks (``webhooks.yaml`` of a full CoreHub backup, and the JSON answer of
``GET /api/export/webhooks``) are written as CoreHub gives them, their signing secrets (``webhookSecret``), custom
header values (``Authorization: Bearer ...``) and URLs in clear, with or without "Include secrets". CoreHub's webhook
PUT neither opens a sealed value nor keeps the stored secret of one sent back masked (it saves the list as it receives
it), so a sealed or masked value would break the restore. Their delivery logs and dead letters go with them, as CoreHub
gives them: the error message of a delivery that failed can quote the URL CoreHub's HTTP client could not reach, an old
one too (a webhook deleted or changed since). Whenever they carry one (a signing secret, a custom header value, or a URL
with a user part or a query string, of a webhook or quoted by such an error message), the export says so
(:func:`webhooks_in_clear_warning`): the file, or what is kept of the answer, must be kept as a secret. A URL can be a
credential by its path alone (Slack, Teams, Discord): no warning can tell, so the webhooks are a secret in any case.
"""

import copy
import logging
from typing import Any, Dict, List, Optional, Tuple, Union

import corehub_seal
from courier_support import MASKED_HEADER_VALUE
from utils import sealed_secrets
from utils.redact import url_carries_credential, urls_in_text
from utils.sealed_secrets import COREHUB_HIDDEN_SECRET, MASKED_SECRET, Sealer, is_masked, is_sealed, write_secrets
from utils.storage_key import StorageKey, given_storage_key

logger = logging.getLogger(__name__)

# The field path a secret is sealed with, wherever the file holds it.
SMTP_PASSWORD_FIELD = "smtp.password"
COURIER_HEADER_FIELD = "courier.endpoint.headers.{index}.valueTemplate"
# The client secret of the OIDC configuration of a full CoreHub backup. A CoreHub with the metadata export opens it on
# PUT /oidc/configuration.
OIDC_CLIENT_SECRET_FIELD = "oidc.clientSecret"

# The note an archive carries when its secrets are not all sealed, sealed with the public default key, or (the
# webhooks of a full backup) in clear.
WARNINGS_FILE_NAME = "secrets-warnings.txt"
# The file of a full CoreHub backup that holds the webhooks, and the secrets of a webhook it holds in clear.
WEBHOOKS_FILE_NAME = "webhooks.yaml"
WEBHOOK_SECRET_KEY = "webhookSecret"
WEBHOOK_HEADERS_KEY = "customHeaders"
WEBHOOK_URL_KEY = "webhookUrl"
# The entries of a webhooks.yaml that hold webhook deliveries, and the field of a delivery that can quote a webhook's
# URL: Core Hub keeps there what its HTTP client said of a delivery that failed, the URL it could not reach included
# ("Request timeout has expired [url=https://.../in?token=..., request_timeout=30000 ms]").
WEBHOOK_DELIVERY_KEYS = ("delivery_logs", "dead_letters")
WEBHOOK_ERROR_KEY = "errorMessage"

# How a writer writes a secret.
MASK = "mask"
LOCAL = "local"
REMOTE = "remote"

# What an export says when the key that sealed it is the public default one: the key typed for the export, or the one
# of the CoreHub that sealed it (it says so in its answer). Never about a key configured on the Automator.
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
    "To export them sealed, give the Core Hub storage key with the export (the \"Core Hub storage key\" field of the "
    "Export card, storage_key in the body of a POST export route), or export from a Core Hub that can seal secrets "
    "(one with the metadata export) signed in as a SUPER_ADMIN. A key configured on the Automator never seals an "
    "export."
)
# A user who is not a SUPER_ADMIN is not shown the secrets: no storage key helps.
_HOW_TO_SEAL_AS_SUPER_ADMIN = "To export them, export signed in as a SUPER_ADMIN."
# A key was given for the export, but this build cannot seal with it. CoreHub is not asked instead: its values would
# open only with its own key, which may not be the one the user means.
CANNOT_SEAL_WITH_GIVEN_KEY = (
    "Secrets were masked, not exported: this build of the Automator cannot seal them with the storage key given for "
    "this export (the 'cryptography' package is missing), and Core Hub was not asked to seal them instead (they would "
    "open only with its own storage key). Export with a build that has it, or without a key from a Core Hub that can "
    "seal secrets (one with the metadata export) signed in as a SUPER_ADMIN."
)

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
                 fetch: Any = None, warnings: Optional[List[str]] = None):
        self.mode = mode
        self._warnings: List[str] = []
        # How many secrets CoreHub did not show, so that nobody could seal them (an export "with secrets" only).
        self._withheld = 0
        # The key given for this export, which the Automator seals with (sealing here only).
        self._storage_key = storage_key
        self._sealer: Optional[Sealer] = None
        self._token = token
        self._fetch = fetch
        # The salt CoreHub drew for the first seal call of this export: every later call names it.
        self._salt: Optional[str] = None
        # Why a seal call of this export failed, and how many secrets were masked since (that call's and the rest).
        self._seal_failure: Optional[str] = None
        self._unsealed = 0
        for message in warnings or ():
            self.warn(message)

    @classmethod
    def masking(cls, warnings: Optional[List[str]] = None) -> "SecretWriter":
        return cls(MASK, warnings=warnings)

    @classmethod
    def sealing_locally(cls, storage_key: StorageKey) -> "SecretWriter":
        """Sealed here with ``storage_key``, the key given for this export: CoreHub is not asked to seal. What the
        export then says about that key is said once a value is sealed with it, never for an export that sealed
        nothing."""
        return cls(LOCAL, storage_key=storage_key)

    @classmethod
    def sealing_on_corehub(cls, token: str, fetch: Any = None) -> "SecretWriter":
        """Sealed by CoreHub; when a seal call fails, its values and the rest of the export are masked."""
        return cls(REMOTE, token=token, fetch=fetch)

    @property
    def warnings(self) -> List[str]:
        """What the export should say about its secrets: the warnings, then how many were masked after a seal call
        failed, then how many CoreHub did not show."""
        failed = [failed_seal_warning(self._unsealed, self._seal_failure)] if self._seal_failure is not None else []
        return self._warnings + failed + ([withheld_warning(self._withheld)] if self._withheld else [])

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
        withheld = sum(1 for _, text, mask in items if _is_withheld(text, mask))
        if withheld:
            self._withheld += withheld
            logger.warning("Core Hub did not show %d secret(s) of this export: masked", withheld)

    def _written_unsealed(self, text: str, mask: str) -> Optional[str]:
        """What is written for ``text`` without sealing it: None when it is a clear secret to seal."""
        if self.mode == MASK or _is_withheld(text, mask):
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
        sealed: List[Optional[str]] = [self._sealer.seal(text, field) for field, text in pairs]
        if sealed:
            for message in _given_key_warnings(self._storage_key):
                self.warn(message)
        return sealed

    def _seal_on_corehub(self, pairs: List[Tuple[str, str]]) -> List[Optional[str]]:
        if self._seal_failure is None:
            try:
                sealed, default_key = corehub_seal.seal(pairs, self._token, fetch=self._fetch, salt=self._salt)
            except corehub_seal.SealError as error:
                self._seal_failure = str(error)
                logger.warning("Core Hub did not seal %d secret(s) of this export (%s): they and the rest of its "
                               "secrets are masked", len(pairs), error)
            else:
                if default_key:
                    self.warn(DEFAULT_KEY_WARNING)
                if self._salt is None and sealed:
                    self._salt = sealed_secrets.salt_of(sealed[0])
                return list(sealed)
        # A seal call of this export failed: masked, never sealed with any other key (see the module).
        self._unsealed += len(pairs)
        return [None] * len(pairs)


def _given_key_warnings(storage_key: StorageKey) -> List[str]:
    """What an export that sealed a value here with ``storage_key``, the key given for it, says: that its values open
    only with that key, and whether that key (the user typed it) is the public default one."""
    return ([DEFAULT_KEY_WARNING] if storage_key.is_default else []) + [GIVEN_KEY_NOTE]


def failed_seal_warning(count: int, error: str) -> str:
    """What an export says when one of its seal calls failed: ``count`` secrets (that call's, and every one after it)
    are masked. ``error`` is a ``corehub_seal.SealError`` text, which quotes neither a secret nor CoreHub's answer."""
    return (f"Core Hub did not seal {count} secret(s) of this export, which are masked instead: a seal call failed "
            f"({error}), and no secret after it was sent to be sealed. Export again to have them sealed.")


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


def _is_withheld(text: str, mask: str) -> bool:
    """Whether CoreHub sent a placeholder in place of a secret: exactly ``<hidden>``, the export's mask (``*******``),
    or the mask written for this secret when it is CoreHub's own (the Courier header mask, ``********``). Any other run
    of asterisks is a value someone stored, written like any other (see ``utils.sealed_secrets.MASKED_SECRET``)."""
    return text == COREHUB_HIDDEN_SECRET or is_masked(text) or (bool(mask) and text == mask)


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


# Why an export given no storage key masks its secrets: CoreHub did not seal them, and nothing else does.
NO_KEY_GIVEN = "no storage key was given for this export"


def not_sealed_warning(support: str) -> str:
    """Why an export with "Include secrets" and no storage key given for it masks them, and what to do about it."""
    reason = _WHY_CORE_HUB_DID_NOT_SEAL.get(support, "this Core Hub cannot seal secrets (it has no metadata export)")
    if support == corehub_seal.NOT_SUPER_ADMIN:
        how = _HOW_TO_SEAL_AS_SUPER_ADMIN
    elif support == corehub_seal.UNREACHABLE:
        how = f"Export again. {_HOW_TO_SEAL}"
    else:
        how = _HOW_TO_SEAL
    return f"Secrets were masked, not exported: {reason}, and {NO_KEY_GIVEN}. {how}"


def secret_writer_for_export(token: str, include_secrets: bool, storage_key: Union[str, StorageKey, None] = None,
                             fetch: Any = None) -> SecretWriter:
    """The writer of one export. ``storage_key`` is a key given for this export (typed in the Export card, sent in the
    body of a POST export route): the Automator seals with it, and CoreHub is not asked to seal. Without one CoreHub
    seals, else the secrets are masked and the writer says why. The key configured on the Automator never seals (see
    the module), so this never looks it up. For a user who is not a SUPER_ADMIN, CoreHub does not show most secrets:
    the writer says how many."""
    if not include_secrets:
        return SecretWriter.masking()
    given = given_storage_key(storage_key)
    if given is not None:
        if not sealed_secrets.crypto_available():
            return SecretWriter.masking([CANNOT_SEAL_WITH_GIVEN_KEY])
        logger.info("Sealing the secrets of this export with the storage key given for it")
        return SecretWriter.sealing_locally(given)
    support = corehub_seal.seal_support(token, fetch=fetch)
    if support == corehub_seal.SEALS:
        return SecretWriter.sealing_on_corehub(token, fetch)
    return SecretWriter.masking([not_sealed_warning(support)])


def _webhook_list(config: Any) -> List[Dict[str, Any]]:
    """The webhooks of the ``webhooks`` entry of a ``webhooks.yaml``: CoreHub's list, which the export wraps as
    ``{"value": [...]}``; any other shape (a single webhook, the list under ``webhooks`` or ``items``) is read too,
    as the warning must not miss one."""
    if isinstance(config, dict) and set(config) == {"value"}:
        config = config["value"]
    if isinstance(config, dict):
        if WEBHOOK_SECRET_KEY in config or WEBHOOK_HEADERS_KEY in config or WEBHOOK_URL_KEY in config:
            return [config]
        config = config.get("webhooks", config.get("items"))
    return _dicts(config)


def webhook_secrets_in_clear(webhooks: Any) -> int:
    """How many secrets the ``webhooks`` entry of a ``webhooks.yaml`` holds in clear: every non-empty signing secret
    (``webhookSecret``) and custom header value of every webhook, and every URL with a user part (a password, or a
    user alone: ``https://TOKEN@host``) or a query string (``utils.redact.url_carries_credential``)."""
    count = 0
    for webhook in _webhook_list(webhooks):
        secret = webhook.get(WEBHOOK_SECRET_KEY)
        count += 1 if isinstance(secret, str) and secret.strip() else 0
        headers = webhook.get(WEBHOOK_HEADERS_KEY)
        values = headers.values() if isinstance(headers, dict) else ()
        count += sum(1 for value in values if isinstance(value, str) and value.strip())
        count += 1 if url_carries_credential(webhook.get(WEBHOOK_URL_KEY)) else 0
    return count


def _error_messages(node: Any, depth: int = 0) -> List[str]:
    """Every ``errorMessage`` text in the delivery logs or dead letters ``node`` (CoreHub's list, wrapped by the export
    as ``{"value": [...]}``, or any other nesting of maps and lists)."""
    if depth > 8:
        return []
    if isinstance(node, dict):
        found = [node[WEBHOOK_ERROR_KEY]] if isinstance(node.get(WEBHOOK_ERROR_KEY), str) else []
        return found + [text for key, value in node.items() if key != WEBHOOK_ERROR_KEY
                        for text in _error_messages(value, depth + 1)]
    if isinstance(node, list):
        return [text for item in node for text in _error_messages(item, depth + 1)]
    return []


def webhook_urls_quoted_in_clear(deliveries: Any, webhooks: Any = None) -> int:
    """How many distinct URLs carrying a credential the error messages of ``deliveries`` (the ``delivery_logs`` or
    ``dead_letters`` entries of a ``webhooks.yaml``) quote, as Core Hub's HTTP client reported a delivery that failed:
    a webhook deleted or changed since, within the retention of its logs, leaves its old URL there. A URL of one of
    ``webhooks`` (the ``webhooks`` entry) is not counted again."""
    listed = {str(webhook.get(WEBHOOK_URL_KEY)).strip() for webhook in _webhook_list(webhooks)}
    quoted = {url for text in _error_messages(deliveries) for url in urls_in_text(text)
              if url_carries_credential(url)}
    return len(quoted - listed)


def webhooks_file_secrets_in_clear(configs: Any) -> int:
    """How many secrets a ``webhooks.yaml`` (``configs``: the export's map of ``webhooks``, ``delivery_logs``,
    ``dead_letters``...) holds in clear: those of its webhooks (:func:`webhook_secrets_in_clear`) and the other URLs
    with a credential that its delivery logs and dead letters quote (:func:`webhook_urls_quoted_in_clear`)."""
    if not isinstance(configs, dict):
        return 0
    webhooks = configs.get("webhooks")
    deliveries = [configs.get(key) for key in WEBHOOK_DELIVERY_KEYS]
    return webhook_secrets_in_clear(webhooks) + webhook_urls_quoted_in_clear(deliveries, webhooks)


_WEBHOOK_SECRET_KINDS = ("signing secrets, custom header values such as an Authorization header, and URLs with a "
                         "user part or a query string, of the webhooks or quoted by the error messages of their "
                         "delivery logs and dead letters")
_WHY_WEBHOOKS_IN_CLEAR = ("Core Hub cannot restore them sealed or masked yet (its webhook settings neither open a "
                          "sealed value nor keep the stored secret of one sent back masked)")


def webhooks_in_clear_warning(count: int, in_backup: bool = True) -> str:
    """What an export says when the webhooks it holds carry ``count`` secrets in clear (see the module): in
    ``webhooks.yaml`` of a backup (``in_backup``), else in the JSON answer of ``GET /api/export/webhooks``."""
    if in_backup:
        return (f"{WEBHOOKS_FILE_NAME} carries {count} webhook secret(s) in clear ({_WEBHOOK_SECRET_KINDS}), with or "
                f"without \"Include secrets\": {_WHY_WEBHOOKS_IN_CLEAR}. Keep {WEBHOOKS_FILE_NAME}, and so this "
                "backup, as a secret.")
    return (f"These webhooks carry {count} secret(s) in clear ({_WEBHOOK_SECRET_KINDS}), as Core Hub gives them: "
            f"{_WHY_WEBHOOKS_IN_CLEAR}. Keep whatever is saved of this answer as a secret.")


def warnings_note(warnings: List[str]) -> str:
    """The text of the note an archive carries about its secrets."""
    lines = ["# Read before restoring the secrets of this archive:", ""]
    lines.extend(f"- {message}" for message in warnings)
    return "\n".join(lines) + "\n"


def warnings_comment(warnings: List[str]) -> str:
    """The same warnings as YAML comment lines, for an export that is a single YAML file."""
    return "".join(f"# WARNING: {message}\n" for message in warnings)
