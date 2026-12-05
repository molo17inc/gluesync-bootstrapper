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

import colorsys
import contextlib
import contextvars
import json
import os
import random
import re
import threading
import time
import traceback
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yaml
from typing import Callable, Dict, List, Optional, Tuple, Union, Any
from utils.log import get_logger, log_success, log_failure
from utils.chronos_client import ChronosClient, chronos_candidate_urls
from utils.core_hub_client import CoreHubClient
from utils.redact import redact
import zlib

CORE_HUB_URL = os.getenv('CORE_HUB_URL', 'https://localhost:1717')
ENABLE_SCHEDULING = os.getenv('ENABLE_SCHEDULING', 'true').lower() == 'true'
CHRONOS_URL = os.getenv('CHRONOS_URL', 'http://gluesync-chronos:1717')

# Chronos endpoint that answered last, keyed by (CoreHub URL, CHRONOS_URL): later entities reuse it
# instead of probing again.
_CHRONOS_BASE_URL_CACHE: Dict[Tuple[str, str], str] = {}

# Same key -> time.monotonic() when no candidate answered. While it is recent, later entities do not
# wait for the unreachable Chronos again.
_CHRONOS_UNREACHABLE_AT: Dict[Tuple[str, str], float] = {}
_CHRONOS_UNREACHABLE_TTL = 300  # seconds


def reset_chronos_endpoint_cache() -> None:
    """Forget the Chronos endpoint found and any remembered failure (used by tests)."""
    _CHRONOS_BASE_URL_CACHE.clear()
    _CHRONOS_UNREACHABLE_AT.clear()


def _chronos_candidate_urls() -> List[str]:
    """Where to look for Chronos, in order.

    CoreHub's /chronos route first: it is what the Automator and the Hub UI use, and the only
    one reachable when the import runs outside the Docker network (the Windows/macOS Automator,
    where the ``gluesync-chronos`` container name does not resolve). Then CHRONOS_URL, for
    setups with a Chronos container of its own that the Hub does not route to (the demo kits).
    """
    hub = getattr(core_hub_client, "base_url", None) or os.getenv('CORE_HUB_URL') or CORE_HUB_URL
    return chronos_candidate_urls(hub, os.getenv('CHRONOS_URL') or CHRONOS_URL)


def _connect_chronos(token, max_rounds: int = 30, retry_delay: int = 2) -> Optional[ChronosClient]:
    """A ChronosClient on the first candidate URL that answers, or None after max_rounds rounds."""
    urls = _chronos_candidate_urls()
    key = (urls[0], urls[-1])
    cached = _CHRONOS_BASE_URL_CACHE.get(key)
    if cached:
        return ChronosClient(base_url=cached, token=token)
    failed_at = _CHRONOS_UNREACHABLE_AT.get(key)
    if failed_at is not None:
        age = time.monotonic() - failed_at
        if age < _CHRONOS_UNREACHABLE_TTL:
            logger.info(f"Chronos was found unreachable {int(age)} seconds ago at {', '.join(urls)}: "
                        f"probing is skipped")
            return None
        _CHRONOS_UNREACHABLE_AT.pop(key, None)
    clients = [ChronosClient(base_url=url, token=token) for url in urls]
    for attempt in range(1, max_rounds + 1):
        for client in clients:
            if client.wait_for_chronos(max_retries=1):
                _CHRONOS_BASE_URL_CACHE[key] = client.base_url
                _CHRONOS_UNREACHABLE_AT.pop(key, None)
                return client
        if attempt < max_rounds:
            logger.info(f"Chronos not reachable at {', '.join(str(c.base_url) for c in clients)} "
                        f"(round {attempt}/{max_rounds}), retrying in {retry_delay} seconds...")
            time.sleep(retry_delay)
    _CHRONOS_UNREACHABLE_AT[key] = time.monotonic()
    logger.error(f"Chronos is not available at any of: {', '.join(str(c.base_url) for c in clients)}")
    return None

# Initialize the CoreHub client
core_hub_client = CoreHubClient(CORE_HUB_URL)

# Guards the global client together with the configuration it was built for (_COREHUB_CONFIG_KEY): a job that starts
# (core_hub_job) reads the two as one.
_core_hub_config_lock = threading.RLock()


def set_core_hub_client(client: CoreHubClient):
    """Replace the global CoreHub client instance."""
    global core_hub_client
    with _core_hub_config_lock:
        core_hub_client = client


# Last (base_url, use_ssl, skip_verify) applied by configure_core_hub; skip rebuild when unchanged.
_COREHUB_CONFIG_KEY: Optional[Tuple[str, Optional[bool], Optional[bool]]] = None


@dataclass
class _CoreHubJob:
    """The Core Hub of a job (see core_hub_job): the configuration it uses and its client for it, the base URL of the
    session that started it (``home``), that session's 401 re-login (for ``home`` only) and the token it gave."""
    key: Tuple[Optional[str], Optional[bool], Optional[bool]]
    home: Optional[str]
    refresh: Optional[Callable[[], Optional[str]]]
    client: Optional[CoreHubClient] = None
    refreshed_token: Optional[str] = None


_CORE_HUB_JOB: contextvars.ContextVar[Optional[_CoreHubJob]] = contextvars.ContextVar("core_hub_job", default=None)


@contextlib.contextmanager
def core_hub_job(base_url: Optional[str], *, use_ssl: Optional[bool] = None, skip_verify: Optional[bool] = None,
                 refresh: Optional[Callable[[], Optional[str]]] = None):
    """Pin the Core Hub of a session (``base_url`` with its options, and ``refresh``, its 401 re-login) for a job that
    runs in a worker thread.

    The client is a module global, which a login re-points (configure_core_hub). A job of the Automator (a restore,
    an import, a validation, a preview, an entity run, an export that runs in a worker thread) runs in a worker thread
    while the event loop keeps serving, logins included, and the login takes any Core Hub. Within this scope, and in the worker thread it awaits with
    ``run_in_threadpool`` (which runs in a copy of this context):

    - configure_core_hub of the pinned configuration gives the job's own client, whatever the global one is
      meanwhile, and the job never re-points the global client;
    - configure_core_hub of another configuration (the SSL options of an entity run) gives the job a client of its own
      for it; another base URL also drops the re-login, whose password never goes to a host other than the session's;
    - fetch_core_hub uses the job's client, and a 401 runs the job's re-login, for the job's token only.

    The token and the base URL the job's code passes come from the session it started with too:
    ``automator_app.state.AutomatorState.session_job`` pins them and enters this scope. Outside such a scope nothing
    changes. A scope within a scope keeps the outer pin.
    """
    if _CORE_HUB_JOB.get() is not None:
        yield
        return
    key = (base_url, use_ssl, skip_verify)
    with _core_hub_config_lock:
        # the global client, when it is the one of this configuration: the job shares its connections
        client = core_hub_client if _COREHUB_CONFIG_KEY == key else None
    reset = _CORE_HUB_JOB.set(_CoreHubJob(key, base_url, refresh, client))
    try:
        yield
    finally:
        _CORE_HUB_JOB.reset(reset)


def _job_client(job: _CoreHubJob) -> CoreHubClient:
    """The client of ``job``, built for its configuration the first time it is needed (never the global one's)."""
    if job.client is None:
        base_url, use_ssl, skip_verify = job.key
        if not base_url:
            return core_hub_client
        job.client = CoreHubClient(base_url, use_ssl=use_ssl, skip_verify=skip_verify)
    return job.client


def active_core_hub_client() -> CoreHubClient:
    """The client of the job in this context (see core_hub_job), else the global one."""
    job = _CORE_HUB_JOB.get()
    return _job_client(job) if job is not None else core_hub_client


def configure_core_hub(base_url: str, *, use_ssl: Optional[bool] = None, skip_verify: Optional[bool] = None) -> CoreHubClient:
    """
    Configure the CoreHub client with runtime options.

    Within a job (see core_hub_job) only the job's client is configured, never the global one.

    Args:
        base_url: CoreHub base URL, with or without scheme.
        use_ssl: Force SSL enable/disable. Uses environment default when None.
        skip_verify: Force TLS verification skip flag. Uses environment default when None.

    Returns:
        CoreHubClient: The configured client instance.
    """
    key = (base_url, use_ssl, skip_verify)
    job = _CORE_HUB_JOB.get()
    if job is None:
        return _configure_global_core_hub(key)
    if job.key != key:
        if base_url != job.home:
            # the session's password goes to the session's own Core Hub only
            job.refresh = None
        job.key, job.client, job.refreshed_token = key, None, None
    return _job_client(job)


def _configure_global_core_hub(key: Tuple[str, Optional[bool], Optional[bool]]) -> CoreHubClient:
    """configure_core_hub of the global client."""
    global _COREHUB_CONFIG_KEY

    base_url, use_ssl, skip_verify = key
    with _core_hub_config_lock:
        if (
            core_hub_client is not None
            and _COREHUB_CONFIG_KEY == key
            and getattr(core_hub_client, "base_url", None) is not None
        ):
            # Same Automator session / same Hub: avoid "Reconfiguring…" spam and token reset
            # on every /api/bulk/target-tables call.
            return core_hub_client

        logger.info("Reconfiguring CoreHub client: base_url=%s, use_ssl=%s, skip_verify=%s", base_url, use_ssl, skip_verify)
        os.environ['CORE_HUB_URL'] = base_url
        if use_ssl is not None:
            os.environ['SSL_ENABLED'] = 'true' if use_ssl else 'false'
        if skip_verify is not None:
            os.environ['SSL_SKIP_VERIFY'] = 'true' if skip_verify else 'false'

        client = CoreHubClient(base_url, use_ssl=use_ssl, skip_verify=skip_verify)
        set_core_hub_client(client)
        reset_refreshed_token()
        _COREHUB_CONFIG_KEY = key
    # Hub endpoint change invalidates any cached pipeline configs.
    reset_pipeline_config_cache()
    return client


