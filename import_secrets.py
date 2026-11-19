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

"""How an import treats the secrets of a backup: the sealed ones (``enc:v1:``) and the ones its export left out.

A sealed secret is opened here only with the storage key given for the job (see ``utils.storage_key``): typed in the
web UI or sent in a request body by whoever has it, or resolved by the headless importer (``--storage-key-env``, else
the key configured on the Automator), which the operator who holds that key runs. The key configured on the Automator
never opens a sealed value on its own: anyone who can reach the Automator could have it open them and send the clear
values to a host of their choice (the web login takes any Core Hub, so neither the session nor its role can vouch for
the caller). One that does not open here goes to CoreHub as it is when CoreHub opens sealed secrets
(2.3.2 and later, for a SUPER_ADMIN): the agent credentials, the specific configuration, the SMTP password and the
OIDC client secret (its PUT /oidc/configuration opens it). Otherwise, and always for a Courier header value (CoreHub
does not open those yet: only the key does), it is treated as not exported:
it becomes the placeholder an export writes, so the import asks for it (agent overrides,
``GS_IMPORT_AGENT_PASSWORD_<TAG>``, the passwords of the Customize step) or refuses, naming the field and what to do.

A secret its export left out (``*******``, or CoreHub's ``<hidden>``) is any secret of CoreHub's rule
(``utils.sealed_secrets.write_secrets``): the TLS passwords, the connection string and the secrets of the specific
configuration as well as the password. None of them is ever sent to CoreHub as the secret itself.
"""

import re
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union

import corehub_seal
from courier_support import MASKED_HEADER_VALUE, status_of
from export_secrets import COURIER_HEADER_FIELD, OIDC_CLIENT_SECRET_FIELD, SMTP_PASSWORD_FIELD
from utils import sealed_secrets
from utils.sealed_secrets import (
    COREHUB_HIDDEN_SECRET,
    CUSTOM_CREDENTIALS,
    HOST_CREDENTIALS,
    MASKED_SECRET,
    SECRET_HOST_CREDENTIALS,
    SPECIFIC_CONFIGURATION,
    Location,
    Opener,
    SealedSecretError,
    is_masked,
    is_secret_value,
    is_sealed,
    sealed_values,
    write_secrets,
)
from utils.storage_key import StorageKey, configured_storage_key, given_storage_key

# The maps of an agent entry whose sealed values CoreHub opens on the credentials and specific configuration PUTs.
AGENT_SECTIONS = (HOST_CREDENTIALS, CUSTOM_CREDENTIALS, SPECIFIC_CONFIGURATION)
PASSWORD_FIELD = f"{HOST_CREDENTIALS}.password"
_COURIER_PREFIX = "courier."

# What became of a value sealed in the backup.
OPENED = "opened"  # opened here, with the storage key
PASSED = "passed"  # left sealed: CoreHub opens it
NOT_OPENED = "not-opened"  # nobody opens it: treated as not exported
_OUTCOMES = (OPENED, PASSED, NOT_OPENED)

# CoreHub was not asked whether it opens sealed secrets: there is no session (an offline analysis of a backup).
_NOT_ASKED = "not-asked"
# Whether a key is configured on the Automator was not looked up yet (it is, only to say why nothing opened).
_NOT_LOOKED_FOR = object()

# What CoreHub takes as "keep the SMTP password you have": its SMTP configuration requires the field, so a PUT that
# leaves it out is refused whole, and a blank one keeps the stored password.
SMTP_KEEP_STORED_PASSWORD = ""

_HOW_TO_GIVE_KEY = ("give the storage key of the Core Hub that made the backup with the import (the headless "
                    "importer, automator_app.import_backup, also takes it from --storage-key-env, GLUESYNC_STORAGE_KEY "
                    "or the storageKey of bootstrap-core-hub.json)")
HOW_TO_OPEN = f"{_HOW_TO_GIVE_KEY}, or import into a Core Hub 2.3.2 or later signed in as a SUPER_ADMIN"
_HOW_TO_GIVE_PASSWORD = ("give the password in the Customize step, agent_passwords, passwordRef or "
                         "GS_IMPORT_AGENT_PASSWORD_<TAG>")
_HOW_TO_GIVE_SECRETS = ("write {which} secrets into agents-config.yaml (custom credentials also through the "
                        "customHostCredentials of the agent overrides)")
HOW_TO_GIVE = f"{_HOW_TO_GIVE_PASSWORD}, and {_HOW_TO_GIVE_SECRETS.format(which='the other')}"
_SEALED_REFUSAL = re.compile(r"sealed|does not open", re.IGNORECASE)
_MAX_REASON = 300


