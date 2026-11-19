# This program is part of Gluesync.
#
# Automator is dual-licensed under the following licenses:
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

"""Application state management for the Gluesync Automator UI."""

from __future__ import annotations

import contextlib
import contextvars
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from datetime import datetime
from zoneinfo import ZoneInfo
from commons import (
    core_hub_job,
    current_core_hub_token,
    make_password_login_refresh,
    register_token_refresh,
    clear_token_refresh,
    reset_refreshed_token,
)
from typing import Callable, Dict, Iterator, List, Optional, Any


@dataclass
class UploadedFile:
    file_id: str
    name: str
    path: Path


@dataclass
class RunStatus:
    run_id: str
    status: str = "idle"  # idle | running | completed | failed | partial
    logs: List[str] = field(default_factory=list)  # plain strings (backward compatible)
    log_entries: List[Dict[str, Any]] = field(default_factory=list)  # structured {ts, level, scope, message}
    error: Optional[str] = None
    # Best-effort entity summary for the UI (OK / failed / skipped + retry ids).
    summary: Optional[Dict[str, Any]] = None

_LOG_TZ = ZoneInfo("Europe/Rome")
_LOG_LEVELS = {"debug", "info", "warning", "error", "critical"}


def _normalize_log_level(level: Optional[str]) -> str:
    name = (level or "info").strip().lower()
    if name == "warn":
        return "warning"
    if name in _LOG_LEVELS:
        return name
    return "info"


def format_log_timestamp(when: Optional[datetime] = None) -> str:
    """Wall clock in Europe/Rome with an explicit zone label."""
    moment = when or datetime.now(_LOG_TZ)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_LOG_TZ)
    else:
        moment = moment.astimezone(_LOG_TZ)
    return moment.strftime("%Y-%m-%d %H:%M:%S") + " Europe/Rome"


def make_log_entry(
    message: str,
    *,
    level: str = "info",
    scope: str = "",
    ts: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "ts": ts or format_log_timestamp(),
        "level": _normalize_log_level(level),
        "scope": scope or "",
        "message": message,
    }



@dataclass(frozen=True)
class _JobSession:
    """The session a job started with (see AutomatorState.session_job)."""
    token: Optional[str]
    chronos_token: Optional[str]
    base_url: Optional[str]
    use_ssl: Optional[bool]
    skip_verify: Optional[bool]


_JOB_SESSION: contextvars.ContextVar[Optional[_JobSession]] = contextvars.ContextVar("automator_job_session",
                                                                                     default=None)