def catalog_type_for_agent_tag(catalog: Dict[str, str], tag: Optional[str]) -> Optional[str]:
    """Resolve an agents.json ``internalName`` type for a Core Hub ``agentTag``.

    Exact match first. Otherwise the longest catalog key that equals the tag or is a
    hyphen-bounded prefix of it (so ``couchbase`` matches ``couchbase-dcp``, while
    ``redis`` does not steal ``redis-streams`` when that key is listed exactly).
    """
    if not tag or not catalog:
        return None
    t = str(tag).strip().lower()
    if not t:
        return None
    if t in catalog:
        return catalog[t]
    best_name = None
    best_len = -1
    for name in catalog:
        if not name:
            continue
        if (t == name or t.startswith(f"{name}-")) and len(name) > best_len:
            best_name = name
            best_len = len(name)
    return catalog.get(best_name) if best_name is not None else None


def coerce_document_key_config(doc_key_config: Any) -> Optional[Dict[str, Any]]:
    """Normalize YAML ``documentKey`` to the object form ``{keys, prefix, suffix, separator}``.

    Accepts the documented object shape and the string shorthand ``documentKey: id``
    (treated as ``keys: [id]``). Returns None when the value is empty/unusable.
    """
    if doc_key_config is None:
        return None
    if isinstance(doc_key_config, str):
        name = doc_key_config.strip()
        if not name:
            return None
        return {"keys": [name], "prefix": "", "suffix": "", "separator": "-"}
    if isinstance(doc_key_config, dict):
        return doc_key_config
    return None


# Schedules of the backup that could not be restored (scheduler not reachable, schedule refused). Filled by the
# create_*_schedules helpers, read and cleared by the import (take_schedule_failures) so that a lost schedule
# makes the import PARTIAL instead of FULL. Nothing is recorded when there are no schedules or scheduling is off.
SCHEDULE_FAILURES: list = []


def record_schedule_failure(message: str) -> None:
    SCHEDULE_FAILURES.append(message)


def take_schedule_failures() -> list:
    """The schedule failures recorded since the last call (and clear them)."""
    failures = list(SCHEDULE_FAILURES)
    SCHEDULE_FAILURES.clear()
    return failures


def set_scheduling_enabled(enabled: bool):
    """Toggle scheduling feature at runtime."""
    global ENABLE_SCHEDULING
    ENABLE_SCHEDULING = enabled
    os.environ['ENABLE_SCHEDULING'] = 'true' if enabled else 'false'
    logger.info("Scheduling feature set to %s", ENABLE_SCHEDULING)

logger = get_logger()

_ORACLE_AGENT_TAGS: Optional[set[str]] = None

# Agents that ship inside CoreHub and may be missing from agents.json (which CI regenerates from the
# backoffice catalog). Their category is what agents.json would carry in `type`, so the SQL/NoSQL
# inference of the bootstrapper, the export and the Automator does not fall back to "SQL" for them.
# The HTTP agent is object-store-like on both sides: as HTTP Target (Courier outbound) no CREATE TABLE
# and NoSqlEntity targets, as HTTP Source (Courier inbound) NoSqlEntity sources.
EMBEDDED_AGENT_CATEGORIES: dict[str, str] = {
    "courier-agent": "Object Store",
}


def embedded_agent_categories(normalize=None) -> dict[str, str]:
    """``EMBEDDED_AGENT_CATEGORIES`` with each category passed through ``normalize`` (identity by default)."""
    if normalize is None:
        return dict(EMBEDDED_AGENT_CATEGORIES)
    return {tag: normalize(category) for tag, category in EMBEDDED_AGENT_CATEGORIES.items()}


def sql_or_nosql(category: str) -> str:
    """Agent category (RDBMS, NoSQL, ...) collapsed to the SQL/NoSQL schema type."""
    return "SQL" if category.strip().upper() == "RDBMS" else "NoSQL"


def agent_types_by_tag(items: list) -> dict[str, str]:
    """SQL/NoSQL type of each agents.json ``data`` entry, keyed by lower-cased ``internalName``."""
    types: dict[str, str] = {}
    for entry in items:
        if not isinstance(entry, dict) or not entry.get("internalName") or not entry.get("type"):
            continue
        label = str(entry["type"]).strip()
        if label:
            types[str(entry["internalName"]).lower()] = sql_or_nosql(label)
    return types


def get_oracle_agent_tags() -> set[str]:
    """Return a cached set of agent tags that map to Oracle from agents.json."""

    global _ORACLE_AGENT_TAGS
    if _ORACLE_AGENT_TAGS is not None:
        return _ORACLE_AGENT_TAGS

    oracle_tags: set[str] = set()
    try:
        json_path = Path(__file__).resolve().parent / "agents.json"
        if not json_path.exists():
            _ORACLE_AGENT_TAGS = oracle_tags
            return oracle_tags

        with json_path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)

        items = raw.get("data") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            _ORACLE_AGENT_TAGS = oracle_tags
            return oracle_tags

        for entry in items:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("internalName") or "").strip().lower()
            database_name = str(entry.get("databaseName") or "").strip().lower()
            if not name:
                continue
            if "oracle" in name or "oracle" in database_name:
                oracle_tags.add(name)
    except Exception as exc:  # pylint: disable=broad-except
        logger.exception("Failed to load Oracle agent tags from agents.json: %s", exc)

    _ORACLE_AGENT_TAGS = oracle_tags
    return oracle_tags


def _log_request_mapping(title, mapping):
    logger.debug(title)
    for k, v in redact(mapping).items():
        logger.debug(f"  {k}: {v}")


def _log_request_body(body):
    logger.debug("\nRequest Body:")
    try:
        if isinstance(body, (bytes, bytearray)):
            logger.debug(f"<binary payload: {len(body)} bytes>")
        else:
            # Passwords, passphrases and tokens never reach the log, which demo kits ship to ELK at DEBUG.
            logger.debug(json.dumps(redact(body), indent=2) if isinstance(body, (dict, list)) else str(body))
    except Exception as e:
        logger.debug(f"<Unable to serialize request body: {e}>")


def _log_core_hub_request(method, path, body, params, headers):
    """Log the details of a CoreHub request before it is sent."""
    logger.debug(f"\n{'=' * 80}")
    logger.debug(f"[API REQUEST] {method.upper()} {path}")

    if params:
        _log_request_mapping("\nQuery Parameters:", params)

    if headers:
        _log_request_mapping("\nCustom Headers:", headers)

    if body is not None:
        _log_request_body(body)

    logger.debug("-" * 40)


def _log_core_hub_response(method, path, response, duration):
    """Log a CoreHub response (full JSON when possible, long strings trimmed)."""
    logger.debug(f"Request completed in {duration:.3f}s")
    logger.debug(f"[RESPONSE] {method.upper()} {path}")

    try:
        if isinstance(response, (dict, list)):
            response_text = json.dumps(redact(response), indent=2, ensure_ascii=False)
        else:
            response_text = str(response)
    except Exception as exc:  # pragma: no cover - defensive
        response_text = f"<unable to serialize response: {exc}>"

    max_preview_chars = 10000
    if len(response_text) > max_preview_chars:
        logger.debug(
            "Response (trimmed to %d of %d chars): %s…",
            max_preview_chars,
            len(response_text),
            response_text[:max_preview_chars],
        )
    else:
        logger.debug("Response: %s", response_text)

    logger.debug("=" * 80 + "\n")


def _has_error_response(error):
    return hasattr(error, 'response') and error.response is not None


def _log_error_response(is_expected, text):
    if is_expected:
        logger.info(f"Response: {text}")
    else:
        logger.error(f"Error response: {text}")


def _read_error_payload(error, is_expected):
    """Log and return the body of a failed CoreHub response (JSON when possible)."""
    if not _has_error_response(error):
        return None
    try:
        error_payload = error.response.json()
        _log_error_response(is_expected, json.dumps(redact(error_payload), indent=2))
    except Exception:
        error_payload = error.response.text
        _log_error_response(is_expected, error_payload)
    return error_payload


def _describe_core_hub_failure(error, method, path, expected_error_statuses):
    """Log a failed CoreHub request and return the message of the error to raise."""
    # Check if this is an expected error status (e.g. 404 during table existence checks)
    is_expected = False
    if expected_error_statuses and _has_error_response(error):
        is_expected = error.response.status_code in expected_error_statuses

    if is_expected:
        logger.info(f"API request returned expected status: {str(error)}")
    else:
        logger.error(f"API request failed: {str(error)}")

    error_payload = _read_error_payload(error, is_expected)
    logger.debug("=" * 80 + "\n")

    message = f"CoreHub request {method.upper()} {path} failed: {error}"
    if error_payload:
        if isinstance(error_payload, (dict, list)):
            message += f" | Response: {json.dumps(error_payload, ensure_ascii=False)}"
        else:
            message += f" | Response: {error_payload}"
    return message


SESSION_EXPIRED_HINT = (
    "Core Hub session expired (HTTP 401). "
    "Re-login and resume with onExisting=skip so already-imported entities are kept."
)

_token_refresh_fn: Optional[Callable[[], Optional[str]]] = None
_refreshed_token: Optional[str] = None
_token_refresh_lock = threading.Lock()
_token_refresh_cond = threading.Condition(_token_refresh_lock)
_token_refresh_in_progress = False


def register_token_refresh(fn: Optional[Callable[[], Optional[str]]]) -> None:
    """Install a one-shot re-login callback used when Core Hub returns HTTP 401 mid-run.

    ``fn`` returns a fresh bearer token or None. Pass None to clear. Resets any
    previously refreshed token so the next call uses the caller-supplied value.
    """
    global _token_refresh_fn, _refreshed_token
    with _token_refresh_lock:
        _token_refresh_fn = fn
        _refreshed_token = None