class SealedSecretRefused(RuntimeError):
    """CoreHub refused a sealed secret it was sent: one that does not open there, or from a user who is not a
    SUPER_ADMIN. The message names the field and what to do, never a secret."""


def is_not_exported(value: Any) -> bool:
    """Whether ``value`` stands for a secret an export left out: a run of asterisks, or CoreHub's ``<hidden>``."""
    return isinstance(value, str) and (is_masked(value.strip()) or value == COREHUB_HIDDEN_SECRET)


def _leaves(node: Any, path: str) -> Iterator[Tuple[str, Any]]:
    """Every value under ``node`` that is not a map or a list, with its field path."""
    if isinstance(node, dict):
        items: Any = node.items()
    elif isinstance(node, list):
        items = enumerate(node)
    else:
        yield path, node
        return
    for key, value in items:
        yield from _leaves(value, f"{path}.{key}")


def not_exported_fields(entry: Any) -> List[str]:
    """The field paths of the secrets of an agent entry that its export left out (masked or ``<hidden>``): every
    secret of CoreHub's rule, and any such value of the custom credentials (the Automator's rule before it)."""
    if not isinstance(entry, dict):
        return []
    found: List[str] = []

    def note(field: str, text: str) -> str:
        if is_not_exported(text):
            found.append(field)
        return text

    write_secrets(entry, note)
    for field, value in _leaves(entry.get(CUSTOM_CREDENTIALS), CUSTOM_CREDENTIALS):
        if is_not_exported(value) and field not in found:
            found.append(field)
    return found


def _dropped(key: str, value: Any) -> bool:
    return is_not_exported(value) and is_secret_value(key, value)


def _without_in_map(values: Dict[Any, Any]) -> Dict[Any, Any]:
    return {key: _without_in_value(str(key), value) for key, value in values.items() if not _dropped(str(key), value)}


def _without_in_value(key: str, value: Any) -> Any:
    if isinstance(value, dict):
        return _without_in_map(value)
    if isinstance(value, list):
        return [_without_in_value(key, item) for item in value if not _dropped(key, item)]
    return value


def without_not_exported(values: Any, section: str) -> Dict[str, Any]:
    """A copy of the host credentials or of the specific configuration of an agent without the secrets its export
    left out: CoreHub would store the placeholder as the secret itself."""
    if not isinstance(values, dict):
        return {}
    if section == HOST_CREDENTIALS:
        return {key: value for key, value in values.items()
                if not (key in SECRET_HOST_CREDENTIALS and is_not_exported(value))}
    return _without_in_map(values)


def _dicts(items: Any) -> List[Dict[str, Any]]:
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _endpoints(courier: Any) -> Iterator[Dict[str, Any]]:
    collections = courier.get("collections") if isinstance(courier, dict) else None
    for collection in _dicts(collections):
        yield from _dicts(collection.get("endpoints"))


def _sealed_headers(courier: Any) -> Iterator[Tuple[str, Location, str, str]]:
    """Every sealed outbound header value of a ``courier`` block: its field path, where it sits, the value and what
    to call it in a message. The index is the header's in its endpoint's list, as the export seals it."""
    for endpoint in _endpoints(courier):
        headers = endpoint.get("headers")
        for index, header in enumerate(headers if isinstance(headers, list) else []):
            value = header.get("valueTemplate") if isinstance(header, dict) else None
            if is_sealed(value):
                label = f"header {header.get('name')!r} of endpoint {endpoint.get('name')!r}"
                yield COURIER_HEADER_FIELD.format(index=index), (header, "valueTemplate"), value, label


def agent_label(entry: Dict[str, Any]) -> str:
    return f"{entry.get('agentType')} agent {entry.get('agentTag') or entry.get('agentId') or '?'}"


AgentRef = Tuple[str, str, str]


