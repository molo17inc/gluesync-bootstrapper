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

"""Sealed secrets: the ``enc:v1:`` values a metadata export writes in place of a secret.

The scheme is CoreHub's (``MetadataSecretBox``), so a value sealed here opens there and the other way round:
AES-256-GCM with a key derived by PBKDF2-HMAC-SHA256 from the CoreHub storage key and a random salt the value
carries, ``enc:v1:<iterations>:<salt>:<iv>:<ciphertext>`` in standard Base64. Each value is bound to the field it
was written in (``hostCredentials.password``): a value moved to another field, edited, or sealed with another
storage key does not open.

The storage key is the one in CoreHub's ``bootstrap-core-hub.json``. Without it the Automator cannot seal or open
anything itself and asks CoreHub instead.
"""

import base64
import binascii
import hashlib
import os
import re
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

PREFIX = "enc:v1:"

# OWASP's 2023 recommendation for PBKDF2-HMAC-SHA256, as CoreHub.
DEFAULT_ITERATIONS = 600_000
MIN_ITERATIONS = 100_000
# A value names its own iteration count: the cap keeps one import from holding a CPU for minutes.
MAX_ITERATIONS = 2_000_000
# And its own salt: an Opener derives at most this many keys, so one crafted backup cannot make it derive without end
# (16 at MAX_ITERATIONS is seconds of CPU, not minutes). An honest backup has one salt: an export seals every value
# with one salt, the Automator's Sealer as CoreHub, whose seal calls of one export all name the salt of the first
# answer (see export_secrets). CoreHub caps the salts of one request at 16 as well.
MAX_DERIVATIONS = 16

_SEPARATOR = ":"
_SEALED_PARTS = 4
_KEY_BYTES = 32
_TAG_BYTES = 16
_SALT_BYTES = 16
_IV_BYTES = 12
_ASSOCIATED_DATA_PREFIX = "gluesync-metadata-export:v1:"

# What an export writes in place of a secret it leaves out, exactly these seven asterisks: CoreHub's metadata export
# writes the same (AgentsConfigYaml.MASKED_SECRET), and it is the only mask any Automator release ever wrote for a
# secret of an agent or for the SMTP password (``git log -S'"*******"' main``: every mask literal of its history is this
# one; the Courier header mask, ``courier_support.MASKED_HEADER_VALUE``, is CoreHub's own and read apart). So the import
# accepts exactly this one as a mask, no other run of asterisks: ``****`` is a value someone typed, a password like any
# other, as CoreHub reads it (``isExportMask``).
MASKED_SECRET = "*******"

# What CoreHub answers in place of a secret it does not reveal. In a request it reads it as "keep the secret stored
# here" only where one is stored (2.3.3.0 refuses it where none is, an older one may store it as the secret): the
# import never sends it.
COREHUB_HIDDEN_SECRET = "<hidden>"

# The maps of an agent's entry that hold secrets: the start of a secret's field path.
HOST_CREDENTIALS = "hostCredentials"
CUSTOM_CREDENTIALS = "customHostCredentials"
SPECIFIC_CONFIGURATION = "specificConfiguration"

# The connection fields that hold a secret.
SECRET_HOST_CREDENTIALS = ("password", "trustStorePassword", "keyStorePassword", "certificatePassword", "connectionString")

# A key of an untyped map (custom credentials, specific configuration) that names a secret.
SECRET_KEY_PATTERN = re.compile(
    r"pass(word)?|secret|token|private_?key|credential|api_?key|access_?key|account_?key|connection_?string",
    re.IGNORECASE,
)


class SealedSecretError(ValueError):
    """A sealed secret that does not open: another storage key, an edited value, or not a sealed value at all."""


class CryptoUnavailableError(RuntimeError):
    """This build of the Automator has no AES-GCM: it cannot seal or open secrets itself."""


def is_sealed(value: Any) -> bool:
    """Whether ``value`` is a sealed secret rather than a clear one."""
    return isinstance(value, str) and value.startswith(PREFIX)


def is_masked(value: Any) -> bool:
    """Whether ``value`` is the mask an export writes for a secret it left out: exactly :data:`MASKED_SECRET`."""
    return value == MASKED_SECRET


def crypto_available() -> bool:
    """Whether this build can seal and open secrets itself (the ``cryptography`` package is there)."""
    try:
        _aesgcm()
    except CryptoUnavailableError:
        return False
    return True


def _aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # pylint: disable=import-outside-toplevel
    except ImportError as error:
        raise CryptoUnavailableError(
            "This build of the Automator cannot seal or open secrets itself (the 'cryptography' package is missing)"
        ) from error
    return AESGCM