def clear_token_refresh() -> None:
    """Drop the mid-run 401 refresh callback and any cached refreshed token."""
    register_token_refresh(None)


def reset_refreshed_token() -> None:
    """Forget a mid-run refreshed bearer without dropping the refresh callback."""
    global _refreshed_token
    with _token_refresh_lock:
        _refreshed_token = None


def current_core_hub_token(fallback: Optional[str] = None) -> Optional[str]:
    """Bearer token to use: last successful mid-run refresh (of the job in this context, see core_hub_job), else
    ``fallback``."""
    job = _CORE_HUB_JOB.get()
    refreshed = job.refreshed_token if job is not None else _refreshed_token
    return refreshed if refreshed is not None else fallback


def _http_status_of(error) -> Optional[int]:
    response = getattr(error, "response", None)
    if response is not None:
        return getattr(response, "status_code", None)
    cause = getattr(error, "__cause__", None) or getattr(error, "__context__", None)
    if cause is not None and cause is not error:
        return _http_status_of(cause)
    return None


def _is_unauthorized(error) -> bool:
    if _http_status_of(error) == 401:
        return True
    text = str(error)
    return "401" in text and "unauthorized" in text.lower()


def _is_login_path(path: Optional[str]) -> bool:
    return str(path or "").rstrip("/").endswith("/authentication/login")


def _try_refresh_token() -> Optional[str]:
    """Single-flight re-login: waiters share the in-flight result (H7).

    The first waiter runs ``fn``; concurrent waiters block on the condition until
    that refresh finishes, then reuse ``_refreshed_token`` instead of logging in again.
    """
    global _refreshed_token, _token_refresh_in_progress
    job = _CORE_HUB_JOB.get()
    if job is not None:
        return _refresh_job_token(job)
    fn = _token_refresh_fn
    if fn is None:
        return None
    with _token_refresh_cond:
        if _token_refresh_in_progress:
            while _token_refresh_in_progress:
                _token_refresh_cond.wait(timeout=60)
            return _refreshed_token
        _token_refresh_in_progress = True
    # Call fn outside the lock so waiters can enter wait(); flag stays True.
    new_token: Optional[str] = None
    try:
        new_token = fn()
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("Core Hub token refresh after HTTP 401 failed: %s", type(exc).__name__)
        new_token = None
    with _token_refresh_cond:
        if new_token:
            _refreshed_token = new_token
            logger.warning(
                "Core Hub token refreshed after HTTP 401; retrying the failed request once"
            )
        _token_refresh_in_progress = False
        _token_refresh_cond.notify_all()
        return new_token if new_token else _refreshed_token


def _refresh_job_token(job: _CoreHubJob) -> Optional[str]:
    """The 401 re-login of a job (see core_hub_job): the one of the session that started it, through the job's own
    client, for the job only. A job runs in one thread, so there is nobody to share the re-login with."""
    if job.refresh is None:
        return None
    try:
        new_token = job.refresh()
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("Core Hub token refresh after HTTP 401 failed: %s", type(exc).__name__)
        new_token = None
    if new_token:
        job.refreshed_token = new_token
        logger.warning("Core Hub token refreshed after HTTP 401; retrying the failed request once")
    return new_token if new_token else job.refreshed_token


def make_password_login_refresh(
    *,
    username: str = "admin",
    passwords: Optional[List[Optional[str]]] = None,
    credentials_path: Optional[str] = None,
    extra_passwords: Optional[List[Optional[str]]] = None,
) -> Callable[[], Optional[str]]:
    """Build a refresh callback that POSTs /authentication/login with known admin passwords."""

    def refresh() -> Optional[str]:
        return _login_with_known_passwords(username, passwords, credentials_path, extra_passwords)

    return refresh


def _login_with_known_passwords(
    username: str,
    passwords: Optional[List[Optional[str]]],
    credentials_path: Optional[str],
    extra_passwords: Optional[List[Optional[str]]],
) -> Optional[str]:
    saved = load_admin_password(credentials_path) if credentials_path else None
    extras = list(extra_passwords or [])
    if passwords is not None:
        candidates = [p for p in passwords if p]
    else:
        candidates = login_password_candidates(
            saved,
            extras[0] if extras else None,
            extras[1] if len(extras) > 1 else None,
        )
    for password in candidates:
        token = _password_login_token(username, password)
        if token:
            return token
    return None


def _password_login_token(username: str, password: str) -> Optional[str]:
    try:
        response = fetch_core_hub(
            "/authentication/login",
            method="POST",
            body={"username": username, "password": password},
            _auth_retry=False,
        )
    except Exception:
        return None
    return response.get("apiToken") if isinstance(response, dict) else None


def fetch_core_hub(path, method='GET', token=None, body=None, params=None, headers=None,
                   expected_error_statuses=None, _auth_retry=True):
    # Log request details
    effective_token = current_core_hub_token(token)
    _log_core_hub_request(method, path, body, params, headers)

    try:
        # Make the request
        start_time = time.time()
        response = active_core_hub_client().request(
            path, method, effective_token, body, params, headers=headers,
            expected_error_statuses=expected_error_statuses,
        )
        duration = time.time() - start_time

        _log_core_hub_response(method, path, response, duration)

        return response

    except Exception as e:
        expect_401 = bool(expected_error_statuses and 401 in expected_error_statuses)
        if (
            _auth_retry
            and not expect_401
            and not _is_login_path(path)
            and _is_unauthorized(e)
        ):
            new_token = _try_refresh_token()
            if new_token:
                return fetch_core_hub(
                    path, method, new_token, body, params, headers,
                    expected_error_statuses, _auth_retry=False,
                )
            message = _describe_core_hub_failure(e, method, path, expected_error_statuses)
            raise RuntimeError(f"{SESSION_EXPIRED_HINT} ({message})") from e
        message = _describe_core_hub_failure(e, method, path, expected_error_statuses)
        raise RuntimeError(message) from e


ADMIN_CREDENTIALS_FILENAME = "admin_credentials.json"


def admin_credentials_path(token_file):
    """Where the admin credentials live: next to the saved token file."""
    return os.path.join(os.path.dirname(os.path.abspath(token_file)), ADMIN_CREDENTIALS_FILENAME)


def save_admin_credentials(path, password, username="admin"):
    """Write the admin credentials to ``path`` atomically with permissions 0600.

    The file is written under a private name in the same directory and renamed over ``path``, so a reader
    never sees a partial file and the password is never readable by anybody but its owner.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp_path = os.path.join(directory, f".{os.path.basename(path)}.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp_path, os.O_WRONLY + os.O_CREAT + os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"username": username, "password": password}, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def load_admin_password(path):
    """The admin password saved in ``path``, or None when the file is missing, unreadable or has none."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            password = json.load(f).get("password")
    except (OSError, ValueError, AttributeError):
        return None
    return password if isinstance(password, str) and password else None


ADMIN_PASSWORD_MIN_LENGTH = 12


def admin_password_problem(password, default_password=None):
    """Why ``password`` cannot be the admin password, or None when it can (never contains the password).

    The rules are the ones ``generate_random_password`` satisfies: at least 12 characters with a lowercase
    letter, an uppercase letter, a digit and a symbol. It must also differ from the password it replaces.
    """
    if len(password) < ADMIN_PASSWORD_MIN_LENGTH:
        return f"it must be at least {ADMIN_PASSWORD_MIN_LENGTH} characters long"
    classes = (
        ("a lowercase letter", any(c.islower() for c in password)),
        ("an uppercase letter", any(c.isupper() for c in password)),
        ("a digit", any(c.isdigit() for c in password)),
        ("a symbol", any(not c.isalnum() and not c.isspace() for c in password)),
    )
    missing = [name for name, present in classes if not present]
    if missing:
        return "it must contain " + ", ".join(missing)
    if default_password is not None and password == default_password:
        return "it must differ from DEFAULT_PASSWORD"
    return None


def login_password_candidates(saved_password, admin_password, default_password):
    """The admin passwords to try, in order: the saved one, ADMIN_PASSWORD, DEFAULT_PASSWORD; no duplicates."""
    candidates = []
    for password in (saved_password, admin_password, default_password):
        if password is None or (password == "" and password is not default_password):
            continue
        if password not in candidates:
            candidates.append(password)
    return candidates


def generate_short_guid():
    return str(uuid.uuid4()).split('-')[0]


# Short-lived cache of GET /pipelines/{id}/config (often multi-MB with entities+secrets).
# Discovery (list_target_tables → get_pipeline_agents) was re-downloading this on every call.
_PIPELINE_CONFIG_CACHE: Dict[Tuple[Any, ...], Tuple[float, Any]] = {}
_PIPELINE_CONFIG_CACHE_TTL_SEC = 30.0
_PIPELINE_CONFIG_CACHE_LOCK = threading.Lock()


def reset_pipeline_config_cache():
    """Drop cached pipeline configs (tests, Hub switch, or after a mutating import)."""
    with _PIPELINE_CONFIG_CACHE_LOCK:
        _PIPELINE_CONFIG_CACHE.clear()


def get_pipeline_config(token, pipeline_id, *, include_secrets: bool = True, use_cache: bool = True):
    """Fetch pipeline config; optionally reuse a short TTL cache for discovery-heavy paths."""
    base = getattr(active_core_hub_client(), "base_url", CORE_HUB_URL)
    cache_key = (base, str(pipeline_id), bool(include_secrets))
    now = time.monotonic()
    if use_cache:
        with _PIPELINE_CONFIG_CACHE_LOCK:
            hit = _PIPELINE_CONFIG_CACHE.get(cache_key)
            if hit is not None:
                stored_at, payload = hit
                if now - stored_at <= _PIPELINE_CONFIG_CACHE_TTL_SEC:
                    return payload
    params = {"include_secrets": "true" if include_secrets else "false"}
    payload = fetch_core_hub(f"/pipelines/{pipeline_id}/config", token=token, params=params)
    if use_cache:
        with _PIPELINE_CONFIG_CACHE_LOCK:
            _PIPELINE_CONFIG_CACHE[cache_key] = (now, payload)
    return payload