class SealedImport:
    """The sealed secrets of one import job: opened here, passed on to CoreHub, or not opened (then treated as not
    exported). CoreHub is asked whether it opens them only when a value does not open here, and only once.

    Each value is tried with the key given for the job (``storage_key``) and with no other: the key configured on the
    Automator opens nothing unless the caller gives it for the job, as only the headless importer does (see the
    module).

    ``registry`` (``import_plan.SECRETS``) hides the storage key and every secret opened here from the logs while
    the job runs: the caller discards this object from it at the end.
    """

    def __init__(self, token: Optional[str], storage_key: Union[str, StorageKey, None] = None, fetch: Any = None,
                 registry: Any = None):
        self._token = token
        self._fetch = fetch
        self._registry = registry
        self._given = given_storage_key(storage_key)
        self._crypto = sealed_secrets.crypto_available()
        # The opener of the given key, made when a value is first tried; whether a key is configured, looked up only
        # to say why nothing opened (neither its text nor where it is is kept here).
        self._opener: Optional[Opener] = None
        self._configured: Any = _NOT_LOOKED_FOR
        self._support: Optional[str] = None
        self._opened: List[str] = []
        self._agents: Dict[AgentRef, Dict[str, List[str]]] = {}
        # What the job should tell the user about the sealed values it could not restore (never a failure).
        self.warnings: List[str] = []
        self._register()

    def _register(self) -> None:
        if self._registry is not None:
            keys = [self._given.value] if self._given is not None else []
            self._registry.add(self, keys + self._opened)

    # --- opening -------------------------------------------------------------------------------------------------

    def _key_opener(self) -> Optional[Opener]:
        """The opener of the key given for the job; None without one, or without AES-GCM."""
        if self._given is None or not self._crypto:
            return None
        if self._opener is None:
            self._opener = Opener(self._given.value)
        return self._opener

    def open_value(self, value: str, field: str) -> Optional[str]:
        """The secret the sealed ``value`` holds at ``field`` when the key given for the job opens it; else None."""
        opener = self._key_opener()
        if opener is None:
            return None
        try:
            clear = opener.open(value, field)
        except SealedSecretError:
            return None
        self._opened.append(clear)
        self._register()
        return clear

    def corehub_opens(self) -> bool:
        """Whether CoreHub opens the sealed values it receives (asked once, and only with a session)."""
        if self._support is None:
            self._support = corehub_seal.seal_support(self._token, fetch=self._fetch) if self._token else _NOT_ASKED
        return self._support == corehub_seal.SEALS

    def _has_configured_key(self) -> bool:
        """Whether a key is configured on the Automator, for a message only: it opens nothing here."""
        if self._configured is _NOT_LOOKED_FOR:
            self._configured = configured_storage_key() is not None
        return bool(self._configured)

    def _no_key_reason(self) -> str:
        if not self._has_configured_key():
            return "the Automator has no storage key"
        # Never where the key is configured: anyone who can reach the Automator reads this message.
        return ("no storage key was given with the import (a key configured on the Automator is used only by the "
                "headless importer: give the key with the import)")

    def _local_reason(self) -> str:
        if self._given is None:
            return self._no_key_reason()
        if not self._crypto:
            return "this build of the Automator cannot open sealed secrets (the 'cryptography' package is missing)"
        return (f"they do not open with the storage key from {self._given.source} (the key of another Core Hub, or "
                "an edited value)")

    def _corehub_reason(self) -> str:
        self.corehub_opens()
        return {
            _NOT_ASKED: "Core Hub was not asked (no session)",
            corehub_seal.SEALS: "Core Hub opens them",
            corehub_seal.NOT_SUPER_ADMIN: "Core Hub opens them only for a SUPER_ADMIN",
            corehub_seal.UNREACHABLE: ("Core Hub could not be asked whether it opens them (it could not be reached, "
                                       "or answered with an error: see the log; import again)"),
        }.get(str(self._support), "this Core Hub cannot open them (it needs Gluesync 2.3.2 or later)")

    def why_not_opened(self, by_corehub: bool = True) -> str:
        """Why a sealed value was not opened: here, and (``by_corehub``) by CoreHub."""
        reason = self._local_reason()
        return f"{reason}, and {self._corehub_reason()}" if by_corehub else reason

    # --- agents --------------------------------------------------------------------------------------------------

    @staticmethod
    def agent_ref(entry: Dict[str, Any]) -> AgentRef:
        return (str(entry.get("agentType") or "").upper(), str(entry.get("agentTag") or ""),
                str(entry.get("agentId") or entry.get("id") or ""))

    def open_agents(self, agents: Any) -> None:
        """Settles in place every sealed value of the agent entries of agents-config.yaml: opened, left sealed for
        CoreHub, or replaced by the placeholder of a secret that was not exported."""
        for entry in agents if isinstance(agents, list) else []:
            if isinstance(entry, dict):
                self._open_agent(entry)

    def _open_agent(self, entry: Dict[str, Any]) -> None:
        record = self._agents.setdefault(self.agent_ref(entry), {outcome: [] for outcome in _OUTCOMES})
        for section in AGENT_SECTIONS:
            for field, location, value in list(sealed_values(entry.get(section), section)):
                record[self._settle(location, value, field, MASKED_SECRET)].append(field)
        for field, location, value, label in list(_sealed_headers(entry.get("courier"))):
            outcome = self._settle(location, value, field, MASKED_HEADER_VALUE, by_corehub=False)
            record[outcome].append(field)
            if outcome == NOT_OPENED:
                self.warnings.append(self._header_warning(entry, label, field))

    def _settle(self, location: Location, value: str, field: str, mask: str, by_corehub: bool = True) -> str:
        container, key = location
        clear = self.open_value(value, field)
        if clear is not None:
            container[key] = clear
            return OPENED
        if by_corehub and self.corehub_opens():
            return PASSED
        container[key] = mask
        return NOT_OPENED

    def _header_warning(self, entry: Dict[str, Any], label: str, field: str) -> str:
        return (f"{agent_label(entry)}: the Courier {label} ({field}) is sealed and was not opened "
                f"({self.why_not_opened(by_corehub=False)}; Core Hub does not open Courier header values): it is "
                f"sent masked ({MASKED_HEADER_VALUE}), so Core Hub keeps the value it has or refuses the endpoint. "
                f"To restore it, {_HOW_TO_GIVE_KEY}, or enter the value.")

    def outcome(self, entry: Dict[str, Any], field: str) -> Optional[str]:
        """OPENED, PASSED or NOT_OPENED for a field of an agent entry that was sealed in the backup; else None."""
        record = self._agents.get(self.agent_ref(entry), {})
        return next((outcome for outcome, fields in record.items() if field in fields), None)

    def not_opened(self, entry: Dict[str, Any]) -> List[str]:
        """The connection secrets of an agent entry that were sealed and did not open (now not exported)."""
        fields = self._agents.get(self.agent_ref(entry), {}).get(NOT_OPENED, [])
        return [field for field in fields if not field.startswith(_COURIER_PREFIX)]

    def described(self, entry: Dict[str, Any], fields: List[str]) -> List[str]:
        """``fields`` of an agent entry, the ones that were sealed and did not open marked so."""
        sealed = set(self.not_opened(entry))
        return [f"{field} (sealed, not opened)" if field in sealed else field for field in fields]

    def summary(self) -> Optional[str]:
        """One line about the sealed connection secrets of the backup; None when it has none."""
        counts = {outcome: sum(1 for record in self._agents.values() for field in record[outcome]
                               if not field.startswith(_COURIER_PREFIX)) for outcome in _OUTCOMES}
        parts = []
        if counts[OPENED] and self._given is not None:
            parts.append(f"{counts[OPENED]} opened with the storage key from {self._given.source}")
        if counts[PASSED]:
            parts.append(f"{counts[PASSED]} left sealed for Core Hub to open")
        if counts[NOT_OPENED]:
            parts.append(f"{counts[NOT_OPENED]} not opened ({self.why_not_opened()}): treated as not exported")
        return f"Sealed secrets of the backup: {'; '.join(parts)}" if parts else None


