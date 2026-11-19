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
   ``--storage-key-env``): whoever gives it has it, and gives it for this job, so it comes first;
2. the key configured on the Automator: the ``GLUESYNC_STORAGE_KEY`` environment variable, else the ``storageKey``
   of CoreHub's ``bootstrap-core-hub.json`` (the file ``GLUESYNC_BOOTSTRAP_FILE`` names, else
   ``$DATA_DIR/bootstrap-core-hub.json``, else ``/opt/gluesync/data/bootstrap-core-hub.json``).

An export seals with the first of them (sealing reveals nothing). An import opens only with the key given for the
job (see ``import_secrets``): the configured key never opens a sealed value in the web UI or the API, whatever the
session; the headless importer, which the holder of the key runs, resolves it itself and gives it for its job.

The whitespace around a key, wherever it comes from, is not part of it: a key pasted with a space or a line break
would otherwise seal values that open nowhere. A key that is blank without it is no key.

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


class StorageKey:
    """A CoreHub storage key, without the whitespace around it, and where it was found. Its text never shows in a
    repr, a log or an error."""

    __slots__ = ("_value", "source")

    def __init__(self, value: str, source: str):
        self._value = value.strip()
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
    if not isinstance(key, str) or not key.strip():
        logger.debug("%s has no %s", path, STORAGE_KEY_FIELD)
        return None
    return key.strip()


def configured_storage_key() -> Optional[StorageKey]:
    """The key configured on the Automator: ``GLUESYNC_STORAGE_KEY``, else the bootstrap file's; None without one."""
    from_env = os.getenv(STORAGE_KEY_ENV, "").strip()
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


def resolve_storage_key(given: Union[str, StorageKey, None] = None) -> Optional[StorageKey]:
    """The key to seal with: the one given for this job, else the configured one (see the module), or None."""
    return given_storage_key(given) or configured_storage_key()