def get_pipeline_agents(token, pipeline_id):
    # Keep include_secrets=true for Core Hub <2.3 param compatibility; the short TTL cache
    # stops discovery from re-downloading the multi-MB config on every target-tables call.
    config = get_pipeline_config(token, pipeline_id)
    return config.get("agents", {}) if isinstance(config, dict) else {}


def get_agent_tables(token, pipeline_id, agent_id, schema_name):
    """Get list of tables from an agent for a specific schema."""
    params = {'schema': schema_name}
    response = fetch_core_hub(
        f"/pipelines/{pipeline_id}/agents/{agent_id}/discovery/tables",
        token=token,
        params=params
    )

    if isinstance(response, dict) and 'tables' in response:
        return response['tables']
    elif isinstance(response, list):
        return response
    else:
        print(f"Unexpected response format from get_agent_tables: {response}")
        return []


# (CoreHub base URL, request function) -> what its GET /version answered (None when unreadable). Read once
# per CoreHub and run: every caller passes the same fetch_core_hub in production, while each test's fake
# CoreHub is a request function of its own and so never sees another test's answer.
_COREHUB_VERSION_BY_URL: Dict[Any, Any] = {}

# The first release whose entity upsert takes the grouped column mapping matrix (lists of column ids).
GROUPED_MATRIX_MIN_COREHUB_VERSION = (2, 3)


def reset_corehub_version_cache():
    """Forget the CoreHub versions read so far (tests, or a CoreHub upgraded during a run)."""
    _COREHUB_VERSION_BY_URL.clear()


def corehub_version(token, fetch=None):
    """What ``GET /version`` of the CoreHub in use answers, read once per CoreHub and run.

    ``fetch`` is the request function to use (``fetch_core_hub`` of this module by default), so a
    caller keeps going through its own client. None when the version cannot be read.
    """
    fetch = fetch or fetch_core_hub
    key = (getattr(active_core_hub_client(), "base_url", CORE_HUB_URL), fetch)
    if key not in _COREHUB_VERSION_BY_URL:
        try:
            version = fetch("/version", token=token)
        except Exception as e:  # pylint: disable=broad-except
            version = None
            error = e
        else:
            error = None
        version = _version_or_override(version, error)
        logger.info(f"CoreHub version: {version!r}")
        _COREHUB_VERSION_BY_URL[key] = version
    return _COREHUB_VERSION_BY_URL[key]


def corehub_version_override():
    """The version to assume when ``GET /version`` is unreadable: ``--corehub-version``, else ``COREHUB_VERSION``."""
    try:
        from import_options import current
        explicit = current().corehub_version
    except ImportError:  # pragma: no cover
        explicit = None
    return explicit or os.getenv('COREHUB_VERSION') or None


def _version_or_override(version, error):
    """``version`` when readable, else the override, else a legacy marker (pre-2.3), with a clear warning.

    Unreadable ``GET /version`` without an explicit override must not assume Gluesync 2.3+
    (README requires Core Hub before 2.3 compatibility). Pass ``--corehub-version`` /
    ``COREHUB_VERSION`` when the hub is known to be current.
    """
    from utils.udf_signature import parse_corehub_version

    if version is not None and parse_corehub_version(version) is not None:
        return version
    reason = f"failed: {error}" if error is not None else f"answered {version!r}"
    override = corehub_version_override()
    if override:
        logger.warning(f"GET /version {reason}; using the configured CoreHub version {override!r} "
                       f"(--corehub-version / COREHUB_VERSION)")
        return override
    logger.warning(
        f"GET /version {reason}; ASSUMING A PRE-2.3 CORE HUB (legacy column mapping / key rules) "
        f"for compatibility. If the Core Hub is 2.3+, pass --corehub-version X.Y.Z or set COREHUB_VERSION."
    )
    return "2.2.0"


def corehub_takes_grouped_matrix(token, fetch=None):
    """Whether the CoreHub in use takes the grouped column mapping matrix of Gluesync 2.3.

    Older releases decode only the single pair ``sourceColumnId``/``targetColumnId``. A version that
    cannot be read is treated as pre-2.3 unless ``--corehub-version`` / ``COREHUB_VERSION`` says otherwise.
    """
    from utils.udf_signature import parse_corehub_version

    parsed = parse_corehub_version(corehub_version(token, fetch=fetch))
    return parsed is not None and parsed[:2] >= GROUPED_MATRIX_MIN_COREHUB_VERSION


def normalize_columns_payload(payload):
    """Discovery columns as ``{"columns": [...]}``: bare list, dict with ``columns``, or empty."""
    if payload is None:
        return {"columns": []}
    if isinstance(payload, list):
        return {"columns": payload}
    if isinstance(payload, dict):
        cols = payload.get("columns")
        if isinstance(cols, list):
            return payload if "columns" in payload else {"columns": cols}
        return {"columns": []}
    return {"columns": []}


def get_table_columns(token, pipeline_id, agent_id, schema_name, table_name):
    params = {'tableschema': schema_name, 'tablename': table_name}
    return normalize_columns_payload(
        fetch_core_hub(f"/pipelines/{pipeline_id}/agents/{agent_id}/discovery/columns", token=token, params=params)
    )

def compute_java_hashcode(s):
    """
    Compute Java-style hashCode for a string.
    The Java hashCode algorithm is: h = s[0]*31^(n-1) + s[1]*31^(n-2) + ... + s[n-1]
    where n is the length of the string.
    """
    h = 0
    for char in s:
        # Java's int wraps around at 2^31 - 1 and -(2^31)
        h = (31 * h + ord(char)) & 0xFFFFFFFF
        # Convert unsigned to signed
        if h > 0x7FFFFFFF:
            h = h - 0x100000000
    return h

def get_table_id(schema, table_name):
    """
    Generate the table ID using Java hashCode of "schema.tableName".
    """
    return compute_java_hashcode(f"{schema}.{table_name}")


def get_node_info(token, pipeline_id, agent_id):
    return fetch_core_hub(f"/pipelines/{pipeline_id}/agents/{agent_id}/discovery/node-info", token=token)


def create_entity_schedules(token, pipeline_id, entity_id, entity_name, schedules_config, chronos_token=None):
    """Create schedules for an entity based on the YAML configuration."""
    if not schedules_config or not ENABLE_SCHEDULING:
        return

    logger.info(f"Creating schedules for entity {entity_name} (ID: {entity_id})")

    chronos_client = _connect_chronos(chronos_token or token)
    if chronos_client is None:
        logger.error(f"Chronos is not available. Skipping schedule creation for entity {entity_name}")
        record_schedule_failure(f"{len(schedules_config)} schedule(s) of entity {entity_name} "
                                "(scheduler not reachable)")
        return

    for schedule_config in schedules_config:
        try:
            # Extract schedule parameters
            task_type = schedule_config.get('task_type')
            name = schedule_config.get('name')
            description = schedule_config.get('description')
            with_snapshot = schedule_config.get('with_snapshot', False)
            enabled = schedule_config.get('enabled', True)
            snapshot_write_method = schedule_config.get('snapshot_write_method')

            # Create a configuration dict for the chronos client
            schedule_data = {}
            if 'cron_expression' in schedule_config:
                schedule_data['cron_expression'] = schedule_config['cron_expression']
            elif 'schedule' in schedule_config:
                schedule_data['schedule'] = schedule_config['schedule']
            else:
                logger.warning(
                    f"Schedule for entity {entity_name} is missing both 'cron_expression' and 'schedule'. Skipping.")
                continue

            # Create the schedule
            result = chronos_client.create_entity_schedule(
                pipeline_id=pipeline_id,
                entity_id=entity_id,
                task_type=task_type,
                schedule_config=schedule_data,
                name=name,
                description=description,
                with_snapshot=with_snapshot,
                enabled=enabled,
                snapshot_write_method=snapshot_write_method
            )

            log_success(logger, f"Created {task_type} schedule for entity {entity_name}: {name}")
            logger.debug(f"Schedule details: {json.dumps(result)}")

        except Exception as e:
            error_msg = f"Failed to create schedule for entity {entity_name}: {str(e)}"
            log_failure(logger, error_msg)
            record_schedule_failure(f"schedule {schedule_config.get('name')!r} of entity {entity_name} (refused)")
            logger.error(traceback.format_exc())
            # Continue creating other schedules even if one fails


def create_group_schedules(token, pipeline_id, group_schedules, chronos_token=None):
    """
    Create schedules for groups based on the YAML configuration.
    
    Args:
        token (str): Authentication token
        pipeline_id (str): ID of the pipeline
        group_schedules (dict): Dictionary mapping group IDs to their schedule configurations
                               or a list of schedule configurations for multiple groups
    """
    if not group_schedules or not ENABLE_SCHEDULING:
        return

    logger.info(f"Creating group-level schedules for pipeline {pipeline_id}")

    chronos_client = _connect_chronos(chronos_token or token)
    if chronos_client is None:
        logger.error(f"Chronos is not available. Skipping group schedule creation for pipeline {pipeline_id}")
        record_schedule_failure(f"{len(group_schedules)} group schedule(s) (scheduler not reachable)")
        return
    
    # Handle case where group_schedules is a list of schedule configs for multiple groups
    if isinstance(group_schedules, list):
        for schedule_config in group_schedules:
            _process_group_schedule(chronos_client, pipeline_id, None, schedule_config)
        return
    
    # Handle case where group_schedules is a dict mapping group IDs to schedule configs
    for group_id, schedules_config in group_schedules.items():
        if isinstance(schedules_config, dict) and 'task_type' in schedules_config:
            # Single schedule config for this group
            _process_group_schedule(chronos_client, pipeline_id, [group_id], schedules_config)
        elif isinstance(schedules_config, list):
            # Multiple schedule configs for this group
            for schedule_config in schedules_config:
                _process_group_schedule(chronos_client, pipeline_id, [group_id], schedule_config)