def _agent_line(entry: Dict[str, Any], fields: List[str], unopened: List[str]) -> str:
    """``label: masked fields; sealed fields (sealed, not opened)``."""
    parts = []
    masked = [field for field in fields if field not in unopened]
    if masked:
        parts.append(", ".join(masked))
    if unopened:
        parts.append(f"{', '.join(unopened)} (sealed, not opened)")
    return f"{agent_label(entry)}: {'; '.join(parts)}"


def _how_to_give(fields: List[str]) -> str:
    """What to do about the masked ``fields`` (of every agent): the password has channels of its own."""
    has_password = PASSWORD_FIELD in fields
    hows = [_HOW_TO_GIVE_PASSWORD] if has_password else []
    if any(field != PASSWORD_FIELD for field in fields):
        hows.append(_HOW_TO_GIVE_SECRETS.format(which="the other" if has_password else "the"))
    return ", and ".join(hows)


def not_exported_message(agents: List[Any], sealed: Optional[SealedImport]) -> str:
    """Which secrets of ``agents`` the backup does not hold, and what to do, for a refusal of the import."""
    lines: List[str] = []
    all_fields: List[str] = []
    sealed_left = False
    for entry in agents:
        fields = not_exported_fields(entry)
        if not fields:
            continue
        not_opened = sealed.not_opened(entry) if sealed is not None else []
        unopened = [field for field in fields if field in not_opened]
        lines.append(_agent_line(entry, fields, unopened))
        all_fields.extend(fields)
        sealed_left = sealed_left or bool(unopened)
    if not lines:
        return ""
    message = f"not exported in the backup (masked): {'; '.join(lines)}. To import, {_how_to_give(all_fields)}."
    if sealed_left:
        message += f" The sealed ones were not opened: {sealed.why_not_opened()}; to restore them, {HOW_TO_OPEN}."
    return message