class AutomatorState:
    """In-memory state shared across API handlers."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._token: Optional[str] = None
        self._chronos_token: Optional[str] = None
        self._username: Optional[str] = None
        self._password: Optional[str] = None  # in-memory only for mid-run 401 refresh (G11)
        self._base_url: Optional[str] = os.getenv("CORE_HUB_URL", "https://localhost")
        self._use_ssl: Optional[bool] = True
        self._skip_verify: Optional[bool] = True
        self._enable_scheduling: bool = True
        self._create_tables: bool = True
        self.uploads: Dict[str, UploadedFile] = {}
        self.current_run: Optional[RunStatus] = None
        self._duplicate_in_progress: bool = False
        self._duplicate_cancel_requested: bool = False
        self._corehub_overview: Optional[Dict[str, Any]] = None
        # Which session this is: every login and logout starts another (see _install_token_refresh_locked).
        self._session_generation = 0
        # The 401 re-login of this session (see _install_token_refresh_locked), for the jobs it starts.
        self._refresh_fn: Optional[Callable[[], Optional[str]]] = None

    def _try_get_sdk_token(
        self,
        base_url: str,
        use_ssl: Optional[bool],
        skip_verify: Optional[bool],
    ) -> Optional[str]:
        """Try to obtain an SDK token with subject gluesync-bootstrapper for Chronos.

        Returns the SDK token on success, None on failure (falls back to user token).
        """
        try:
            import os as _os
            license_file = _os.getenv("GLUESYNC_LICENSE_FILE")
            if not license_file or not _os.path.exists(license_file):
                return None

            from utils.gluesync_sdk_client import get_token, initialize_gluesync_sdk

            # Set env vars for SDK initialization
            _os.environ["CORE_HUB_URL"] = base_url
            if use_ssl is not None:
                _os.environ["SSL_ENABLED"] = str(use_ssl)
            if skip_verify is not None:
                _os.environ["SSL_SKIP_VERIFY"] = str(skip_verify)
            _os.environ["GLUESYNC_MODULE_TAG"] = "gluesync-bootstrapper"

            initialize_gluesync_sdk()
            sdk_token = get_token()
            if sdk_token:
                return sdk_token
        except Exception:
            pass
        return None

    # Authentication -----------------------------------------------------
    def _write_token_file(
        self,
        token: str,
        base_url: str,
        use_ssl: Optional[bool],
        skip_verify: Optional[bool],
    ) -> None:
        """Write authentication credentials to a file for MCP server (stdio transport)."""
        try:
            # Write to project directory so stdio transport can find it without
            # relying on the HOME env var (which Claude Desktop doesn't pass).
            import os
            cwd = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            token_file = Path(cwd) / ".gluesync_mcp_token"
            # 0600 like admin_credentials.json — never world-readable bearer tokens.
            fd = os.open(str(token_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(f"{token}\n")
                f.write(f"{base_url}\n")
                if use_ssl is not None:
                    f.write(f"SSL_ENABLED={use_ssl}\n")
                if skip_verify is not None:
                    f.write(f"SSL_SKIP_VERIFY={skip_verify}\n")
            try:
                os.chmod(token_file, 0o600)
            except OSError:
                pass
        except Exception:
            # Silently fail - this is optional
            pass

    def _remove_token_file(self) -> None:
        """Remove the token file on logout."""
        try:
            import os
            cwd = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            token_file = Path(cwd) / ".gluesync_mcp_token"
            if token_file.exists():
                token_file.unlink()
        except Exception:
            # Silently fail
            pass

    def set_auth(
        self,
        token: str,
        base_url: str,
        *,
        use_ssl: Optional[bool] = None,
        skip_verify: Optional[bool] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
    ) -> None:
        with self._lock:
            self._session_generation += 1
            self._token = token
            self._base_url = base_url
            self._use_ssl = use_ssl
            self._skip_verify = skip_verify
            self._username = username
            self._password = password
            # Try to obtain an SDK token with subject _bootstrapper for Chronos calls.
            # Falls back to the user token if SDK is unavailable or no license file.
            self._chronos_token = self._try_get_sdk_token(base_url, use_ssl, skip_verify)
            # Write token to file for MCP server (stdio transport)
            self._write_token_file(token, base_url, use_ssl, skip_verify)
            self._install_token_refresh_locked()

    def clear_auth(self) -> None:
        with self._lock:
            self._session_generation += 1
            self._token = None
            self._chronos_token = None
            self._username = None
            self._password = None
            self._corehub_overview = None
            self._refresh_fn = None
            # Remove token file
            self._remove_token_file()
            clear_token_refresh()

    def _install_token_refresh_locked(self) -> None:
        """Register mid-run 401 re-login using the in-memory session password (G11)."""
        username = self._username or "admin"
        password = self._password
        generation = self._session_generation
        if not password:
            self._refresh_fn = None
            clear_token_refresh()
            return

        def _refresh() -> Optional[str]:
            new_token = make_password_login_refresh(
                username=username, passwords=[password]
            )()
            if not new_token:
                return new_token
            with self._lock:
                # A job keeps the re-login of the session that started it (session_job): when another login or a
                # logout has replaced that session meanwhile, the new token is the job's only, never the next
                # session's. Compared and set under the lock that login and logout take.
                if self._session_generation == generation:
                    self._token = new_token
                    # Keep MCP token file in sync for stdio tools.
                    if self._base_url:
                        self._write_token_file(
                            new_token, self._base_url, self._use_ssl, self._skip_verify
                        )
            return new_token

        self._refresh_fn = _refresh
        register_token_refresh(_refresh)
        reset_refreshed_token()

    @contextlib.contextmanager
    def session_job(self) -> Iterator[None]:
        """Pin the session, as it is now, for a job that runs in a worker thread.

        A job (a restore, an import, a validation, a preview, an entity run, and any other route that runs in a
        worker thread: the full backup export of POST /api/export/full-backup, the AI settings export, the GS1
        conversion and save) runs in a worker thread while the event loop keeps serving, logins and logouts included,
        and the login takes any Core Hub. Within this scope, and in
        the worker thread it awaits with ``run_in_threadpool`` (which runs in a copy of this context), ``token``,
        ``chronos_token``, ``base_url``, ``use_ssl`` and ``skip_verify`` are those of the session that started the
        job (``token`` as the job's own 401 re-login refreshed it), and the Core Hub client is pinned with them
        (commons.core_hub_job), the session's re-login included. So a login meanwhile is the next session's only:
        the job never sends its requests, the secrets it opened or its session's password to another Core Hub, nor
        another session's token to its own. Outside such a scope nothing changes. A scope within a scope keeps the
        outer pin.
        """
        if _JOB_SESSION.get() is not None:
            yield
            return
        with self._lock:
            session = _JobSession(self._token, self._chronos_token, self._base_url, self._use_ssl, self._skip_verify)
            refresh = self._refresh_fn
        with core_hub_job(session.base_url, use_ssl=session.use_ssl, skip_verify=session.skip_verify,
                          refresh=refresh):
            reset = _JOB_SESSION.set(session)
            try:
                yield
            finally:
                _JOB_SESSION.reset(reset)

    # Upload management --------------------------------------------------
    def register_upload(self, file_path: Path, name: str) -> str:
        file_id = uuid.uuid4().hex
        self.uploads[file_id] = UploadedFile(file_id=file_id, name=name, path=file_path)
        return file_id

    def get_upload_path(self, file_id: str) -> Optional[Path]:
        uploaded = self.uploads.get(file_id)
        return uploaded.path if uploaded else None

    # Run lifecycle ------------------------------------------------------
    def start_run(self) -> RunStatus:
        with self._lock:
            if self.current_run and self.current_run.status == "running":
                raise RuntimeError("A run is already in progress")
            run = RunStatus(run_id=uuid.uuid4().hex, status="running")
            self.current_run = run
            return run

    def append_log(
        self,
        run_id: str,
        message: str,
        *,
        level: str = "info",
        scope: str = "",
        ts: Optional[str] = None,
    ) -> None:
        """Append a plain log string (compat) and a structured logEntries row."""
        with self._lock:
            if not self.current_run or self.current_run.run_id != run_id:
                return
            entry = make_log_entry(message, level=level, scope=scope, ts=ts)
            self.current_run.log_entries.append(entry)
            self.current_run.logs.append(message)

    def finalize_run(self, run_id: str, status: str, error: Optional[str] = None,
                     summary: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            if not self.current_run or self.current_run.run_id != run_id:
                return
            self.current_run.status = status
            self.current_run.error = error
            if summary is not None:
                self.current_run.summary = summary

    def run_snapshot(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            if not self.current_run or self.current_run.run_id != run_id:
                return None
            return {
                "id": self.current_run.run_id,
                "status": self.current_run.status,
                "logs": list(self.current_run.logs),
                "logEntries": list(self.current_run.log_entries),
                "error": self.current_run.error,
                "summary": self.current_run.summary,
            }

    def current_run_snapshot(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            if not self.current_run:
                return None
            return {
                "id": self.current_run.run_id,
                "status": self.current_run.status,
                "logCount": len(self.current_run.logs),
                "error": self.current_run.error,
                "summary": self.current_run.summary,
            }

    def get_logs(self, run_id: str) -> Optional[List[str]]:
        with self._lock:
            if not self.current_run or self.current_run.run_id != run_id:
                return None
            return list(self.current_run.logs)

    def get_log_entries(self, run_id: str) -> Optional[List[Dict[str, Any]]]:
        with self._lock:
            if not self.current_run or self.current_run.run_id != run_id:
                return None
            return list(self.current_run.log_entries)

    def set_preferences(self, *, enable_scheduling: bool, create_tables: bool) -> None:
        with self._lock:
            self._enable_scheduling = enable_scheduling
            self._create_tables = create_tables

    def preferences(self) -> Dict[str, bool]:
        with self._lock:
            return {
                "enableScheduling": self._enable_scheduling,
                "createTables": self._create_tables,
            }

    # Core Hub overview --------------------------------------------------
    def set_corehub_overview(self, overview: Optional[Dict[str, Any]]) -> None:
        with self._lock:
            self._corehub_overview = overview

    def corehub_overview(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._corehub_overview

    # Duplicate pipeline coordination -----------------------------------
    def begin_duplicate(self) -> None:
        with self._lock:
            if self._duplicate_in_progress:
                raise RuntimeError("Duplicate already running")
            self._duplicate_in_progress = True
            self._duplicate_cancel_requested = False

    def end_duplicate(self) -> None:
        with self._lock:
            self._duplicate_in_progress = False
            self._duplicate_cancel_requested = False

    def request_duplicate_cancel(self) -> bool:
        with self._lock:
            if not self._duplicate_in_progress:
                return False
            self._duplicate_cancel_requested = True
            return True

    def is_duplicate_cancelled(self) -> bool:
        with self._lock:
            return self._duplicate_cancel_requested

    def duplicate_status(self) -> Dict[str, bool]:
        with self._lock:
            return {
                "inProgress": self._duplicate_in_progress,
                "cancelRequested": self._duplicate_cancel_requested,
            }

    # Accessors ----------------------------------------------------------
    # Within a job (see session_job) the session the job started with, else the current one.
    @property
    def token(self) -> Optional[str]:
        session = _JOB_SESSION.get()
        if session is not None:
            return current_core_hub_token(session.token)
        with self._lock:
            return self._token

    @property
    def chronos_token(self) -> Optional[str]:
        session = _JOB_SESSION.get()
        if session is not None:
            return session.chronos_token or self.token
        with self._lock:
            return self._chronos_token or self._token

    @property
    def base_url(self) -> Optional[str]:
        session = _JOB_SESSION.get()
        if session is not None:
            return session.base_url
        with self._lock:
            return self._base_url

    @property
    def use_ssl(self) -> Optional[bool]:
        session = _JOB_SESSION.get()
        if session is not None:
            return session.use_ssl
        with self._lock:
            return self._use_ssl

    @property
    def skip_verify(self) -> Optional[bool]:
        session = _JOB_SESSION.get()
        if session is not None:
            return session.skip_verify
        with self._lock:
            return self._skip_verify

    def snapshot(self) -> dict:
        with self._lock:
            run_snapshot = None
            if self.current_run is not None:
                run_snapshot = {
                    "id": self.current_run.run_id,
                    "status": self.current_run.status,
                    "logs": list(self.current_run.logs),
                    "logEntries": list(self.current_run.log_entries),
                    "error": self.current_run.error,
                    "summary": self.current_run.summary,
                }

            data = {
                "tokenPresent": self._token is not None,
                "baseUrl": self._base_url,
                "useSsl": self._use_ssl,
                "skipVerify": self._skip_verify,
                "enableScheduling": self._enable_scheduling,
                "createTables": self._create_tables,
                "corehubOverview": self._corehub_overview,
                "run": run_snapshot,
            }
            return data


state = AutomatorState()
"""Module-level singleton state."""