def _process_group_schedule(chronos_client, pipeline_id, group_ids, schedule_config):
    """
    Process a single group schedule configuration.
    
    Args:
        chronos_client (ChronosClient): The Chronos client instance
        pipeline_id (str): ID of the pipeline
        group_ids (list): List of group IDs this schedule applies to
        schedule_config (dict): Schedule configuration
    """
    try:
        # Extract schedule parameters with defaults
        task_type = schedule_config.get('task_type')
        name = schedule_config.get('name')
        description = schedule_config.get('description')
        with_snapshot = schedule_config.get('with_snapshot', False)
        enabled = schedule_config.get('enabled', True)
        snapshot_write_method = schedule_config.get('snapshot_write_method')
        
        # Support both 'group_ids' and 'groups' for specifying multiple groups
        if 'group_ids' in schedule_config:
            group_ids = schedule_config['group_ids']
            if isinstance(group_ids, str):
                group_ids = [group_ids]
        elif 'groups' in schedule_config:
            group_ids = schedule_config['groups']
            if isinstance(group_ids, str):
                group_ids = [group_ids]
        
        # If no group_ids provided at all, use the one from the function parameter
        if not group_ids and 'group_id' in schedule_config:
            group_ids = [schedule_config['group_id']]
        
        if not group_ids:
            logger.warning("No group IDs provided for schedule. Skipping.")
            return
            
        # Create a configuration dict for the chronos client
        schedule_data = {}
        if 'cron_expression' in schedule_config:
            schedule_data['cron_expression'] = schedule_config['cron_expression']
        elif 'schedule' in schedule_config:
            # Support both direct schedule object and nested under 'schedule' key
            schedule_data['schedule'] = schedule_config['schedule']
        else:
            logger.warning("Schedule is missing both 'cron_expression' and 'schedule'. Skipping.")
            return

        # Create the schedule
        result = chronos_client.create_group_schedule(
            pipeline_id=pipeline_id,
            group_ids=group_ids,
            task_type=task_type,
            schedule_config=schedule_data,
            name=name,
            description=description,
            with_snapshot=with_snapshot,
            enabled=enabled,
            snapshot_write_method=snapshot_write_method
        )

        group_names = ", ".join(group_ids[:3])
        if len(group_ids) > 3:
            group_names += f" and {len(group_ids) - 3} more"
            
        log_success(logger, f"Created {task_type} schedule for groups {group_names}: {name}")
        logger.debug(f"Schedule details: {json.dumps(result, indent=2)}")

    except Exception as e:
        group_info = f"groups {group_ids}" if group_ids else "unknown group"
        error_msg = f"Failed to create schedule for {group_info}: {str(e)}"
        log_failure(logger, error_msg)
        record_schedule_failure(f"group schedule {schedule_config.get('name')!r} (refused)")
        logger.error(traceback.format_exc())
        # Continue creating other schedules even if one fails


def create_pipeline_schedules(token, pipeline_id, pipeline_schedules, chronos_token=None):
    """Create schedules for the entire pipeline based on the YAML configuration."""
    if not pipeline_schedules or not ENABLE_SCHEDULING:
        return

    logger.info(f"Creating pipeline-level schedules for pipeline {pipeline_id}")

    chronos_client = _connect_chronos(chronos_token or token)
    if chronos_client is None:
        logger.error(f"Chronos is not available. Skipping pipeline schedule creation for pipeline {pipeline_id}")
        record_schedule_failure(f"{len(pipeline_schedules)} pipeline schedule(s) (scheduler not reachable)")
        return

    for schedule_config in pipeline_schedules:
        try:
            # Extract schedule parameters
            task_type = schedule_config.get('task_type')
            name = schedule_config.get('name')
            description = schedule_config.get('description')
            with_snapshot = schedule_config.get('with_snapshot', False)
            enabled = schedule_config.get('enabled', True)
            snapshot_write_method = schedule_config.get('snapshot_write_method')

            # Create a configuration dict for the chronos client
            schedule_data = {}
            if 'cron_expression' in schedule_config:
                schedule_data['cron_expression'] = schedule_config['cron_expression']
            elif 'schedule' in schedule_config:
                schedule_data['schedule'] = schedule_config['schedule']
            else:
                logger.warning(f"Pipeline schedule is missing both 'cron_expression' and 'schedule'. Skipping.")
                continue

            # Create the schedule
            result = chronos_client.create_pipeline_schedule(
                pipeline_id=pipeline_id,
                task_type=task_type,
                schedule_config=schedule_data,
                name=name,
                description=description,
                with_snapshot=with_snapshot,
                enabled=enabled,
                snapshot_write_method=snapshot_write_method
            )

            log_success(logger, f"Created {task_type} schedule for pipeline {pipeline_id}: {name}")
            logger.debug(f"Schedule details: {json.dumps(result)}")

        except Exception as e:
            error_msg = f"Failed to create pipeline schedule: {str(e)}"
            log_failure(logger, error_msg)
            record_schedule_failure(f"pipeline schedule {schedule_config.get('name')!r} (refused)")
            logger.error(traceback.format_exc())
            # Continue creating other schedules even if one fails


def extract_target_column_types(discovered_target_columns):
    """Extract the set of column dataTypes present in a discovered target table.

    Accepts either:
    - dict as returned by ``get_table_columns`` (``{"columns": [...]}``)
    - list of column dicts
    - dict keyed by column name with column dicts as values
    Returns a set of lower-cased dataType strings. Returns empty set if nothing
    usable is available.
    """
    if not discovered_target_columns:
        return set()

    cols = None
    if isinstance(discovered_target_columns, dict):
        if 'columns' in discovered_target_columns and isinstance(discovered_target_columns['columns'], list):
            cols = discovered_target_columns['columns']
        else:
            cols = list(discovered_target_columns.values())
    elif isinstance(discovered_target_columns, list):
        cols = discovered_target_columns

    if not cols:
        return set()

    result = set()
    for c in cols:
        if not isinstance(c, dict):
            continue
        dt = c.get('dataType') or c.get('type')
        if dt:
            result.add(dt)
    return result


def _find_source_matrix_item(source_matrix, source_type):
    """Return the source matrix entry that supports ``source_type`` (or None)."""
    return next(
        (
            item for item in source_matrix
            if source_type in item.get('supportedTypes', [])
            or item.get('gluesyncDataType') == source_type
        ),
        None
    )


def _target_string_default_type(target_matrix, source_type):
    """Return the target's STRING defaultType, or ``source_type`` when there is none."""
    target_item_fallback = next(
        (item for item in target_matrix if item.get('gluesyncDataType') == 'STRING'),
        None
    )
    if target_item_fallback:
        return target_item_fallback.get('defaultType', source_type)
    return source_type


def _first_compatible_default_type(category, members, source_gluesync_type, target_types_by_gsd):
    """Return the defaultType of the first other member of a compatibility group the target implements."""
    for candidate_gsd in members:
        if candidate_gsd == source_gluesync_type:
            continue
        candidate_item = target_types_by_gsd.get(candidate_gsd)
        if candidate_item and candidate_item.get('defaultType'):
            logger.debug(
                f"map_data_type: no exact target mapping for "
                f"gluesyncDataType '{source_gluesync_type}'; using "
                f"compatibility group '{category}' member "
                f"'{candidate_gsd}' -> '{candidate_item['defaultType']}'"
            )
            return candidate_item['defaultType']
    return None


def _category_as_target_gsd(category, target_types_by_gsd):
    """If ``category`` is itself a target ``gluesyncDataType``, return its ``defaultType``."""
    by_gsd = target_types_by_gsd.get(category)
    if not by_gsd or not by_gsd.get('defaultType'):
        return None
    logger.debug(
        f"map_data_type: compatibility category '{category}' is a target gluesyncDataType "
        f"-> '{by_gsd['defaultType']}'"
    )
    return by_gsd['defaultType']


def _matrix_item_native_for_category(item, needle, category):
    """Match ``needle`` (lowered category) against one matrix item's defaultType or supportedTypes."""
    if not isinstance(item, dict):
        return None
    default_type = item.get('defaultType')
    if default_type and str(default_type).strip().lower() == needle:
        logger.debug(
            f"map_data_type: compatibility category '{category}' matches target defaultType "
            f"-> '{default_type}'"
        )
        return str(default_type)
    for st in item.get('supportedTypes') or []:
        if st and str(st).strip().lower() == needle:
            chosen = default_type or st
            logger.debug(
                f"map_data_type: compatibility category '{category}' matches target "
                f"supportedType '{st}' -> '{chosen}'"
            )
            return str(chosen)
    return None


def _category_native_default_type(category, target_matrix, target_types_by_gsd):
    """When a compatibility group lists no gluesync types the target implements (Oracle: NUMBER
    groups SHORT/INT/LONG but the matrix only has BIG_DECIMAL→NUMBER), use the category name as a
    native type: a ``gluesyncDataType`` equal to the category, or a ``defaultType``/``supportedTypes``
    match (e.g. category NUMBER → Oracle ``NUMBER``)."""
    if not category:
        return None
    as_gsd = _category_as_target_gsd(category, target_types_by_gsd)
    if as_gsd is not None:
        return as_gsd
    needle = str(category).strip().lower()
    for item in target_matrix:
        matched = _matrix_item_native_for_category(item, needle, category)
        if matched is not None:
            return matched
    return None