def smtp_payload(payload: Dict[str, Any], sealed: SealedImport) -> Tuple[Dict[str, Any], Optional[str]]:
    """The SMTP settings to send CoreHub, and a warning when their password is not restored.

    A password the export left out (or none) is sent blank, so CoreHub keeps the one it has: never left out, which
    CoreHub refuses with the whole configuration. A sealed one is opened here, or sent as it is to a CoreHub that opens
    it, or else sent blank as well, with the warning.
    """
    written = dict(payload)
    password = written.get("password")
    if password in (None, "") or is_not_exported(password):
        written["password"] = SMTP_KEEP_STORED_PASSWORD
        return written, None
    if not is_sealed(password):
        return written, None
    clear = sealed.open_value(password, SMTP_PASSWORD_FIELD)
    if clear is not None:
        written["password"] = clear
        return written, None
    if sealed.corehub_opens():
        return written, None
    written["password"] = SMTP_KEEP_STORED_PASSWORD
    return written, (f"The SMTP password ({SMTP_PASSWORD_FIELD}) is sealed and was not opened "
                     f"({sealed.why_not_opened()}): it was not restored, Core Hub keeps the password it has. "
                     f"To restore it, {HOW_TO_OPEN}, or enter it in Core Hub.")


def oidc_payload(payload: Dict[str, Any], sealed: Optional[SealedImport]) -> Tuple[Dict[str, Any], Optional[str]]:
    """The OIDC configuration to send CoreHub, and a warning when its client secret is not restored.

    A client secret the export left out (blank, masked) is sent blank: CoreHub keeps the one it has. A sealed one is
    opened here, or sent as it is to a CoreHub that opens it, or else sent blank as well, with the warning.
    """
    written = dict(payload)
    secret = written.get("clientSecret")
    if is_not_exported(secret):
        written["clientSecret"] = ""
        return written, None
    if not is_sealed(secret):
        return written, None
    clear = sealed.open_value(secret, OIDC_CLIENT_SECRET_FIELD) if sealed is not None else None
    if clear is not None:
        written["clientSecret"] = clear
        return written, None
    if sealed is not None and sealed.corehub_opens():
        return written, None
    written["clientSecret"] = ""
    why = sealed.why_not_opened() if sealed is not None else "no storage key was tried"
    return written, (f"The OIDC client secret ({OIDC_CLIENT_SECRET_FIELD}) is sealed and was not opened ({why}): it "
                     "was not restored, Core Hub keeps the client secret it has (a Core Hub without one refuses the "
                     f"configuration). To restore it, {HOW_TO_OPEN}, or enter it in Core Hub.")


def sealed_fields(*parts: Tuple[Any, str]) -> List[str]:
    """The field paths of the sealed values of each ``(node, path)`` of a request body."""
    return [field for node, path in parts for field, _, _ in sealed_values(node, path)]


def _answer_text(response: Any) -> str:
    try:
        body = response.json()
    except Exception:  # pylint: disable=broad-except  # not JSON: CoreHub's text as it is
        body = None
    if isinstance(body, dict) and (body.get("exceptionMessage") or body.get("message")):
        return str(body.get("exceptionMessage") or body.get("message"))
    return str(getattr(response, "text", "") or "")


def core_hub_reason(error: BaseException) -> str:
    """What CoreHub said when it refused a request: the ``exceptionMessage`` of its answer, else its text, else the
    error's own text."""
    seen = set()
    current: Optional[BaseException] = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        response = getattr(current, "response", None)
        if response is not None:
            return _answer_text(response)
        current = current.__cause__ or current.__context__
    return str(error)


def refusal(error: BaseException, fields: List[str], subject: str) -> Optional[SealedSecretRefused]:
    """A clear error for CoreHub's refusal of the sealed ``fields`` it was sent for ``subject``; None when nothing
    sealed was sent or ``error`` is about something else."""
    if not fields:
        return None
    reason = " ".join(core_hub_reason(error).split()).rstrip(".")[:_MAX_REASON]
    named = [field for field in fields if field in reason]
    status = status_of(error)
    if status == 403:
        return SealedSecretRefused(
            f"Core Hub refused the sealed secret(s) {', '.join(named or fields)} of {subject}: only a SUPER_ADMIN may "
            f"send sealed secrets. Sign in as a SUPER_ADMIN, {_HOW_TO_GIVE_KEY}, or supply the value(s)")
    if status == 400 and (named or _SEALED_REFUSAL.search(reason)):
        return SealedSecretRefused(
            f"Core Hub could not open the sealed secret(s) {', '.join(named or fields)} of {subject} ({reason}). "
            f"To restore them, {_HOW_TO_GIVE_KEY}, or supply the value(s)")
    return None