def _associated_data(field: str) -> bytes:
    return (_ASSOCIATED_DATA_PREFIX + field).encode("utf-8")


def _derive_key(storage_key: str, salt: bytes, rounds: int) -> bytes:
    if not storage_key:
        raise ValueError("The storage key is empty: there is nothing to derive the secrets key from")
    return hashlib.pbkdf2_hmac("sha256", storage_key.encode("utf-8"), salt, rounds, _KEY_BYTES)


class Sealer:
    """Seals the secrets of one export: one salt, one key derivation, a fresh IV for every value."""

    def __init__(self, storage_key: str, iterations: int = DEFAULT_ITERATIONS):
        self._cipher = _aesgcm()
        salt = os.urandom(_SALT_BYTES)
        self._key = self._cipher(_derive_key(storage_key, salt, iterations))
        self._prefix = f"{PREFIX}{iterations}{_SEPARATOR}{base64.b64encode(salt).decode('ascii')}{_SEPARATOR}"

    def seal(self, plain_text: str, field: str) -> str:
        """``plain_text``, the secret held at ``field``, as the value written in its place."""
        initialization_vector = os.urandom(_IV_BYTES)
        ciphertext = self._key.encrypt(initialization_vector, plain_text.encode("utf-8"), _associated_data(field))
        return (
            f"{self._prefix}{base64.b64encode(initialization_vector).decode('ascii')}"
            f"{_SEPARATOR}{base64.b64encode(ciphertext).decode('ascii')}"
        )


class Opener:
    """Opens the values of one import, deriving the key once for every salt it meets, for at most
    ``MAX_DERIVATIONS`` salts: a value with yet another one does not open."""

    def __init__(self, storage_key: str):
        self._cipher = _aesgcm()
        if not storage_key:
            raise ValueError("The storage key is empty: there is nothing to derive the secrets key from")
        self._storage_key = storage_key
        self._keys: Dict[Tuple[int, str], Any] = {}

    def open(self, sealed: str, field: str) -> str:
        """The secret ``sealed`` holds, given the ``field`` it was found in; raises SealedSecretError otherwise."""
        parts = sealed[len(PREFIX):].split(_SEPARATOR) if is_sealed(sealed) else None
        if parts is None or len(parts) != _SEALED_PARTS:
            raise SealedSecretError(f"The value of {field} is not a sealed secret")
        iterations_text, salt_text, initialization_vector_text, ciphertext_text = parts
        rounds = int(iterations_text) if re.fullmatch(r"[0-9]{1,9}", iterations_text) else None
        if rounds is None or not MIN_ITERATIONS <= rounds <= MAX_ITERATIONS:
            raise SealedSecretError(
                f"The sealed secret of {field} names unsupported key derivation iterations: {iterations_text}"
            )
        salt = _decode(salt_text, field)
        initialization_vector = _decode(initialization_vector_text, field)
        ciphertext = _decode(ciphertext_text, field)
        if len(salt) != _SALT_BYTES or len(initialization_vector) != _IV_BYTES or len(ciphertext) < _TAG_BYTES:
            raise SealedSecretError(f"The sealed secret of {field} is truncated or was not sealed by this scheme")
        key = self._key_for(rounds, salt_text, salt, field)
        try:
            plain = key.decrypt(initialization_vector, ciphertext, _associated_data(field))
        except Exception as error:  # cryptography raises InvalidTag, which has no common base with ValueError
            raise SealedSecretError(
                f"The secret of {field} does not open: the export was made by a CoreHub with another storage key, "
                "or the value was modified or moved from another field"
            ) from error
        try:
            return plain.decode("utf-8")
        except UnicodeDecodeError as error:
            raise SealedSecretError(f"The secret of {field} is not text") from error

    def _key_for(self, rounds: int, salt_text: str, salt: bytes, field: str) -> Any:
        """The cipher of the key derived for ``(rounds, salt)``: derived once, and no more than MAX_DERIVATIONS."""
        cache_key = (rounds, salt_text)
        if cache_key in self._keys:
            return self._keys[cache_key]
        if len(self._keys) >= MAX_DERIVATIONS:
            raise SealedSecretError(
                f"The sealed secret of {field} was not opened: the backup has too many differently salted values "
                f"(more than {MAX_DERIVATIONS} key derivations)"
            )
        key = self._keys[cache_key] = self._cipher(_derive_key(self._storage_key, salt, rounds))
        return key