def _compatibility_group_default_type(source_gluesync_type, target_node_info, target_matrix):
    """Look up the target's compatibility group of ``source_gluesync_type`` (or None)."""
    compatibility_matrix = target_node_info.get('dataTypeCompatibilityMatrix', {}) or {}
    target_types_by_gsd = {
        item.get('gluesyncDataType'): item
        for item in target_matrix
        if item.get('gluesyncDataType')
    }
    for category, members in compatibility_matrix.items():
        if not isinstance(members, list) or source_gluesync_type not in members:
            continue
        # Only the first category containing the source type is considered.
        matched = _first_compatible_default_type(category, members, source_gluesync_type, target_types_by_gsd)
        if matched is not None:
            return matched
        # Oracle (and similar): NUMBER groups SHORT/INT/LONG but the matrix has no INT entry —
        # fall back to the category name as a native type (NUMBER).
        return _category_native_default_type(category, target_matrix, target_types_by_gsd)
    return None


# The native types whose length is the size of the column (a VARCHAR2(10)), as opposed to the byte length or the
# precision other types report.
LENGTH_TYPES = frozenset({
    'varchar2',
    'varchar',
    'char',
    'nchar',
    'nvarchar2',
    'raw',
    'binary',
    'varbinary',
})


def _base_type(data_type) -> str:
    """The lower-cased native type without its arguments: ``VARCHAR2(10)`` is ``varchar2``."""
    return str(data_type or '').split('(')[0].strip().lower()


def is_length_type(data_type) -> bool:
    """Whether the native type ``data_type`` is sized by a length (see :data:`LENGTH_TYPES`)."""
    return _base_type(data_type) in LENGTH_TYPES


def is_temporal_type(data_type) -> bool:
    """Whether the native type ``data_type`` is a date, time, timestamp, datetime or interval type."""
    return _base_type(data_type).startswith(('date', 'time', 'interval'))


def canonicalize_target_type(data_type, target_node_info):
    """Return the canonical target-matrix casing for ``data_type`` or None.

    Looks up ``data_type`` (case-insensitively) in the target's
    ``dataTypesMatrix`` ``defaultType``/``supportedTypes`` lists and returns
    the value with the matrix's original casing. Returns None when no match
    is found. ``defaultType`` matches take precedence over ``supportedTypes``.
    """
    if not data_type or not target_node_info:
        return None
    matrix = target_node_info.get('dataTypesMatrix') or []
    needle = str(data_type).strip().lower()
    if not needle:
        return None
    supported_match = None
    for entry in matrix:
        if not isinstance(entry, dict):
            continue
        default_type = entry.get('defaultType')
        if default_type and str(default_type).strip().lower() == needle:
            return str(default_type)
        if supported_match is None:
            supported_match = _supported_type_match(entry, needle)
    return supported_match


def _supported_type_match(matrix_entry, needle):
    """The first of the ``supportedTypes`` of a ``dataTypesMatrix`` entry spelt ``needle`` case-insensitively."""
    for st in matrix_entry.get('supportedTypes') or []:
        if st and str(st).strip().lower() == needle:
            return str(st)
    return None


def map_data_type(source_type, source_node_info, target_node_info,
                  target_table_column_types=None):
    """Map a source native type to the corresponding target native type.

    Algorithm:
    1. If the target table already exists and ``target_table_column_types`` is
       provided, and the source column's ``dataType`` matches any dataType used
       by an existing target column (case-insensitive), keep the source type
       as-is. (Match is by data type value only, not by column name.)
    2. Otherwise, resolve the source native type -> ``gluesyncDataType`` using
       the source matrix, find the target matrix entry with that same
       ``gluesyncDataType`` and return its ``defaultType``.
    3. Fallbacks:
       - If no source entry is found: use target matrix's ``STRING`` defaultType.
       - If no target entry is found for the source's gluesyncDataType: return
         ``source_item.defaultType`` as a last resort.
    """
    source_node_info = source_node_info or {}
    target_node_info = target_node_info or {}

    source_matrix = source_node_info.get('dataTypesMatrix', [])
    target_matrix = target_node_info.get('dataTypesMatrix', [])

    # Step 1: If target table exists, reuse source type when it's already a
    # dataType used by an existing target column.
    if target_table_column_types and source_type in target_table_column_types:
        logger.debug(
            f"map_data_type: source type '{source_type}' already present "
            f"in target table, keeping as-is"
        )
        return source_type

    # Step 2: Resolve source -> gluesyncDataType
    source_item = _find_source_matrix_item(source_matrix, source_type)

    if not source_item:
        logger.warning(
            f"map_data_type: no source mapping for '{source_type}'. "
            f"Falling back to target's STRING defaultType."
        )
        return _target_string_default_type(target_matrix, source_type)

    source_gluesync_type = source_item.get('gluesyncDataType')

    # Step 3: Find target entry with the same gluesyncDataType and use its defaultType
    target_item = next(
        (
            item for item in target_matrix
            if item.get('gluesyncDataType') == source_gluesync_type
        ),
        None
    )

    if target_item and target_item.get('defaultType'):
        logger.debug(
            f"map_data_type: mapping '{source_type}' (gluesyncDataType={source_gluesync_type}) "
            f"-> target defaultType '{target_item['defaultType']}'"
        )
        return target_item['defaultType']

    # Step 4: Compatibility-group fallback. If the target matrix has no entry
    # for the source's gluesyncDataType, look up the target's
    # ``dataTypeCompatibilityMatrix`` to find the category containing the
    # source's gluesyncDataType (e.g. DOUBLE -> NUMBER), then pick the first
    # gluesyncDataType in that category that the target matrix implements.
    # This covers cases like source=double precision (DOUBLE) -> target Vertica
    # which exposes only FLOAT under the NUMBER group.
    compatible_type = _compatibility_group_default_type(source_gluesync_type, target_node_info, target_matrix)
    if compatible_type is not None:
        return compatible_type

    logger.warning(
        f"map_data_type: no target mapping for gluesyncDataType '{source_gluesync_type}'. "
        f"Using source's defaultType."
    )
    return source_item.get('defaultType', source_type)


def load_yaml_config(file_path):
    """Load a YAML config file as UTF-8.

    Always uses UTF-8 so exports containing non-ASCII characters (or legacy
    files with Unicode punctuation in comment headers) load correctly on
    Windows locales such as Japanese CP932, where the system default encoding
    would otherwise raise UnicodeDecodeError.
    """
    try:
        with open(file_path, 'r', encoding='utf-8') as file:
            config = yaml.safe_load(file)
            print(f"Loaded YAML config: {json.dumps(redact(config), indent=2)}")
            return config
    except FileNotFoundError:
        print(f"YAML file not found at {file_path}. Proceeding without it.")
        return {}
    except UnicodeDecodeError as e:
        print(f"Error decoding YAML file as UTF-8: {e}. Proceeding without it.")
        return {}
    except yaml.YAMLError as e:
        print(f"Error parsing YAML file: {e}. Proceeding without it.")
        return {}


def extract_schemas_from_yaml(yaml_file_path):
    """
    Extract source and target schema information from the YAML configuration file.
    Returns a tuple of (source_schema, target_schema) or (None, None) if not found.
    """
    try:
        # Check if file exists first
        import os
        if not os.path.exists(yaml_file_path):
            logger.error(f"YAML file does not exist: {yaml_file_path}")
            return None, None
        
        logger.info(f"Loading YAML configuration from: {yaml_file_path}")
        yaml_config = load_yaml_config(yaml_file_path)
        
        if not yaml_config:
            logger.warning(f"YAML file is empty or could not be loaded: {yaml_file_path}")
            return None, None
            
        # Handle two possible YAML formats:
        # Format 1: schemas wrapper (template format)
        # Format 2: source schema as top-level key (user format)
        
        if 'schemas' in yaml_config:
            # Format 1: schemas wrapper
            logger.info("Found 'schemas' section in YAML file")
            schemas = yaml_config['schemas']
            if not schemas:
                logger.warning(f"Empty schemas section in YAML file: {yaml_file_path}")
                return None, None
            
            logger.info(f"Found schemas: {list(schemas.keys())}")
            source_schema = list(schemas.keys())[0]
            schema_config = schemas[source_schema]
        else:
            # Format 2: source schema as top-level key
            logger.info("No 'schemas' section found, treating top-level keys as source schemas")
            logger.info(f"Available top-level keys: {list(yaml_config.keys())}")
            
            # Find the first key that has a 'target' property (indicating it's a schema config)
            schema_candidates = []
            for key, value in yaml_config.items():
                if isinstance(value, dict) and ('target' in value or 'tables' in value):
                    schema_candidates.append(key)
            
            if not schema_candidates:
                logger.warning(f"No valid schema configurations found in YAML file: {yaml_file_path}")
                return None, None
            
            source_schema = schema_candidates[0]
            schema_config = yaml_config[source_schema]
            logger.info(f"Using top-level key '{source_schema}' as source schema")
        
        # Get target schema from the configuration
        target_schema = schema_config.get('target', source_schema)
        
        logger.info(f"Extracted schemas from YAML - Source: {source_schema}, Target: {target_schema}")
        return source_schema, target_schema
        
    except Exception as e:
        logger.error(f"Error extracting schemas from YAML file {yaml_file_path}: {e}")
        logger.error(f"Exception details: {traceback.format_exc()}")
        return None, None


