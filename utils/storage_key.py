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

"""Where the Automator finds the CoreHub storage key, which seals and opens the ``enc:v1:`` secrets of an export.

1. a key given for one job (typed in the web UI, sent in a request body, named by the headless importer's
   ``--storage-key-env``): whoever gives it has it, and gives it for this job (:func:`given_storage_key`);
2. the key configured on the Automator: the ``GLUESYNC_STORAGE_KEY`` environment variable, else the ``storageKey``
   of CoreHub's ``bootstrap-core-hub.json`` (the file ``GLUESYNC_BOOTSTRAP_FILE`` names, else
   ``$DATA_DIR/bootstrap-core-hub.json``, else ``/opt/gluesync/data/bootstrap-core-hub.json``)
   (:func:`configured_storage_key`).

Only a key given for the job seals or opens anything here, never the configured one on its own: an export seals with the
key given for it, else asks CoreHub to (see ``export_secrets``); an import opens with the key given for it, else passes
the values to CoreHub (see ``import_secrets``), whatever the session. The web login takes any CoreHub, so the
configured key would otherwise open secrets for a caller who sends them to a host of their choice, and seal chosen
texts for one who wants to guess it. The headless importer, which the holder of the key runs, is the one place that
reads the configured key: it gives it for its own job.

The whitespace around a key, wherever it comes from, is not part of it: a key pasted with a space or a line break
would otherwise seal values that open nowhere. The whitespace is ASCII whitespace only (:data:`KEY_WHITESPACE`:
spaces, tabs, line breaks, vertical tabs and form feeds), what a pasted or written key realistically carries, and a
set named character by character, as the defaults of the two languages differ beyond it (Python's ``str.strip()``
strips U+0085 and Kotlin's ``trim()`` does not; both strip a no-break space, U+2000 to U+200A, U+3000 and U+001C to
U+001F, which are part of a key here). A CoreHub with the metadata export strips the same six characters before it
derives the key of that export (``trim { it in " \t\n\r\u000B\u000C" }``, not ``trim()``), so a key written with such
whitespace around it in CoreHub's ``bootstrap-core-hub.json`` still matches the same key typed without it (and the
other way round); any other character, a no-break space included, is part of the key on both sides. Both test
suites pin it on the same value: the Automator's opens ``COREHUB_VECTOR`` with keys padded by those six characters,
and refused with a no-break space or another space around it, and CoreHub's ``MetadataSecretsTest`` opens that vector
through ``MetadataSecrets`` the same way. A key that is blank without it is no key.

The key is a secret: it is never logged, written to a file or put in a URL, and :class:`StorageKey` never shows it.
"""

import json
import logging
import os
from typing import Optional, Union

logger = logging.getLogger(__name__)

STORAGE_KEY_ENV = "GLUESYNC_STORAGE_KEY"
BOOTSTRAP_FILE_ENV = "GLUESYNC_BOOTSTRAP_FILE"
DATA_DIR_ENV = "DATA_DIR"
BOOTSTRAP_FILE_NAME = "bootstrap-core-hub.json"
DEFAULT_DATA_DIR = "/opt/gluesync/data"
# The field of bootstrap-core-hub.json that holds the key.
STORAGE_KEY_FIELD = "storageKey"
# What a CoreHub that was never given a key of its own uses: it is public, so what it seals anyone can open.
DEFAULT_STORAGE_KEY = "gluesync-storage-key"
# Where an explicit key came from, in place of the key itself.
EXPLICIT_SOURCE = "the key given for this job"
# The whitespace around a key that is not part of it (see the module); CoreHub strips the same.
KEY_WHITESPACE = " \t\n\r\x0b\x0c"


def strip_key(text: str) -> str:
    """``text`` without the whitespace around it that is not part of a key (:data:`KEY_WHITESPACE`)."""
    return text.strip(KEY_WHITESPACE)


class StorageKey:
    """A CoreHub storage key, without the whitespace around it, and where it was found. Its text never shows in a
    repr, a log or an error."""

    __slots__ = ("_value", "source")

    def __init__(self, value: str, source: str):
        self._value = strip_key(value)
        self.source = source

    @property
    def value(self) -> str:
        return self._value

    @property
    def is_default(self) -> bool:
        """Whether this is CoreHub's public default key."""
        return self._value == DEFAULT_STORAGE_KEY

    def __repr__(self) -> str:
        return f"StorageKey(source={self.source!r}, default={self.is_default})"

    __str__ = __repr__


def bootstrap_file_path() -> str:
    """The ``bootstrap-core-hub.json`` to read the key from: ``GLUESYNC_BOOTSTRAP_FILE``, else under ``DATA_DIR``."""
    explicit = os.getenv(BOOTSTRAP_FILE_ENV, "").strip()
    if explicit:
        return explicit
    data_dir = os.getenv(DATA_DIR_ENV, "").strip() or DEFAULT_DATA_DIR
    return os.path.join(data_dir, BOOTSTRAP_FILE_NAME)


def _key_of_bootstrap_file(path: str) -> Optional[str]:
    """The ``storageKey`` of the bootstrap file at ``path``; None when it is missing, unreadable or has none."""
    if not os.path.isfile(path):
        logger.debug("No CoreHub bootstrap file at %s: no storage key from it", path)
        return None
    try:
        with open(path, "r", encoding="utf-8") as bootstrap_file:
            content = json.load(bootstrap_file)
    except (OSError, ValueError) as error:
        # The error names the file and the problem, never what the file holds.
        logger.debug("Cannot read the storage key of %s: %s", path, type(error).__name__)
        return None
    key = content.get(STORAGE_KEY_FIELD) if isinstance(content, dict) else None
    if not isinstance(key, str) or not strip_key(key):
        logger.debug("%s has no %s", path, STORAGE_KEY_FIELD)
        return None
    return strip_key(key)


def configured_storage_key() -> Optional[StorageKey]:
    """The key configured on the Automator: ``GLUESYNC_STORAGE_KEY``, else the bootstrap file's; None without one.
    Only the headless importer reads it, and gives it for its job (see the module)."""
    from_env = strip_key(os.getenv(STORAGE_KEY_ENV, ""))
    if from_env:
        return StorageKey(from_env, STORAGE_KEY_ENV)
    path = bootstrap_file_path()
    from_file = _key_of_bootstrap_file(path)
    return StorageKey(from_file, path) if from_file else None


def given_storage_key(given: Union[str, StorageKey, None]) -> Optional[StorageKey]:
    """A key given for one job as a :class:`StorageKey` (its source named when it has none), without the whitespace
    around it; None for no key, or a blank one."""
    key = given if isinstance(given, StorageKey) else StorageKey(given or "", EXPLICIT_SOURCE)
    return key if key.value else None