def salt_of(sealed: Any) -> Optional[str]:
    """The salt of a sealed value as it is written (standard Base64 of 16 bytes); None when it has no valid one."""
    if not is_sealed(sealed):
        return None
    parts = sealed[len(PREFIX):].split(_SEPARATOR)
    if len(parts) != _SEALED_PARTS:
        return None
    try:
        salt = base64.b64decode(parts[1], validate=True)
    except (binascii.Error, ValueError):
        return None
    return parts[1] if len(salt) == _SALT_BYTES else None


def _decode(text: str, field: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as error:
        raise SealedSecretError(f"The sealed secret of {field} is not valid Base64") from error


# --- What is a secret, and where -------------------------------------------------------------------------------


def py_str(value: Any) -> str:
    """The text a secret is sealed from, as CoreHub writes it: Python's ``str()`` of the value."""
    return value if isinstance(value, str) else str(value)


def is_secret_host_credential(key: str, value: Any) -> bool:
    """Whether ``value``, under ``key`` of an agent's host credentials, is a secret worth writing."""
    return key in SECRET_HOST_CREDENTIALS and bool(value)


def is_secret_value(key: str, value: Any) -> bool:
    """Whether ``value``, under ``key`` of an untyped map, is a secret: a non-empty text or a number under a key that
    names one, or CoreHub's placeholder for a hidden value. Never a flag (``usePasswordFile: true``)."""
    if isinstance(value, str):
        return value == COREHUB_HIDDEN_SECRET or (value != "" and SECRET_KEY_PATTERN.search(key) is not None)
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return SECRET_KEY_PATTERN.search(str(key)) is not None
    return False


SecretTransform = Callable[[str, str], Any]


def write_secrets(entry: Dict[str, Any], transform: SecretTransform) -> Dict[str, Any]:
    """A copy of an agent's entry of ``agents-config.yaml`` with every secret replaced by ``transform(field, text)``.

    The secrets are the ones CoreHub's export writes: the secret host credentials, and every value of the custom
    credentials and of the specific configuration whose key names a secret, nested maps and lists included.
    """
    written = dict(entry)
    host_credentials = entry.get(HOST_CREDENTIALS)
    if isinstance(host_credentials, dict):
        written[HOST_CREDENTIALS] = {
            key: transform(f"{HOST_CREDENTIALS}.{key}", py_str(value))
            if is_secret_host_credential(key, value)
            else value
            for key, value in host_credentials.items()
        }
    for section in (CUSTOM_CREDENTIALS, SPECIFIC_CONFIGURATION):
        if isinstance(entry.get(section), dict):
            written[section] = _write_map(entry[section], section, transform)
    return written


def _write_map(values: Dict[str, Any], path: str, transform: SecretTransform) -> Dict[str, Any]:
    return {key: _write_value(str(key), value, f"{path}.{key}", transform) for key, value in values.items()}


def _write_value(key: str, value: Any, path: str, transform: SecretTransform) -> Any:
    if isinstance(value, dict):
        return _write_map(value, path, transform)
    if isinstance(value, list):
        return [_write_value(key, item, f"{path}.{index}", transform) for index, item in enumerate(value)]
    if is_secret_value(key, value):
        return transform(path, py_str(value))
    return value


Location = Tuple[Any, Any]


def sealed_values(node: Any, path: str) -> Iterator[Tuple[str, Location, str]]:
    """Every sealed value under ``node``: its field path, where it sits (its container and key) and the value.

    The location is kept apart from the path because a key may hold a dot itself (``sasl.jaas.config``).
    """
    if isinstance(node, dict):
        items = list(node.items())
    elif isinstance(node, list):
        items = list(enumerate(node))
    else:
        return
    for key, value in items:
        field = f"{path}.{key}"
        if is_sealed(value):
            yield field, (node, key), value
        else:
            yield from sealed_values(value, field)


def open_sealed(node: Any, path: str, opener: Optional[Opener]) -> List[str]:
    """Opens in place the sealed values under ``node`` (found at ``path``) that ``opener`` can open.

    Returns the field paths it left sealed (no opener, or sealed with another storage key). It checks that what an
    export sealed opens back with a key; the import settles each value itself (``import_secrets.SealedImport``: opened,
    passed on to CoreHub, or not exported).
    """
    unopened: List[str] = []
    for field, (container, key), sealed in list(sealed_values(node, path)):
        if opener is None:
            unopened.append(field)
            continue
        try:
            container[key] = opener.open(sealed, field)
        except SealedSecretError:
            unopened.append(field)
    return unopened