def extract_all_schemas_from_yaml(yaml_file_path):
    """
    Extract all source and target schema pairs from the YAML configuration file.
    Supports both formats:
    - Format 1: Top-level 'schemas' dict where each key is a source schema
    - Format 2: Multiple top-level keys each representing a schema configuration

    Returns a list of tuples: [(source_schema, target_schema), ...]
    Returns an empty list if none found or file missing.
    """
    try:
        if not os.path.exists(yaml_file_path):
            logger.error(f"YAML file does not exist: {yaml_file_path}")
            return []

        logger.info(f"Loading YAML configuration from: {yaml_file_path}")
        yaml_config = load_yaml_config(yaml_file_path)

        if not yaml_config:
            logger.warning(f"YAML file is empty or could not be loaded: {yaml_file_path}")
            return []

        schema_pairs = []

        # Format 1: schemas wrapper
        if isinstance(yaml_config.get('schemas'), dict) and yaml_config.get('schemas'):
            logger.info("Found 'schemas' section in YAML file")
            for source_schema, schema_config in yaml_config['schemas'].items():
                if not isinstance(schema_config, dict):
                    continue
                target_schema = schema_config.get('target', source_schema)
                schema_pairs.append((source_schema, target_schema))

        else:
            # Format 2: top-level keys treated as schema configs
            logger.info("No 'schemas' section found, treating top-level keys as source schemas")
            for key, value in yaml_config.items():
                # Skip non-dicts
                if not isinstance(value, dict):
                    continue
                # Skip reserved key if present
                if key == 'schemas':
                    continue
                # Consider as schema if contains either 'target' or 'tables'
                if 'target' in value or 'tables' in value:
                    source_schema = key
                    target_schema = value.get('target', source_schema)
                    schema_pairs.append((source_schema, target_schema))

        logger.info(f"Extracted {len(schema_pairs)} schema pair(s) from YAML: {schema_pairs}")
        return schema_pairs

    except Exception as e:
        logger.error(f"Error extracting schemas from YAML file {yaml_file_path}: {e}")
        logger.error(f"Exception details: {traceback.format_exc()}")
        return []


def extract_schema_types_from_yaml(yaml_file_path):
    """Extract normalized (source_type, target_type) hints from YAML.

    This looks for optional `sourceType` and `targetType` keys under each
    schema configuration (both single-schema and multi-schema formats).

    Returns a tuple `(source_type, target_type)` where each element is either
    a normalized string (e.g. "SQL" or "NoSQL") or None if it cannot be
    determined unambiguously.
    """

    try:
        if not os.path.exists(yaml_file_path):
            logger.error(f"YAML file does not exist: {yaml_file_path}")
            return None, None

        logger.info(f"Loading YAML configuration from: {yaml_file_path} for type extraction")
        yaml_config = load_yaml_config(yaml_file_path)

        if not yaml_config:
            logger.warning(f"YAML file is empty or could not be loaded: {yaml_file_path}")
            return None, None

        def _normalize(value):
            if not value:
                return None
            text = str(value).strip()
            upper = text.upper()
            if upper in {"RDBMS", "SQL"}:
                return "SQL"
            # Collapse every non-RDBMS category to NoSQL (Object Store, Event
            # Streaming, Search, …) so create-table and entity-type paths agree
            # with automator_app.corehub._normalize_agent_category.
            return "NoSQL"

        source_types = set()
        target_types = set()

        # Format 1: schemas wrapper
        if isinstance(yaml_config.get('schemas'), dict) and yaml_config.get('schemas'):
            for schema_config in yaml_config['schemas'].values():
                if not isinstance(schema_config, dict):
                    continue
                st = _normalize(schema_config.get('sourceType'))
                tt = _normalize(schema_config.get('targetType'))
                if st:
                    source_types.add(st)
                if tt:
                    target_types.add(tt)
        else:
            # Format 2: top-level keys treated as schema configs
            for key, value in yaml_config.items():
                if not isinstance(value, dict):
                    continue
                if key in {'schemas', 'groups'}:
                    continue
                if 'target' not in value and 'tables' not in value:
                    continue
                logger.debug(f"Processing schema '{key}': sourceType={value.get('sourceType')}, targetType={value.get('targetType')}")
                st = _normalize(value.get('sourceType'))
                tt = _normalize(value.get('targetType'))
                logger.debug(f"After normalization for schema '{key}': sourceType={st}, targetType={tt}")
                if st:
                    source_types.add(st)
                if tt:
                    target_types.add(tt)

        if not source_types and not target_types:
            logger.info("No schema type hints (sourceType/targetType) found in YAML.")
            return None, None

        source_type = None
        target_type = None

        if source_types:
            if len(source_types) == 1:
                source_type = next(iter(source_types))
            else:
                logger.warning(f"Multiple sourceType values found in YAML: {sorted(source_types)}")

        if target_types:
            if len(target_types) == 1:
                target_type = next(iter(target_types))
            else:
                logger.warning(f"Multiple targetType values found in YAML: {sorted(target_types)}")

        logger.info(f"Extracted schema type hints from YAML: sourceType={source_type}, targetType={target_type}")
        return source_type, target_type

    except Exception as e:
        logger.error(f"Error extracting schema types from YAML file {yaml_file_path}: {e}")
        logger.error(f"Exception details: {traceback.format_exc()}")
        return None, None

# Optional column metadata copied into a filter clause column when discovery reports it.
_FILTER_COLUMN_OPTIONAL_FIELDS = [
    'charMaxLength', 'charOctetLength', 'charSet', 'collation',
    'numPrec', 'numPrecRadix', 'numScale', 'datetimePrec',
    'udtCategory', 'udtName',
]


def _find_discovered_column(columns_info, column_name):
    """Return the discovered column named ``column_name`` (exact, else unique case-insensitive)."""
    from entity_mapping import find_by_name
    cols = (columns_info or {}).get("columns") if isinstance(columns_info, dict) else None
    if not cols:
        return None
    return find_by_name(cols, column_name)


def _build_filter_column(column_name, matched_column, fallback_type, table_id,
                         source_node_info, target_node_info):
    """Build the column object of a filter clause (full Column model when discovered)."""
    if matched_column is None:
        print(f"Warning: Column '{column_name}' not found in table columns, using minimal fallback")
        # Distinct stable synthetic ids (never a shared hardcoded 1 — multi-clause collision).
        # zlib.crc32 is stable across processes; hash() is PYTHONHASHSEED-randomized.
        synthetic_id = (zlib.crc32(column_name.encode("utf-8")) & 0x7FFFFFFF) + 1
        filter_column = {
            "id": synthetic_id,
            "name": column_name,
            "dataType": fallback_type
        }
        if table_id is not None:
            filter_column["tableId"] = int(table_id)
        return filter_column

    # Map the source native dataType to the target native type when node info is available
    source_data_type = matched_column.get('dataType', fallback_type)
    if source_node_info and target_node_info:
        mapped_data_type = map_data_type(source_data_type, source_node_info, target_node_info)
    else:
        mapped_data_type = source_data_type

    # Full column object mirroring the entity's column payload (2.2.6.0 Column model)
    filter_column = {
        "id": matched_column.get('id'),
        "name": column_name,
        "position": matched_column.get('position', 0),
        "dataType": mapped_data_type,
        "isPK": matched_column.get('isPK', False),
        "isIdentity": matched_column.get('isIdentity', False),
        "isNullable": matched_column.get('isNullable', False),
    }
    if table_id is not None:
        filter_column["tableId"] = int(table_id)
    # Copy optional metadata fields when present
    for field in _FILTER_COLUMN_OPTIONAL_FIELDS:
        if field in matched_column and matched_column[field] is not None:
            filter_column[field] = matched_column[field]
    return filter_column


# SQL-ish / alias spellings customers and hand-edited YAML use → CoreHub @SerialName
# values from gluesync-kotlin commons-model EntityType.kt (Filter.Operation):
# Equal, Greater, Lower, GreaterEqual, LowerEqual, NotEqual, In, NotIn, IsNull, IsNotNull, Regex.
_FILTER_OPERATION_ALIASES = {
    "=": "Equal",
    "==": "Equal",
    "eq": "Equal",
    "equals": "Equal",
    "!=": "NotEqual",
    "<>": "NotEqual",
    "ne": "NotEqual",
    "notequals": "NotEqual",
    "not_equal": "NotEqual",
    ">": "Greater",
    "gt": "Greater",
    "greaterthan": "Greater",
    ">=": "GreaterEqual",
    "gte": "GreaterEqual",
    "greaterequals": "GreaterEqual",
    "greaterthanorequal": "GreaterEqual",
    "<": "Lower",
    "lt": "Lower",
    "lessthan": "Lower",
    "<=": "LowerEqual",
    "lte": "LowerEqual",
    "lessequals": "LowerEqual",
    "lessthanorequal": "LowerEqual",
    "in": "In",
    "notin": "NotIn",
    "not_in": "NotIn",
    "isnull": "IsNull",
    "is_null": "IsNull",
    "isnotnull": "IsNotNull",
    "is_not_null": "IsNotNull",
}

# Canonical CoreHub names that README historically mis-documented as *Than*.
_FILTER_OPERATION_CANONICAL = {
    "greaterthan": "Greater",
    "greaterthanorequal": "GreaterEqual",
    "lessthan": "Lower",
    "lessthanorequal": "LowerEqual",
    "less": "Lower",
    "lessequal": "LowerEqual",
}


def _normalize_filter_operation(raw):
    """CoreHub filter operation @SerialName of a YAML ``operation`` / ``operator`` value.

    Accepts documented CoreHub names (``Equal``, ``Lower``, ``GreaterEqual``, …),
    common aliases (``Equals``, ``eq``, ``LessThan``), and SQL-ish symbols
    (``=``, ``!=``, ``<``, ``>=``). Maps ``Less*`` → ``Lower*`` and
    ``GreaterThan*`` → ``Greater*`` to match EntityType.kt. Returns ``None`` when empty.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    aliased = _FILTER_OPERATION_ALIASES.get(text) or _FILTER_OPERATION_ALIASES.get(text.lower())
    if aliased:
        return aliased
    canon = _FILTER_OPERATION_CANONICAL.get(text.lower())
    if canon:
        return canon
    # Preserve CoreHub camel-case spellings (Equal, NotEqual, GreaterEqual, Lower, …).
    return text


def _filter_operation_from_clause(clause):
    """The operation type of a YAML filter clause: ``operation``, else ``operator``."""
    if not isinstance(clause, dict):
        return None
    if "operation" in clause and clause.get("operation") not in (None, ""):
        return _normalize_filter_operation(clause.get("operation"))
    if "operator" in clause and clause.get("operator") not in (None, ""):
        return _normalize_filter_operation(clause.get("operator"))
    return None


def _build_filter_clause(clause, columns_info, table_id, source_node_info, target_node_info):
    """Convert one YAML filter clause; return None when the clause must be skipped."""
    operation_type = _filter_operation_from_clause(clause)
    # Skip invalid clauses (need a column and an operation/operator).
    if not isinstance(clause, dict) or "column" not in clause or not operation_type:
        print(f"Warning: Skipping invalid filter clause: {clause}")
        return None

    column_name = clause['column']

    # Find the matching column from discovery
    matched_column = _find_discovered_column(columns_info, column_name)
    fallback_type = clause.get('type', 'string')
    filter_column = _build_filter_column(column_name, matched_column, fallback_type, table_id,
                                         source_node_info, target_node_info)

    filter_clause = {
        "column": filter_column,
        "operation": {
            "type": operation_type
        }
    }

    # Handle value based on operation type
    if operation_type not in ['IsNull', 'IsNotNull']:
        if 'value' not in clause:
            print(f"Warning: Missing value for operation {operation_type} on column {column_name}")
            return None

        # Convert all values to strings
        if isinstance(clause['value'], (list, tuple)):
            # Handle arrays (for IN operations)
            filter_clause["operation"]["filterValue"] = [str(v) for v in clause['value']]
        else:
            # Handle single values
            filter_clause["operation"]["filterValue"] = str(clause['value'])

    return filter_clause


def process_filter_clauses(filter_config, columns_info, table_id=None,
                           source_node_info=None, target_node_info=None):
    """
    Process filter clauses from YAML configuration into the required format.

    Builds the clause's column object as a full Column model (2.2.6.0):
    {id, tableId, name, position, dataType, charMaxLength, charOctetLength,
     charSet, collation, numPrec, numPrecRadix, numScale, datetimePrec,
     isPK, isIdentity, isNullable, ...}

    All filter values are converted to strings as required by the backend.
    Pass ``table_id`` (int) so the emitted column carries the required ``tableId``.
    Pass ``source_node_info`` and ``target_node_info`` so the column dataType is
    mapped to the target native type (e.g. varchar -> string for Couchbase).
    """
    if not filter_config or 'clauses' not in filter_config:
        return None

    processed_clauses = []
    for clause in filter_config['clauses']:
        filter_clause = _build_filter_clause(clause, columns_info, table_id,
                                             source_node_info, target_node_info)
        if filter_clause is None:
            continue

        print(f"Generated filter clause: {json.dumps(filter_clause, indent=2)}")
        processed_clauses.append(filter_clause)

    if processed_clauses:
        return {"clauses": processed_clauses}
    return None


def assign_entities_to_group(token, pipeline_id, group_id, entity_ids):
    """
    Assign entities to a group using the /assign endpoint
    Args:
        token: Authentication token
        pipeline_id: ID of the pipeline
        group_id: ID of the target group
        entity_ids: List of entity IDs to assign to the group
    """
    if not entity_ids:
        logger.warning("No entity IDs provided for group assignment")
        return False
    
    if not group_id or group_id == '_default':
        logger.debug("Skipping group assignment: no group ID or using default group")
        return False

    try:
        logger.debug(f"Assigning {len(entity_ids)} entities to group ID: {group_id}")
        logger.debug(f"Entities to assign: {entity_ids}")
        
        # Ensure we're using the correct endpoint format
        endpoint = f"/pipelines/{pipeline_id}/config/groups/{group_id}/assign"
        logger.debug(f"Using endpoint: {endpoint}")
        
        # Make sure entity_ids is a list of strings
        if not isinstance(entity_ids, list):
            entity_ids = [entity_ids]
            
        # Ensure all entity IDs are strings
        entity_ids = [str(eid) for eid in entity_ids]
        
        response = fetch_core_hub(
            endpoint,
            method='POST',
            token=token,
            body=entity_ids
        )
        
        logger.debug(f"Assignment response: {response}")
        logger.info(f"Successfully assigned {len(entity_ids)} entities to group {group_id}")
        return True
    except Exception as e:
        logger.error(f"Failed to assign entities to group {group_id}")
        logger.error(f"Error details: {str(e)}")
        logger.debug(f"Traceback: {traceback.format_exc()}")
        return False


def _find_group_by_name(groups, group_name):
    target_fold = group_name.casefold()
    for group in groups:
        if not isinstance(group, dict):
            continue
        existing_name = group.get('name')
        if existing_name is not None and str(existing_name).casefold() == target_fold:
            return group
    return None


def create_group(token, pipeline_id, group_name, description: Optional[str] = None, color: Optional[str] = None):
    """Create a new group in the pipeline if it doesn't exist.

    Returns the group ID. Returns ``'_default'`` only when ``group_name`` is empty or
    literally ``_default``. On lookup/create failure raises ``RuntimeError`` — callers
    that tolerate a soft fallback must catch it (never silently pretend the requested
    group is ``_default``).
    """
    logger.debug(f"create_group called with name: '{group_name}' (type: {type(group_name)})")

    if not group_name or group_name == "_default":
        logger.debug("Using default group")
        return "_default"

    group_name = str(group_name).strip()
    if not group_name:
        logger.warning("Empty group name provided, using default group")
        return "_default"

    try:
        groups = fetch_core_hub(
            f"/pipelines/{pipeline_id}/config/groups",
            method='GET',
            token=token
        )

        if not isinstance(groups, list):
            logger.warning(
                f"Unexpected response type for groups endpoint: {type(groups).__name__}. "
                "Cannot check for existing groups; will attempt to create."
            )
            groups = []

        existing_group = _find_group_by_name(groups, group_name)
        if existing_group is not None:
            group_id = existing_group.get('groupId')
            logger.info(
                f"Found existing group '{existing_group.get('name')}' (matched '{group_name}' casefold) "
                f"with ID: {group_id}"
            )
            return group_id

        def random_color():
            return f"#{random.randint(0, 255):02x}{random.randint(0, 255):02x}{random.randint(0, 255):02x}ff"

        group_data = {
            "groupId": "",
            "name": group_name,
            "description": description if description is not None else "",
            "color": color if color is not None else random_color(),
        }

        logger.info(f"Creating new group: {group_name}")
        response = fetch_core_hub(
            f"/pipelines/{pipeline_id}/config/groups",
            method='PUT',
            token=token,
            body=group_data
        )

        if response and 'groupId' in response:
            group_id = response['groupId']
            logger.info(f"Successfully created group '{group_name}' with ID: {group_id}")
            return group_id

        raise RuntimeError(
            f"Failed to create group '{group_name}': unexpected response format {response!r}"
        )

    except RuntimeError:
        raise
    except Exception as e:
        logger.error(f"Error in create_group for '{group_name}': {str(e)}")
        logger.debug(f"Error details: {traceback.format_exc()}")
        raise RuntimeError(f"Failed to create or look up group '{group_name}': {e}") from e


# ---------------------------------------------------------------------------
# Connections that need a user to sign in after a restore
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SignInRule:
    """A custom host credential that makes a restored connection wait for an interactive sign-in.

    ``agent_tag_prefix`` limits the rule to the agents whose tag starts with it; None applies it to any agent.
    """

    agent_tag_prefix: Optional[str]
    credential_key: str
    value: str
    provider: str


# U2M OAuth refresh tokens never leave Core Hub, so a restored connection starts signed out. Add a row for
# every other connector that signs in through OAuth.
SIGN_IN_RULES: Tuple[SignInRule, ...] = (
    SignInRule(agent_tag_prefix="databricks", credential_key="authMode", value="U2M", provider="Databricks"),
)


def _agent_tags(agent: Dict[str, Any]) -> List[str]:
    """Lowercase tags an agent config goes by: the catalog tag and the name the user gave it."""
    return [
        str(agent[key]).strip().lower()
        for key in ("agentInternalName", "agentTag", "agentUserTag")
        if agent.get(key)
    ]


def _rule_applies(rule: SignInRule, tags: List[str], custom: Dict[str, Any]) -> bool:
    if rule.agent_tag_prefix is not None and not any(tag.startswith(rule.agent_tag_prefix.lower()) for tag in tags):
        return False
    value = custom.get(rule.credential_key)
    return isinstance(value, str) and value.strip().upper() == rule.value.upper()


def agent_sign_in_provider(agent: Any, rules: Tuple[SignInRule, ...] = SIGN_IN_RULES) -> Optional[str]:
    """Provider an agent config must sign in to after a restore, or None when it needs no sign-in."""
    if not isinstance(agent, dict):
        return None
    custom = agent.get("customHostCredentials") or agent.get("hostCredentialsCustomProperties")
    if not isinstance(custom, dict):
        return None
    tags = _agent_tags(agent)
    for rule in rules:
        if _rule_applies(rule, tags, custom):
            return rule.provider
    return None


def _agent_display_name(agent: Dict[str, Any]) -> str:
    host = agent.get("hostCredentials")
    connection_name = host.get("connectionName") if isinstance(host, dict) else None
    return str(connection_name or agent.get("agentUserTag") or agent.get("agentTag") or "(unnamed)")


def sign_in_required_warnings(agents: Any, rules: Tuple[SignInRule, ...] = SIGN_IN_RULES) -> List[str]:
    """One warning per restored agent or connection that a user must sign in to before its pipelines can run.

    Never a failure: the restore succeeded, the connection just has no sign-in yet. The same text is listed once.
    """
    warnings: List[str] = []
    for agent in agents if isinstance(agents, list) else []:
        provider = agent_sign_in_provider(agent, rules)
        if provider is None:
            continue
        warning = (
            f"Sign-in required: {_agent_display_name(agent)} ({provider}). "
            "Open the connection in Gluesync and sign in."
        )
        if warning not in warnings:
            warnings.append(warning)
    return warnings
