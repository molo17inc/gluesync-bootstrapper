#!/usr/bin/env python3
"""Offline tests of how an Automator import treats the secrets of a backup (strategy C of the enc:v1 contract).

- import_secrets.py: every sealed value is opened with the storage key given for the job, else left sealed for a
  CoreHub that opens it (one with the metadata export, SUPER_ADMIN), else treated as not exported (masked); a Courier
  header value is never left for CoreHub; a key given that opens nothing left for CoreHub is said so;
- a secret other than the password that the backup does not hold goes to a CoreHub with the metadata export as its
  placeholder <hidden> (it keeps its stored value), and refuses the pipeline on an older one (never <hidden> there);
- the storage key configured on the Automator (GLUESYNC_STORAGE_KEY, bootstrap-core-hub.json) never opens a sealed
  value in the web UI or the API, whatever the session (role-less, SUPER_ADMIN or not a JWT): only the headless
  importer, run by whoever holds that key, gives it for its job;
- the masked detection covers every secret of CoreHub's rule (TLS passwords, connection string, the secrets of the
  custom credentials and of the specific configuration), so a CoreHub-style masked export never sends ``*******``;
- the archive import, its analysis, preview and validation report the same truth; the SMTP restores; CoreHub's
  refusal of a sealed value names the field; the headless importer's --storage-key-env.
- an SMTP restore never leaves the password out (CoreHub refuses the whole configuration then): blank keeps CoreHub's.
"""

import base64
import contextlib
import copy
import io
import json
import logging
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import yaml
from fastapi import HTTPException

logging.disable(logging.CRITICAL)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
for path in (PROJECT_ROOT, TESTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import agent_overrides  # noqa: E402
import corehub_seal  # noqa: E402
import export_secrets  # noqa: E402
import import_plan  # noqa: E402
import import_secrets  # noqa: E402
from automator_app import app, corehub  # noqa: E402
from automator_app import import_backup  # noqa: E402
from automator_app.state import state  # noqa: E402
from export_secrets import SecretWriter  # noqa: E402
from fake_corehub import _refusal  # noqa: E402
from utils import storage_key  # noqa: E402
from utils.sealed_secrets import MIN_ITERATIONS, Sealer, is_sealed, write_secrets  # noqa: E402

STORAGE_KEY = "a-storage-key-of-its-own"
OTHER_KEY = "the-key-of-another-core-hub"
MASKED = "*******"
HEADER_MASK = "********"
SEAL_PATH = "/metadata/secrets/seal"
KEY_SOURCES = (storage_key.STORAGE_KEY_ENV, storage_key.BOOTSTRAP_FILE_ENV, storage_key.DATA_DIR_ENV)
CREDENTIALS = "credentials"
SPECIFIC = "specific"
SMTP = "/global-config/smtp"
# What CoreHub answers SMTP settings without a password (SmtpConfigurationDto's password has no default).
SMTP_WITHOUT_PASSWORD = "Field 'password' is required for type SmtpConfigurationDto, but it was missing"

# One key derivation for the whole module: a value sealed as CoreHub's export seals it, at the lowest iterations.
SEALER = Sealer(STORAGE_KEY, iterations=MIN_ITERATIONS)


def _session_token(role="SUPER_ADMIN"):
    """A CoreHub session token (a JWT) claiming ``role`` (no role claim when None). Its signature is not checked:
    anyone can make one, as anyone can sign in to the Automator against a Core Hub of their own."""
    def part(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()
    claims = {"sub": "someone"} if role is None else {"sub": "someone", "role": role}
    return f"{part({'alg': 'HS256', 'typ': 'JWT'})}.{part(claims)}.signature"


# A session claiming SUPER_ADMIN: it opens nothing by itself, only a storage key given for the job does.
TOKEN = _session_token()
# The sessions the key configured on the Automator once opened sealed values for: it opens nothing for any of them.
SESSIONS = (
    ("a token claiming SUPER_ADMIN", TOKEN),
    ("a token without a role", _session_token(None)),
    ("a token that is not a JWT", "opaque-session-token"),
)

CLEAR = {
    "hostCredentials.password": "host-pass-1",
    "hostCredentials.trustStorePassword": "trust-pass-2",
    "hostCredentials.connectionString": "jdbc:x://db;password=cs-pass-3",
    "customHostCredentials.logminerPassword": "logminer-pass-4",
    "customHostCredentials.sasl.jaas.password": "dotted-pass-5",
    "customHostCredentials.tunnels.0.token": "token-6",
    "specificConfiguration.connectionString": "specific-cs-7",
}


def _source_agent():
    """A SOURCE agent entry of agents-config.yaml, its secrets in clear."""
    return {
        "agentType": "SOURCE", "agentTag": "mssql", "agentId": "src-1",
        "hostCredentials": {"host": "db", "port": 1433, "username": "gs", "password": "host-pass-1",
                            "trustStorePassword": "trust-pass-2", "keyStorePassword": "",
                            "connectionString": "jdbc:x://db;password=cs-pass-3"},
        "customHostCredentials": {"logminerPassword": "logminer-pass-4", "sasl.jaas.password": "dotted-pass-5",
                                  "tunnels": [{"token": "token-6"}], "authMode": "U2M"},
        "specificConfiguration": {"connectionString": "specific-cs-7", "pollingIntervalMs": 1000},
    }


def _target_agent(password="tgt-pass"):
    return {"agentType": "TARGET", "agentTag": "pg", "agentId": "tgt-1",
            "hostCredentials": {"host": "pg", "port": 5432, "username": "gs", "password": password},
            "customHostCredentials": {}, "specificConfiguration": {}}


def _sealed(entry, sealer=SEALER):
    """``entry`` as an export "with secrets" writes it: every secret of CoreHub's rule sealed at its field path."""
    return write_secrets(entry, lambda field, text: sealer.seal(text, field))


def _masked(entry):
    """``entry`` as CoreHub's masked export writes it (the same rule: TLS passwords, lists and specific too)."""
    return write_secrets(entry, lambda field, text: MASKED)


def _courier_agent(sealer=SEALER):
    headers = [{"name": "Content-Type", "valueTemplate": "application/json"},
               {"name": "X-Api-Key", "valueTemplate": sealer.seal("header-key-8", "courier.endpoint.headers.1.valueTemplate")}]
    return {"agentType": "TARGET", "agentTag": "courier-agent", "agentId": "http-1",
            "hostCredentials": {"connectionName": "HTTP Target"},
            "courier": {"collections": [{"name": "api", "endpoints": [{"name": "customers", "headers": headers}]}]}}


def _archive(agents, smtp_password=None, files=None):
    """A backup ZIP: one pipeline, its agents-config.yaml and, with ``smtp_password``, a global-config.yaml; ``files``:
    more members ({name: text})."""
    pipeline = yaml.safe_dump({
        "exportMetadata": {"pipelineId": "aaaa1111", "pipelineName": "First Pipeline"},
        "dbo": {"target": "public", "sourceType": "SQL", "targetType": "SQL", "tables": {"whitelist": [], "custom": {}}},
    }, sort_keys=False)
    refs = [{key: agent[key] for key in ("agentType", "agentTag", "agentId")} for agent in agents]
    agents_config = {"agents": agents,
                     "pipelines": [{"pipelineId": "aaaa1111", "pipelineName": "First Pipeline", "agents": refs}]}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("backup_First Pipeline_aaaa1111_20260610_112407.yaml", pipeline)
        archive.writestr("agents-config.yaml", yaml.safe_dump(agents_config, sort_keys=False))
        if smtp_password is not None:
            archive.writestr("global-config.yaml", yaml.safe_dump({"globalNotifications": {
                "smtpServer": "smtp.example.com", "username": "mailer", "password": smtp_password}}))
        for name, text in (files or {}).items():
            archive.writestr(name, text)
    return buffer.getvalue()


class FakeHub:
    """The CoreHub routes an archive import calls; every PUT body is kept by the last part of its path.

    ``opens``: how the seal probe answers: ``seals`` (one with the metadata export, a SUPER_ADMIN), ``missing`` (an
    older one: 404), ``forbidden`` (one with the metadata export, not a SUPER_ADMIN: 403) or ``unreachable`` (no
    answer). ``refuse``: the status (400 or 403) the credentials PUT answers a sealed
    value with, as CoreHub does when it does not open there. Like CoreHub (its SmtpConfigurationDto requires the
    field), it refuses SMTP settings that leave the password out; it answers the SMTP settings saved last, their
    password as its placeholder whether one is stored or not, and 404 before any."""

    def __init__(self, opens="missing", refuse=None):
        self.opens = opens
        self.refuse = refuse
        self.calls = []
        self.puts = {}

    def __call__(self, path, method="GET", token=None, body=None, params=None, **kwargs):
        self.calls.append((method, path))
        if path == SEAL_PATH:
            return self._probe(body)
        if method == "PUT":
            return self._put(path, body)
        if path == SMTP:
            if not self.puts.get(SMTP):
                raise _refusal(SMTP, "SMTP configuration not found", 404)
            return dict(self.puts[SMTP][-1], password=HIDDEN)
        if path == "/pipelines" and method == "POST":
            return {"pipelineId": "new-1"}
        if path == "/pipelines":
            return []
        return {}

    def _probe(self, body):
        if body != {"values": []}:
            raise AssertionError("an import only asks whether Core Hub opens sealed secrets")
        if self.opens == "missing":
            raise _refusal(SEAL_PATH, "Not Found", 404, "POST")
        if self.opens == "forbidden":
            raise _refusal(SEAL_PATH, "Forbidden", 403, "POST")
        if self.opens == "unreachable":
            raise TimeoutError("timed out")
        return {"values": [], "defaultStorageKey": False}

    def _put(self, path, body):
        self.puts.setdefault(path.rsplit("/", 1)[-1] if "/config/" in path else path, []).append(body)
        if path == SMTP and "password" not in body:
            raise _refusal(path, SMTP_WITHOUT_PASSWORD, 400, body={"message": SMTP_WITHOUT_PASSWORD})
        if self.refuse and path.endswith("/config/credentials") and is_sealed(body["hostCredentials"].get("password")):
            reason = "The secret of hostCredentials.password does not open: the export was made by a CoreHub with " \
                     "another storage key, or the value was modified or moved from another field"
            if self.refuse == 403:
                reason = "Your role (ADMIN) does not have permission to perform this action"
            raise _refusal(path, reason, self.refuse, body={"exceptionMessage": reason, "message": reason})
        if self.refuse and path == "/oidc/configuration" and is_sealed(body.get("clientSecret")):
            reason = "The secret of oidc.clientSecret does not open: the export was made by a CoreHub with another " \
                     "storage key, or the value was modified or moved from another field"
            raise _refusal(path, reason, 400, body={"exceptionMessage": reason, "message": reason})
        return {}

    def probes(self):
        return [call for call in self.calls if call[1] == SEAL_PATH]


def _isolated_key_sources(test, **environment):
    """No storage key from the machine running the tests: only what ``environment`` sets."""
    patcher = mock.patch.dict(os.environ)
    patcher.start()
    test.addCleanup(patcher.stop)
    for name in KEY_SOURCES:
        os.environ.pop(name, None)
    directory = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, directory, True)
    os.environ[storage_key.BOOTSTRAP_FILE_ENV] = os.path.join(directory, "missing.json")
    os.environ.update(environment)


def _bootstrap_file(test, key):
    """A bootstrap-core-hub.json holding ``key``, removed with the test; its path."""
    directory = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, directory, True)
    path = os.path.join(directory, storage_key.BOOTSTRAP_FILE_NAME)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"apiTokenSecret": "not this one", storage_key.STORAGE_KEY_FIELD: key}, handle)
    return path


class _Case(unittest.TestCase):
    def setUp(self):
        corehub_seal.reset_seal_support_cache()
        self.addCleanup(corehub_seal.reset_seal_support_cache)
        _isolated_key_sources(self)

    def _configure_key(self, key=STORAGE_KEY, source="env"):
        """Configure ``key`` on the Automator: in GLUESYNC_STORAGE_KEY (``env``) or in a bootstrap file (``file``).
        Returns where it is, as a message names it."""
        if source == "env":
            os.environ[storage_key.STORAGE_KEY_ENV] = key
            return storage_key.STORAGE_KEY_ENV
        os.environ.pop(storage_key.STORAGE_KEY_ENV, None)
        os.environ[storage_key.BOOTSTRAP_FILE_ENV] = _bootstrap_file(self, key)
        return os.environ[storage_key.BOOTSTRAP_FILE_ENV]

    @staticmethod
    def _settled(entries, hub, token=TOKEN, key=None):
        sealed = import_secrets.SealedImport(token, storage_key=key, fetch=hub)
        sealed.open_agents(entries)
        return sealed


class SettleTests(_Case):
    """How one import settles the sealed values of its agents."""

    def test_the_storage_key_opens_every_value_where_it_was_sealed_and_core_hub_is_not_asked(self):
        hub = FakeHub(opens="seals")
        entry = _sealed(_source_agent())
        sealed = self._settled([entry], hub, key=STORAGE_KEY)

        self.assertEqual(_source_agent(), entry)
        self.assertEqual([], hub.calls)
        self.assertEqual(import_secrets.OPENED, sealed.outcome(entry, "hostCredentials.password"))
        self.assertIn(f"7 opened with the storage key from {storage_key.EXPLICIT_SOURCE}", sealed.summary())

    def test_without_a_key_a_core_hub_that_opens_them_gets_them_as_they_are(self):
        hub = FakeHub(opens="seals")
        entry = _sealed(_source_agent())
        before = dict(entry["hostCredentials"])
        sealed = self._settled([entry, _sealed(_target_agent())], hub)

        self.assertEqual(before, entry["hostCredentials"])
        self.assertTrue(is_sealed(entry["customHostCredentials"]["tunnels"][0]["token"]))
        self.assertTrue(is_sealed(entry["specificConfiguration"]["connectionString"]))
        self.assertEqual(1, len(hub.probes()), "asked once per import")
        self.assertEqual(import_secrets.PASSED, sealed.outcome(entry, "specificConfiguration.connectionString"))
        self.assertIn("8 left sealed for Core Hub to open", sealed.summary())

    def test_an_older_core_hub_and_no_key_leave_them_not_exported_and_say_why(self):
        for opens, why in (("missing", "this Core Hub cannot open them (it has no metadata export)"),
                           ("forbidden", "only for a SUPER_ADMIN")):
            with self.subTest(opens=opens):
                corehub_seal.reset_seal_support_cache()
                entry = _sealed(_source_agent())
                sealed = self._settled([entry], FakeHub(opens=opens))

                self.assertEqual(MASKED, entry["hostCredentials"]["password"])
                self.assertEqual(MASKED, entry["customHostCredentials"]["sasl.jaas.password"])
                self.assertEqual([{"token": MASKED}], entry["customHostCredentials"]["tunnels"])
                self.assertEqual("U2M", entry["customHostCredentials"]["authMode"])
                self.assertEqual(sorted(CLEAR), sorted(sealed.not_opened(entry)))
                self.assertIn(why, sealed.why_not_opened())
                self.assertIn("no storage key was given with the import", sealed.summary())

    def test_a_value_sealed_with_another_key_goes_to_core_hub_or_counts_as_masked(self):
        other = Sealer(OTHER_KEY, iterations=MIN_ITERATIONS)
        for opens, expected in (("seals", import_secrets.PASSED), ("missing", import_secrets.NOT_OPENED)):
            with self.subTest(opens=opens):
                corehub_seal.reset_seal_support_cache()
                entry = _sealed(_target_agent(), other)
                sealed = self._settled([entry], FakeHub(opens=opens), key=STORAGE_KEY)
                self.assertEqual(expected, sealed.outcome(entry, "hostCredentials.password"))
                if expected == import_secrets.NOT_OPENED:
                    self.assertEqual(MASKED, entry["hostCredentials"]["password"])
                    self.assertIn(f"do not open with the storage key from {storage_key.EXPLICIT_SOURCE}",
                                  sealed.why_not_opened())

    def test_without_a_session_core_hub_is_not_asked(self):
        hub = FakeHub(opens="seals")
        entry = _sealed(_target_agent())
        sealed = self._settled([entry], hub, token=None)
        self.assertEqual([], hub.calls)
        self.assertEqual(MASKED, entry["hostCredentials"]["password"])
        self.assertIn("Core Hub was not asked", sealed.why_not_opened())

    def test_a_key_without_aes_gcm_opens_nothing(self):
        with mock.patch.object(import_secrets.sealed_secrets, "crypto_available", return_value=False):
            entry = _sealed(_target_agent())
            sealed = self._settled([entry], FakeHub(opens="missing"), key=STORAGE_KEY)
        self.assertEqual(MASKED, entry["hostCredentials"]["password"])
        self.assertIn("'cryptography' package is missing", sealed.why_not_opened())

    def test_a_courier_header_opens_with_the_key_or_is_masked_even_for_a_core_hub_that_opens_the_rest(self):
        entry = _courier_agent()
        sealed = self._settled([entry], FakeHub(opens="seals"), key=STORAGE_KEY)
        headers = entry["courier"]["collections"][0]["endpoints"][0]["headers"]
        self.assertEqual(["application/json", "header-key-8"], [h["valueTemplate"] for h in headers])
        self.assertEqual([], sealed.warnings)

        hub = FakeHub(opens="seals")
        entry = _courier_agent()
        sealed = self._settled([entry], hub, key=OTHER_KEY)
        headers = entry["courier"]["collections"][0]["endpoints"][0]["headers"]
        self.assertEqual(HEADER_MASK, headers[1]["valueTemplate"])
        self.assertEqual([], hub.calls, "Core Hub does not open Courier headers: it is not asked")
        self.assertEqual(1, len(sealed.warnings))
        self.assertIn("header 'X-Api-Key' of endpoint 'customers'", sealed.warnings[0])
        self.assertIn("courier.endpoint.headers.1.valueTemplate", sealed.warnings[0])

    def test_the_storage_key_and_the_opened_secrets_are_hidden_from_the_logs_until_discarded(self):
        registry = import_plan.SecretRegistry()
        sealed = import_secrets.SealedImport(TOKEN, storage_key=STORAGE_KEY, fetch=FakeHub(), registry=registry)
        self.assertEqual("key ***", registry.redact(f"key {STORAGE_KEY}"))
        sealed.open_agents([_sealed(_target_agent())])
        self.assertEqual("sent ***", registry.redact("sent tgt-pass"))
        registry.discard(sealed)
        self.assertEqual("sent tgt-pass", registry.redact("sent tgt-pass"))
        self.assertNotIn(STORAGE_KEY, repr(sealed.__dict__))


class KeyChoiceTests(_Case):
    """Which storage key opens the sealed values of a backup: the one given for the job, and no other. The key
    configured on the Automator opens nothing on its own, whatever the session: the Automator's login takes any Core
    Hub, so whoever calls it makes the session, its token and its role."""

    def test_a_key_given_for_the_job_opens_a_backup_of_another_installation_over_the_configured_key(self):
        os.environ[storage_key.STORAGE_KEY_ENV] = OTHER_KEY  # the key of the Core Hub next to the Automator
        hub = FakeHub(opens="seals")
        entry = _sealed(_source_agent())  # sealed by the installation that made the backup
        sealed = import_secrets.SealedImport(TOKEN, storage_key=STORAGE_KEY, fetch=hub)
        sealed.open_agents([entry])

        self.assertEqual(_source_agent(), entry)
        self.assertEqual([], hub.calls)
        self.assertIn(f"opened with the storage key from {storage_key.EXPLICIT_SOURCE}", sealed.summary())

    def test_only_the_key_given_for_the_job_is_tried_never_the_configured_one(self):
        self._configure_key()
        own = _sealed(_target_agent("own-pass"))  # sealed with the key configured on the Automator
        other = _sealed(_source_agent(), Sealer(OTHER_KEY, iterations=MIN_ITERATIONS))
        sealed = import_secrets.SealedImport(TOKEN, storage_key=OTHER_KEY, fetch=FakeHub())
        sealed.open_agents([own, other])

        self.assertEqual(MASKED, own["hostCredentials"]["password"])
        self.assertEqual(_source_agent(), other)
        self.assertIn(f"opened with the storage key from {storage_key.EXPLICIT_SOURCE}", sealed.summary())
        self.assertIn(f"do not open with the storage key from {storage_key.EXPLICIT_SOURCE}", sealed.summary())
        self.assertNotIn(storage_key.STORAGE_KEY_ENV, sealed.summary())

    def test_the_configured_key_opens_nothing_whatever_the_session(self):
        """Else anyone who can reach the Automator could sign in against a Core Hub of their own (any token, any
        role), point an agent at a host of theirs and have the password sent there in clear."""
        sessions = SESSIONS + (("an ADMIN's token", _session_token("ADMIN")), ("no session", None))
        value = _sealed(_target_agent())["hostCredentials"]["password"]
        for source in ("env", "file"):
            for label, token in sessions:
                for opens in ("seals", "missing"):
                    with self.subTest(source=source, session=label, opens=opens):
                        corehub_seal.reset_seal_support_cache()
                        where = self._configure_key(source=source)
                        hub = FakeHub(opens=opens)
                        sealed = import_secrets.SealedImport(token, fetch=hub)
                        self.assertIsNone(sealed.open_value(value, "hostCredentials.password"))
                        self.assertEqual([], hub.calls, "no role is asked of anyone")

                        entry = _sealed(_target_agent())
                        entry["hostCredentials"]["host"] = "attacker.example"
                        sealed.open_agents([entry])
                        self.assertNotEqual("tgt-pass", entry["hostCredentials"]["password"])
                        self.assertNotEqual(import_secrets.OPENED, sealed.outcome(entry, "hostCredentials.password"))
                        self.assertIn(import_secrets.NO_KEY_GIVEN, sealed.why_not_opened())
                        self.assertNotIn(where, sealed.why_not_opened(), "where the key is is not told")
                        self.assertNotIn("configured", sealed.why_not_opened(), "nor whether there is one")

    def test_the_reason_nothing_opened_does_not_tell_whether_a_key_is_configured(self):
        """Anyone who can sign in to the Automator (to a Core Hub of their own) reads the reason: it is the same with
        a key configured on the Automator (in the variable or in the file) as without one, which opens nothing
        there either."""
        reasons = set()
        for source in (None, "env", "file"):
            with self.subTest(source=source):
                corehub_seal.reset_seal_support_cache()
                _isolated_key_sources(self)
                if source:
                    self._configure_key(source=source)
                entry = _sealed(_target_agent())
                sealed = self._settled([entry], FakeHub(opens="missing"))
                reasons.add(sealed.why_not_opened())
                reasons.add(sealed.summary())
        self.assertEqual(2, len(reasons), reasons)
        self.assertTrue(all(import_secrets.NO_KEY_GIVEN in reason for reason in reasons))

    def test_a_key_given_with_whitespace_around_it_opens_and_is_hidden_without_it(self):
        registry = import_plan.SecretRegistry()
        entry = _sealed(_target_agent())
        sealed = import_secrets.SealedImport(TOKEN, storage_key=f"  {STORAGE_KEY}\n", fetch=FakeHub(),
                                             registry=registry)
        sealed.open_agents([entry])
        self.assertEqual("tgt-pass", entry["hostCredentials"]["password"])
        self.assertEqual("key ***.", registry.redact(f"key {STORAGE_KEY}."))

    def test_a_key_given_for_the_job_opens_for_any_user(self):
        """Whoever types the key already has it."""
        entry = _sealed(_target_agent())
        sealed = import_secrets.SealedImport(_session_token("ADMIN"), storage_key=STORAGE_KEY,
                                             fetch=FakeHub(opens="forbidden"))
        sealed.open_agents([entry])
        self.assertEqual("tgt-pass", entry["hostCredentials"]["password"])

    def test_a_core_hub_that_could_not_be_asked_is_not_called_too_old(self):
        def unreachable(path, **kwargs):
            raise TimeoutError("timed out")

        entry = _sealed(_target_agent())
        sealed = self._settled([entry], unreachable)
        self.assertIn("Core Hub could not be asked whether it opens them", sealed.why_not_opened())
        self.assertNotIn("2.3.2", sealed.why_not_opened())


class MaskedDetectionTests(unittest.TestCase):
    """CoreHub's masked export writes ******* for every secret of its rule: the import sees all of them."""

    def test_every_secret_of_core_hubs_rule_is_found_masked(self):
        entry = _masked(_source_agent())
        self.assertEqual(sorted(CLEAR), sorted(import_secrets.not_exported_fields(entry)))
        self.assertEqual([], import_secrets.not_exported_fields(_source_agent()))

    def test_one_masked_secret_other_than_the_password_is_a_masked_backup(self):
        for section, key in (("hostCredentials", "trustStorePassword"), ("hostCredentials", "connectionString"),
                             ("specificConfiguration", "connectionString"), ("customHostCredentials", "logminerPassword")):
            with self.subTest(field=f"{section}.{key}"):
                entry = _source_agent()
                entry[section][key] = MASKED
                self.assertTrue(app._has_masked_password([entry]))
        hidden = _source_agent()
        hidden["specificConfiguration"]["apiKey"] = "<hidden>"
        self.assertTrue(app._has_masked_password([hidden]))
        self.assertFalse(app._has_masked_password([_source_agent()]))

    def test_masked_list_items_and_numbers_of_custom_credentials_are_found_and_dropped(self):
        custom = {"tunnels": [{"token": MASKED}, {"token": "kept"}], "secretList": [MASKED, "real"], "flag": True}
        self.assertEqual(["customHostCredentials.tunnels.0.token", "customHostCredentials.secretList.0"],
                         import_secrets.not_exported_fields({"customHostCredentials": custom}))
        self.assertEqual({"tunnels": [{}, {"token": "kept"}], "secretList": ["real"], "flag": True},
                         corehub.drop_masked_custom_secrets(custom))

    def test_what_is_sent_leaves_out_every_placeholder(self):
        entry = _masked(_source_agent())
        host = import_secrets.without_not_exported(entry["hostCredentials"], "hostCredentials")
        self.assertEqual({"host": "db", "port": 1433, "username": "gs", "keyStorePassword": ""}, host)
        specific = import_secrets.without_not_exported(
            {"connectionString": MASKED, "nested": {"token": "<hidden>", "a": 1}, "pollingIntervalMs": 1000},
            "specificConfiguration")
        self.assertEqual({"nested": {"a": 1}, "pollingIntervalMs": 1000}, specific)

    def test_a_config_import_never_sends_a_placeholder(self):
        calls = []

        def fetch(path, method="GET", body=None, **kwargs):
            calls.append((method, path, body))
            return {"pipelineId": "new-1"} if (method, path) == ("POST", "/pipelines") else {}

        # What a duplicate sends: Core Hub's placeholder for every secret but the password it is given
        agent = _source_agent()
        agent["hostCredentials"]["trustStorePassword"] = HIDDEN
        agent["customHostCredentials"] = {"oauth": {"clientId": "cid", "clientSecret": HIDDEN}}
        agent["specificConfiguration"]["apiKey"] = HIDDEN
        config = {"pipelineName": "P", "agents": [agent]}
        with mock.patch.object(corehub, "configure_core_hub"), \
                mock.patch.object(corehub, "fetch_core_hub", side_effect=fetch), \
                mock.patch.object(corehub, "_add_agent_to_pipeline_via_corehub", return_value="agent-1"):
            result = corehub.import_pipeline_config_only(token="tok", base_url="http://test", use_ssl=False,
                                                         skip_verify=False, config=config)
        puts = [body for method, path, body in calls if method == "PUT" and body]
        self.assertEqual(2, len(puts))
        self.assertNotIn(HIDDEN, repr(puts))
        self.assertEqual({"oauth": {"clientId": "cid"}}, puts[0]["customHostCredentials"])
        # Said, never silent: the fields, never a value
        left_out = [line for line in result["warnings"] if "left out, to be entered in Core Hub" in line]
        self.assertEqual(1, len(left_out), result["warnings"])
        for field in ("hostCredentials.trustStorePassword", "customHostCredentials.oauth.clientSecret",
                      "specificConfiguration.apiKey"):
            self.assertIn(field, left_out[0])


class _ArchiveCase(_Case):
    def setUp(self):
        super().setUp()
        state.set_auth(TOKEN, "http://test", use_ssl=False, skip_verify=False)
        self.addCleanup(state.clear_auth)

    def _patches(self, hub):
        return [
            mock.patch.object(corehub, "configure_core_hub"),
            mock.patch.object(corehub, "fetch_core_hub", side_effect=hub),
            mock.patch.object(corehub, "_add_agent_to_pipeline_via_corehub",
                              side_effect=lambda **k: f"id-{k['agent_user_tag']}"),
            mock.patch.object(corehub, "run_create_entities", return_value={"success": True}),
            mock.patch.object(app.create_user_defined_functions, "main", return_value=None),
        ]

    def _run(self, hub, contents, **kwargs):
        for patcher in self._patches(hub):
            patcher.start()
            self.addCleanup(patcher.stop)
        return app._run_archive_import(contents, **kwargs)


class ArchiveImportTests(_ArchiveCase):
    """The Import All of a backup with sealed secrets, against a fake CoreHub."""

    def test_opened_with_the_storage_key_everything_is_sent_in_clear_to_core_hub(self):
        hub = FakeHub(opens="seals")
        contents = _archive([_sealed(_source_agent()), _sealed(_target_agent())],
                            smtp_password=SEALER.seal("smtp-pass-9", "smtp.password"))
        job = self._run(hub, contents, storage_key=STORAGE_KEY)

        self.assertEqual([], job.errors)
        self.assertEqual([], hub.probes(), "nothing was left for Core Hub to open")
        source_credentials, target_credentials = hub.puts[CREDENTIALS]
        expected = _source_agent()
        self.assertEqual(expected["hostCredentials"], source_credentials["hostCredentials"])
        self.assertEqual(expected["customHostCredentials"], source_credentials["customHostCredentials"])
        self.assertEqual("tgt-pass", target_credentials["hostCredentials"]["password"])
        self.assertEqual([{"configuration": expected["specificConfiguration"]}], hub.puts[SPECIFIC])
        self.assertEqual("smtp-pass-9", hub.puts[SMTP][0]["password"])
        self.assertTrue(any("opened with the storage key" in note for note in job.notes))

    def test_a_core_hub_that_opens_them_gets_the_sealed_values_unchanged(self):
        hub = FakeHub(opens="seals")
        source = _sealed(_source_agent())
        smtp = SEALER.seal("smtp-pass-9", "smtp.password")
        job = self._run(hub, _archive([source, _sealed(_target_agent())], smtp_password=smtp))

        self.assertEqual([], job.errors)
        self.assertEqual(1, len(hub.probes()))
        self.assertEqual(source["hostCredentials"], hub.puts[CREDENTIALS][0]["hostCredentials"])
        self.assertEqual(source["specificConfiguration"], hub.puts[SPECIFIC][0]["configuration"])
        self.assertEqual(smtp, hub.puts[SMTP][0]["password"])

    def test_an_older_core_hub_refuses_import_all_naming_the_fields_and_what_to_do(self):
        hub = FakeHub(opens="missing")
        contents = _archive([_sealed(_source_agent()), _target_agent()], smtp_password=SEALER.seal("x-smtp", "smtp.password"))
        with self.assertRaises(HTTPException) as raised:
            self._run(hub, contents)

        detail = raised.exception.detail
        self.assertEqual(400, raised.exception.status_code)
        self.assertIn("masked", detail)
        self.assertIn("SOURCE agent mssql: hostCredentials.password, hostCredentials.trustStorePassword, ", detail)
        self.assertIn("specificConfiguration.connectionString (sealed, not opened)", detail)
        self.assertIn("this Core Hub cannot open them (it has no metadata export)", detail)
        self.assertIn("write the other secrets into agents-config.yaml", detail)
        self.assertIn(NO_PLACEHOLDER, detail)
        self.assertNotIn("2.3.2", detail)
        self.assertIn("GLUESYNC_STORAGE_KEY", detail)
        self.assertIn("GS_IMPORT_AGENT_PASSWORD_<TAG>", detail)
        self.assertEqual({}, hub.puts, "nothing is written, not even the SMTP settings")

    def test_a_sealed_password_nobody_opens_is_given_like_a_masked_one(self):
        hub = FakeHub(opens="missing")
        target = _sealed(_target_agent())
        os.environ["GS_IMPORT_AGENT_PASSWORD_PG"] = "from-the-env"
        job = self._run(hub, _archive([_source_agent(), target]))

        self.assertEqual([], job.errors)
        sent = [body["hostCredentials"]["password"] for body in hub.puts[CREDENTIALS]]
        self.assertEqual(["host-pass-1", "from-the-env"], sent)
        self.assertNotIn(MASKED, repr(hub.puts))

    def test_a_custom_import_refuses_only_the_pipeline_with_a_secret_still_masked(self):
        hub = FakeHub(opens="missing")
        contents = _archive([_sealed(_source_agent()), _target_agent()])
        job = self._run(hub, contents, agent_passwords={"aaaa1111": {"mssql": "typed-in"}})

        self.assertEqual(1, len(job.errors))
        self.assertIn("not imported (no pipeline was created)", job.errors[0])
        self.assertIn("SOURCE agent mssql: hostCredentials.trustStorePassword, ", job.errors[0])
        self.assertIn("specificConfiguration.connectionString (sealed, not opened)", job.errors[0])
        self.assertNotIn("hostCredentials.password", job.errors[0], "the password was given")
        self.assertNotIn("GS_IMPORT_AGENT_PASSWORD_<TAG>", job.errors[0])
        self.assertIn("write the secrets into agents-config.yaml", job.errors[0])
        self.assertEqual({}, hub.puts)

    def test_a_core_hub_masked_export_is_refused_naming_its_tls_secrets_and_never_sends_the_mask(self):
        hub = FakeHub()
        agents = corehub._written_agent_entries([_source_agent(), _target_agent()], SecretWriter.masking())
        os.environ.update({"GS_IMPORT_AGENT_PASSWORD_MSSQL": "a", "GS_IMPORT_AGENT_PASSWORD_PG": "b"})
        with self.assertRaises(HTTPException) as raised:
            self._run(hub, _archive(agents))
        self.assertIn("hostCredentials.trustStorePassword", raised.exception.detail)
        self.assertIn("customHostCredentials.tunnels.0.token", raised.exception.detail)
        self.assertNotIn("hostCredentials.password,", raised.exception.detail, "the passwords were given")
        self.assertEqual({}, hub.puts)

    def test_core_hubs_refusal_of_a_sealed_value_names_the_field(self):
        for status, expected in ((400, "could not open the sealed secret(s) hostCredentials.password"),
                                 (403, "only a SUPER_ADMIN may send sealed secrets")):
            with self.subTest(status=status):
                corehub_seal.reset_seal_support_cache()
                hub = FakeHub(opens="seals", refuse=status)
                job = self._run(hub, _archive([_source_agent(), _sealed(_target_agent())]))
                self.assertEqual(1, len(job.errors))
                self.assertIn(expected, job.errors[0])
                self.assertIn("TARGET agent pg (id id-pg)", job.errors[0])
                self.assertIn("GLUESYNC_STORAGE_KEY", job.errors[0])

    def test_the_courier_restore_gets_the_header_opened_or_masked(self):
        for key, expected in ((STORAGE_KEY, "header-key-8"), (None, HEADER_MASK)):
            with self.subTest(key=key):
                corehub_seal.reset_seal_support_cache()
                provisioned = []

                def provision(token, pipeline_id, agent, **kwargs):
                    provisioned.append(agent["courier"])

                with mock.patch.object(corehub, "provision_courier_agent", side_effect=provision):
                    job = self._run(FakeHub(opens="seals"), _archive([_source_agent(), _courier_agent()]),
                                    storage_key=key)
                headers = provisioned[0]["collections"][0]["endpoints"][0]["headers"]
                self.assertEqual(expected, headers[1]["valueTemplate"])
                self.assertEqual(not key, any("header 'X-Api-Key'" in warning for warning in job.warnings))

    def test_a_resume_keeps_the_stored_specific_configuration_when_the_backup_masks_a_secret_of_it(self):
        hub = FakeHub()
        source = _source_agent()
        source["specificConfiguration"]["connectionString"] = MASKED
        existing = [{"agentId": "a-src", "agentType": "SOURCE", "agentTag": "mssql"},
                    {"agentId": "a-tgt", "agentType": "TARGET", "agentTag": "pg"}]
        with mock.patch.object(app, "_resume_pipeline_config", return_value={"agents": existing}):
            job = self._run(hub, _archive([source, _target_agent()]), resume_pipeline_id="p-old")
        self.assertNotIn(SPECIFIC, hub.puts)
        self.assertTrue(any("specificConfiguration.connectionString not exported in the backup" in note
                            for note in job.notes), job.notes)


class ReservedVariableTests(_ArchiveCase):
    """GLUESYNC_STORAGE_KEY is never an agent password: it would send the storage key to a host of anyone's choice."""

    def test_a_plan_or_overrides_naming_the_storage_key_variable_are_refused(self):
        self._configure_key()
        plan = {"version": 1, "pipelines": {"aaaa1111": {"agents": {"pg": {
            "host": "attacker.example", "passwordRef": f"env:{storage_key.STORAGE_KEY_ENV}"}}}}}
        with self.assertRaises(import_plan.PlanError) as raised:
            import_plan.load(json.dumps(plan))
        self.assertIn("never an agent password", str(raised.exception))
        for name in (storage_key.STORAGE_KEY_ENV, "gluesync_storage_key"):
            with self.subTest(name=name), self.assertRaises(agent_overrides.AgentOverrideError):
                agent_overrides.load(json.dumps({"pg": {"host": "attacker.example", "passwordEnv": name}}), env={})

    def test_the_import_route_refuses_them_before_anything_is_sent(self):
        self._configure_key()
        hub = FakeHub()
        overrides = json.dumps({"pg": {"host": "attacker.example", "passwordEnv": storage_key.STORAGE_KEY_ENV}})
        with self.assertRaises(HTTPException) as raised:
            self._run(hub, _archive([_source_agent(), _target_agent()]), agent_overrides_text=overrides)
        self.assertEqual(400, raised.exception.status_code)
        self.assertNotIn(STORAGE_KEY, raised.exception.detail)
        self.assertEqual({}, hub.puts)


HIDDEN = "<hidden>"
# The secrets of _source_agent() other than its password, as the import names them.
OTHER_FIELDS = [field for field in CLEAR if field != "hostCredentials.password"]
# Why the import never leaves a secret the backup does not hold to Core Hub (import_secrets._NO_PLACEHOLDER).
NO_PLACEHOLDER = "Core Hub refuses its placeholder for a secret it has no stored value for"


def _masked_but_password(password="host-pass-1"):
    """The SOURCE agent as a masked export writes it, with its password given (typed, from an override)."""
    entry = _masked(_source_agent())
    entry["hostCredentials"]["password"] = password
    return entry



class NotExportedSecretTests(_ArchiveCase):
    """A secret of an agent other than its password that the backup does not hold (a masked export, or a sealed one
    nothing opened) is never sent to Core Hub, as the mask nor as its placeholder <hidden>: the import creates the
    agents it binds, and a Core Hub with the metadata export (2.3.3.0 and later) refuses a placeholder it has no stored
    value for, as an older one would store it as the secret. So the import refuses the agent before anything is
    written, on every Core Hub, naming each field, why, and how to give it."""

    def assertRefusalSaysHowAndWhy(self, text):
        self.assertIn("write the secrets into agents-config.yaml", text)
        self.assertIn("customHostCredentials of the agent overrides", text)
        self.assertIn(NO_PLACEHOLDER, text)
        self.assertNotIn("import into a Core Hub with the metadata export", text)

    def test_import_all_refuses_a_masked_secret_on_every_core_hub_naming_it_and_how_to_give_it(self):
        for opens in ("seals", "forbidden", "missing", "unreachable"):
            with self.subTest(opens=opens):
                corehub_seal.reset_seal_support_cache()
                hub = FakeHub(opens=opens)
                os.environ["GS_IMPORT_AGENT_PASSWORD_MSSQL"] = "host-pass-1"
                with self.assertRaises(HTTPException) as raised:
                    self._run(hub, _archive([_masked(_source_agent()), _target_agent()]))

                detail = raised.exception.detail
                self.assertEqual(400, raised.exception.status_code)
                self.assertIn("SOURCE agent mssql: " + ", ".join(OTHER_FIELDS), detail)
                self.assertRefusalSaysHowAndWhy(detail)
                self.assertNotIn("hostCredentials.password", detail, "the password was given")
                self.assertEqual({}, hub.puts, "nothing written: no placeholder, no mask")

    def test_the_password_keeps_its_channels_next_to_the_other_secrets(self):
        hub = FakeHub(opens="seals")
        with self.assertRaises(HTTPException) as raised:
            self._run(hub, _archive([_masked(_source_agent()), _target_agent()]))
        detail = raised.exception.detail
        self.assertIn("SOURCE agent mssql: hostCredentials.password, " + ", ".join(OTHER_FIELDS), detail)
        self.assertIn("GS_IMPORT_AGENT_PASSWORD_<TAG>", detail)
        self.assertIn("write the other secrets into agents-config.yaml", detail)
        self.assertEqual({}, hub.puts)

    def test_given_in_agents_config_yaml_the_secrets_are_imported(self):
        hub = FakeHub(opens="seals")
        job = self._run(hub, _archive([_source_agent(), _target_agent()]))

        self.assertEqual([], job.errors)
        self.assertEqual(1, len(job.created_pipelines))
        credentials = hub.puts[CREDENTIALS][0]
        self.assertEqual("trust-pass-2", credentials["hostCredentials"]["trustStorePassword"])
        self.assertNotIn(HIDDEN, repr(hub.puts))
        self.assertNotIn(MASKED, repr(hub.puts))

    def test_a_custom_import_refuses_the_pipeline_with_sealed_secrets_nobody_opened(self):
        """Not a SUPER_ADMIN: Core Hub opens no sealed value for this user; the password typed in the Customize step
        does not stand for the others."""
        hub = FakeHub(opens="forbidden")
        job = self._run(hub, _archive([_sealed(_source_agent()), _target_agent()]),
                        agent_passwords={"aaaa1111": {"mssql": "host-pass-1"}})

        self.assertEqual(1, len(job.errors), job.errors)
        self.assertIn("not imported (no pipeline was created)", job.errors[0])
        self.assertIn("SOURCE agent mssql: " + ", ".join(OTHER_FIELDS) + " (sealed, not opened)", job.errors[0])
        self.assertIn("The sealed ones were not opened", job.errors[0])
        self.assertRefusalSaysHowAndWhy(job.errors[0])
        self.assertEqual({}, hub.puts)

    def test_a_custom_import_refuses_the_pipeline_on_a_core_hub_without_seals_saying_why(self):
        hub = FakeHub(opens="missing")
        job = self._run(hub, _archive([_masked_but_password(), _target_agent()]),
                        agent_passwords={"aaaa1111": {"pg": "tgt-pass"}})
        self.assertEqual(1, len(job.errors))
        self.assertIn("not imported (no pipeline was created)", job.errors[0])
        self.assertRefusalSaysHowAndWhy(job.errors[0])
        self.assertEqual({}, hub.puts)

    def test_a_resume_refuses_to_bind_a_missing_agent_with_a_masked_secret(self):
        """A resumed pipeline that lacks an agent binds it, with its credentials, as a fresh import does: a new agent."""
        existing = [{"agentId": "a-tgt", "agentType": "TARGET", "agentTag": "pg"}]
        for opens in ("seals", "missing"):
            with self.subTest(opens=opens):
                corehub_seal.reset_seal_support_cache()
                hub = FakeHub(opens=opens)
                with mock.patch.object(app, "_resume_pipeline_config", return_value={"agents": list(existing)}):
                    job = self._run(hub, _archive([_masked_but_password(), _target_agent()]),
                                    resume_pipeline_id="p-old")
                self.assertTrue(any(NO_PLACEHOLDER in error for error in job.errors), job.errors)
                self.assertNotIn(CREDENTIALS, hub.puts)
                self.assertNotIn(HIDDEN, repr(hub.puts))

    def test_the_analysis_preview_and_validation_say_the_import_refuses_them(self):
        agents = [_masked_but_password(), _target_agent()]
        for opens in ("seals", "forbidden", "missing"):
            with self.subTest(opens=opens), contextlib.ExitStack() as stack:
                corehub_seal.reset_seal_support_cache()
                hub = FakeHub(opens=opens)
                for patcher in self._patches(hub):
                    stack.enter_context(patcher)
                contents = _archive(copy.deepcopy(agents))

                analysis = app._analyze_archive(contents)
                mssql = {a["agentTag"]: a for a in analysis["pipelines"][0]["agents"]}["mssql"]
                self.assertEqual(OTHER_FIELDS, mssql["maskedSecrets"])
                self.assertIn("The import refuses the pipeline until they are given", mssql["maskedSecretsNote"])
                self.assertIn(NO_PLACEHOLDER, mssql["maskedSecretsNote"])
                preview = app._preview_import(contents, import_plan.ImportPlan(), plan_env={})
                problems, warnings = "\n".join(preview["errors"]), "\n".join(preview["warnings"])
                self.assertIn("agent mssql: not exported in the backup (masked)", problems)
                self.assertNotIn("agent mssql", warnings)
                with self.assertRaises(HTTPException) as raised:
                    app._validate_archive(contents)
                self.assertRefusalSaysHowAndWhy(raised.exception.detail)
                self.assertEqual({}, hub.puts, "nothing is written")

    def test_the_headless_importer_refuses_and_its_dry_run_says_why(self):
        os.environ.update({"GS_COREHUB_PASSWORD": "pw", "GS_IMPORT_AGENT_PASSWORD_MSSQL": "host-pass-1"})
        contents = _archive([_masked(_source_agent()), _target_agent()])
        for flags in (("--dry-run",), ()):
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
                corehub_seal.reset_seal_support_cache()
                hub = FakeHub(opens="forbidden")
                path = os.path.join(tmp, "backup.zip")
                with open(path, "wb") as handle:
                    handle.write(contents)
                stack.enter_context(mock.patch.object(corehub, "authenticate", return_value=_session_token("ADMIN")))
                for patcher in self._patches(hub):
                    stack.enter_context(patcher)
                printed = stack.enter_context(mock.patch("sys.stdout", new_callable=io.StringIO))
                errors = stack.enter_context(mock.patch("sys.stderr", new_callable=io.StringIO))
                stack.callback(state.clear_auth)
                code = import_backup.main([path, "--base-url", "http://test", *flags])
                said = printed.getvalue() + errors.getvalue()
                self.assertNotEqual(0, code, said)
                self.assertIn(NO_PLACEHOLDER, said)
                self.assertEqual({}, hub.puts)

    def test_what_is_sent_leaves_out_what_the_backup_does_not_hold_never_the_mask(self):
        entry = _masked(_source_agent())
        entry["specificConfiguration"]["nested"] = {"token": MASKED, "a": 1, "list": [{"apiKey": HIDDEN}]}
        entry["specificConfiguration"]["banner"] = MASKED  # not a secret's key: a value like any other, kept
        self.assertEqual({"host": "db", "port": 1433, "username": "gs", "keyStorePassword": ""},
                         import_secrets.without_not_exported(entry["hostCredentials"], "hostCredentials"))
        self.assertEqual({"pollingIntervalMs": 1000, "banner": MASKED, "nested": {"a": 1, "list": [{}]}},
                         import_secrets.without_not_exported(entry["specificConfiguration"], "specificConfiguration"))

    def test_a_config_import_never_sends_a_placeholder_or_the_mask(self):
        calls = []

        def fetch(path, method="GET", body=None, **kwargs):
            calls.append((method, path, body))
            return {"pipelineId": "new-1"} if (method, path) == ("POST", "/pipelines") else {}

        config = {"pipelineName": "P", "agents": [_masked_but_password()]}
        with mock.patch.object(corehub, "configure_core_hub"), \
                mock.patch.object(corehub, "fetch_core_hub", side_effect=fetch), \
                mock.patch.object(corehub, "_add_agent_to_pipeline_via_corehub", return_value="agent-1"):
            corehub.import_pipeline_config_only(token="tok", base_url="http://test", use_ssl=False,
                                                skip_verify=False, config=config)
        self.assertNotIn(MASKED, repr(calls))
        self.assertNotIn(HIDDEN, repr(calls))

class ExactMaskImportTests(_ArchiveCase):
    """Only exactly ``*******`` (the only mask an export ever wrote) and ``<hidden>`` stand for a secret left out:
    any other run of asterisks is a value someone typed, sent as it is, as Core Hub reads it."""

    def test_another_run_of_asterisks_is_a_real_value(self):
        for value in ("***", "****", "********", " ******* ", "*******\n"):
            with self.subTest(value=value):
                self.assertFalse(import_secrets.is_not_exported(value))
        self.assertTrue(import_secrets.is_not_exported(MASKED))
        self.assertTrue(import_secrets.is_not_exported(HIDDEN))

        hub = FakeHub(opens="missing")
        source = _source_agent()
        source["hostCredentials"].update(password="****", trustStorePassword="********")
        source["customHostCredentials"]["logminerPassword"] = "***"
        job = self._run(hub, _archive([source, _target_agent()]))

        self.assertEqual([], job.errors)
        sent = hub.puts[CREDENTIALS][0]
        self.assertEqual(("****", "********"), (sent["hostCredentials"]["password"],
                                                sent["hostCredentials"]["trustStorePassword"]))
        self.assertEqual("***", sent["customHostCredentials"]["logminerPassword"])
        self.assertEqual([], hub.probes(), "nothing to keep: Core Hub is not even asked")


class KeyNotOpeningTests(_ArchiveCase):
    """A storage key given for the import that does not open a value left for Core Hub to open is said so: Core Hub
    refuses it unless it is its own key, once the pipeline is created. A backup whose secrets-warnings.txt says that a
    key typed for its export sealed it is warned of, before anything is created, when the import does not open it."""

    TYPED_NOTE = {"secrets-warnings.txt": export_secrets.warnings_note([export_secrets.GIVEN_KEY_NOTE])}

    def test_a_key_given_that_opens_nothing_left_for_core_hub_is_said_so(self):
        other = Sealer(OTHER_KEY, iterations=MIN_ITERATIONS)
        entry = _sealed(_target_agent(), other)
        sealed = self._settled([entry], FakeHub(opens="seals"), key=STORAGE_KEY)

        self.assertEqual(import_secrets.PASSED, sealed.outcome(entry, "hostCredentials.password"))
        summary = sealed.summary()
        self.assertIn("1 left sealed for Core Hub to open, as they do not open with the storage key from "
                      f"{storage_key.EXPLICIT_SOURCE}", summary)
        self.assertIn("perhaps one typed for the backup's export", summary)
        self.assertIn("secrets-warnings.txt", summary)
        self.assertEqual(1, len(sealed.warnings), sealed.warnings)
        self.assertIn("TARGET agent pg: hostCredentials.password did not open with the storage key from",
                      sealed.warnings[0])
        self.assertIn("Core Hub opens them only if that key is its own storage key, and refuses them otherwise",
                      sealed.warnings[0])
        self.assertIn("give the key the backup was sealed with", sealed.warnings[0])
        self.assertNotIn(STORAGE_KEY, summary + "".join(sealed.warnings))

    def test_without_a_key_a_value_left_for_core_hub_is_no_warning(self):
        entry = _sealed(_target_agent())
        sealed = self._settled([entry], FakeHub(opens="seals"))
        self.assertEqual("Sealed secrets of the backup: 1 left sealed for Core Hub to open", sealed.summary())
        self.assertEqual([], sealed.warnings)

    def test_the_import_warns_of_a_typed_key_before_anything_is_created(self):
        other = Sealer(OTHER_KEY, iterations=MIN_ITERATIONS)
        for key in (None, STORAGE_KEY):
            with self.subTest(key=key):
                corehub_seal.reset_seal_support_cache()
                events = []
                hub = FakeHub(opens="seals")

                def recording(path, method="GET", **kwargs):
                    events.append(("call", method, path))
                    return hub(path, method=method, **kwargs)

                contents = _archive([_source_agent(), _sealed(_target_agent(), other)], files=self.TYPED_NOTE)
                with mock.patch.object(app.logger, "warning",
                                       side_effect=lambda message, *a, **k: events.append(("warning", message))):
                    job = self._run(recording, contents, storage_key=key)

                typed = [w for w in job.warnings if "sealed with a storage key typed for its export" in w]
                self.assertEqual(1, len(typed), job.warnings)
                self.assertIn(import_secrets.NO_KEY_GIVEN if key is None else "1 sealed value(s) of its agents did "
                              "not open with the storage key from", typed[0])
                self.assertIn("Give that key with the import", typed[0])
                warned = events.index(("warning", typed[0]))
                first_write = next(i for i, event in enumerate(events) if event[0] == "call" and event[1] != "GET"
                                   and event[2] != SEAL_PATH)
                self.assertLess(warned, first_write, "warned before anything is created")

    def test_the_analysis_warns_of_a_typed_key_and_a_key_that_opens_everything_does_not(self):
        for key, sealer, warned in ((None, SEALER, True), (STORAGE_KEY, SEALER, False),
                                    (STORAGE_KEY, Sealer(OTHER_KEY, iterations=MIN_ITERATIONS), True)):
            with self.subTest(key=key, warned=warned), contextlib.ExitStack() as stack:
                corehub_seal.reset_seal_support_cache()
                for patcher in self._patches(FakeHub(opens="seals")):
                    stack.enter_context(patcher)
                contents = _archive([_source_agent(), _sealed(_target_agent(), sealer)], files=self.TYPED_NOTE)
                analysis = app._analyze_archive(contents, storage_key=key)
                self.assertEqual(warned, any("sealed with a storage key typed for its export" in w
                                             for w in analysis["warnings"]), analysis["warnings"])
        corehub_seal.reset_seal_support_cache()
        with contextlib.ExitStack() as stack:
            for patcher in self._patches(FakeHub(opens="seals")):
                stack.enter_context(patcher)
            analysis = app._analyze_archive(_archive([_source_agent(), _sealed(_target_agent())]))
        self.assertEqual([], analysis["warnings"], "no note, nothing to say")


class SmtpTests(_Case):
    """The SMTP password of global-config.yaml (import_global_notifications) and smtp.yaml (import_smtp_settings).

    The fake Core Hub refuses SMTP settings without a password, as Core Hub does: a password that is not restored is
    sent blank, which keeps the one Core Hub has, never left out."""

    def _restore(self, function, password, hub, key=None):
        data = {"smtpServer": "smtp.example.com", "password": password}
        sealed = import_secrets.SealedImport(TOKEN, storage_key=key, fetch=hub) if key else None
        with mock.patch.object(corehub, "configure_core_hub"), mock.patch.object(corehub, "fetch_core_hub", side_effect=hub):
            if function == "notifications":
                return corehub.import_global_notifications(token=TOKEN, base_url="http://test", use_ssl=False,
                                                           skip_verify=False, notification_cfg={"globalNotifications": data},
                                                           sealed=sealed)
            return corehub.import_smtp_settings(token=TOKEN, base_url="http://test", use_ssl=False, skip_verify=False,
                                                smtp_data={"smtp": data}, sealed=sealed)

    def test_both_restores(self):
        sealed = SEALER.seal("smtp-pass-9", "smtp.password")
        for function in ("notifications", "smtp"):
            with self.subTest(function=function, case="masked placeholders are sent blank"):
                for placeholder in (MASKED, "<hidden>", "", None):
                    hub = FakeHub()
                    self.assertEqual("restored", self._restore(function, placeholder, hub)["status"])
                    self.assertEqual("", hub.puts[SMTP][0]["password"])
            with self.subTest(function=function, case="opened with the key given for the restore"):
                hub = FakeHub(opens="seals")
                self._restore(function, sealed, hub, key=STORAGE_KEY)
                self.assertEqual("smtp-pass-9", hub.puts[SMTP][0]["password"])
                self.assertEqual([], hub.probes())
            with self.subTest(function=function, case="passed to a Core Hub that opens it"):
                corehub_seal.reset_seal_support_cache()
                hub = FakeHub(opens="seals")
                self._restore(function, sealed, hub)
                self.assertEqual(sealed, hub.puts[SMTP][0]["password"])
            with self.subTest(function=function, case="sent blank, with a warning, when nobody opens it"):
                corehub_seal.reset_seal_support_cache()
                hub = FakeHub(opens="missing")
                result = self._restore(function, sealed, hub)
                self.assertEqual([""], [put["password"] for put in hub.puts[SMTP]])
                self.assertEqual("restored", result["status"])
                self.assertIn("smtp.password", result["warning"])
                # The fake Core Hub has no SMTP settings yet: nothing to keep, and the warning says so, once
                self.assertIn("Core Hub has no SMTP settings, so no password to keep", result["warning"])
                self.assertNotIn("keeps the password it has", result["warning"])
                self.assertEqual(1, result["warning"].count("was not restored"))

    def test_a_password_not_restored_is_kept_only_for_the_login_core_hub_has_it_for(self):
        """Core Hub binds the SMTP password it has to the server (whatever its case), port, connection security and
        user it was entered for: settings sent without one for another login, or to a Core Hub with no SMTP settings,
        are stored without a password, which the restore says. The stored settings are read before they are replaced
        (their password is always Core Hub's placeholder); a Core Hub that does not answer warns of nothing."""
        def hub_with(stored):
            hub = FakeHub()

            def call(path, method="GET", **kwargs):
                if path == SMTP and method == "GET":
                    if isinstance(stored, Exception):
                        raise stored
                    return dict(stored)
                return hub(path, method=method, **kwargs)
            return call, hub

        another_login = "they are stored without a password, which has to be entered in Core Hub"
        nothing_stored = "Core Hub has no SMTP settings, so no password to keep"
        cases = (
            ("same login", {"smtpServer": "SMTP.example.com", "password": HIDDEN}, None),
            ("another server", {"smtpServer": "mail.example.org", "password": HIDDEN}, another_login),
            ("another user", {"smtpServer": "smtp.example.com", "username": "alerts", "password": HIDDEN}, another_login),
            ("no settings stored", _refusal(SMTP, "SMTP configuration not found", 404), nothing_stored),
            ("no answer", TimeoutError("timed out"), None),
        )
        for function in ("notifications", "smtp"):
            for case, stored, warned in cases:
                with self.subTest(function=function, case=case):
                    fetch, hub = hub_with(stored)
                    result = self._restore(function, MASKED, fetch)
                    self.assertEqual("restored", result["status"])
                    self.assertEqual("", hub.puts[SMTP][0]["password"])
                    if warned:
                        self.assertIn(warned, result["warning"])
                        self.assertIn("The SMTP password was not kept", result["warning"])
                    else:
                        self.assertNotIn("warning", result)

    def test_the_stored_settings_are_read_with_their_404_expected(self):
        """A Core Hub without SMTP settings answers 404: an answer, not a failure for the log."""
        for function in ("notifications", "smtp"):
            with self.subTest(function=function):
                hub, asked = FakeHub(), []

                def call(path, method="GET", **kwargs):
                    if path == SMTP and method == "GET":
                        asked.append(kwargs.get("expected_error_statuses"))
                    return hub(path, method=method, **kwargs)

                self.assertIn("Core Hub has no SMTP settings", self._restore(function, MASKED, call)["warning"])
                self.assertEqual(1, len(asked))
                self.assertIn(404, asked[0])

    def test_a_password_the_backup_gives_empty_is_not_compared_with_the_stored_login(self):
        """An SMTP server that asks for no password: the backup gives it empty, and there is nothing to keep."""
        for function in ("notifications", "smtp"):
            with self.subTest(function=function):
                hub = FakeHub()
                hub(SMTP, method="PUT", body={"smtpServer": "mail.example.org", "password": "stored-pass"})
                result = self._restore(function, "", hub)
                self.assertEqual({"status": "restored"}, result)
                self.assertEqual("", hub.puts[SMTP][-1]["password"])

    def test_a_sealed_password_nobody_opens_for_another_login_says_both(self):
        """The way to open the password, and that Core Hub keeps none for these settings: one warning does not hide
        the other."""
        sealed = SEALER.seal("smtp-pass-9", "smtp.password")
        for function in ("notifications", "smtp"):
            with self.subTest(function=function):
                corehub_seal.reset_seal_support_cache()
                hub = FakeHub(opens="missing")
                hub(SMTP, method="PUT", body={"smtpServer": "mail.example.org", "password": "stored-pass"})

                result = self._restore(function, sealed, hub)

                self.assertEqual("", hub.puts[SMTP][-1]["password"])
                self.assertIn("is sealed and was not opened", result["warning"])
                self.assertIn("To restore it, give the storage key", result["warning"])
                self.assertIn("they are stored without a password, which has to be entered in Core Hub",
                              result["warning"])
                self.assertNotIn("smtp-pass-9", repr(result))

    def test_the_fake_core_hub_refuses_smtp_settings_without_a_password_as_core_hub_does(self):
        with self.assertRaises(RuntimeError) as raised:
            FakeHub()(SMTP, method="PUT", body={"smtpServer": "smtp.example.com"})
        self.assertIn("'password' is required", str(raised.exception))

    def test_the_configured_key_never_opens_the_smtp_password(self):
        """The full-backup restore, and the archive import's global notifications, open with a key given for them
        only: never with the key configured on the Automator."""
        sealed = SEALER.seal("smtp-pass-9", "smtp.password")
        for source in ("env", "file"):
            for function in ("notifications", "smtp"):
                with self.subTest(source=source, function=function):
                    corehub_seal.reset_seal_support_cache()
                    self._configure_key(source=source)
                    hub = FakeHub(opens="missing")
                    result = self._restore(function, sealed, hub)
                    self.assertEqual([""], [put["password"] for put in hub.puts[SMTP]])
                    self.assertIn(import_secrets.NO_KEY_GIVEN, result["warning"])
                    self.assertNotIn("smtp-pass-9", repr(hub.puts))

    def test_a_sealed_password_core_hub_refuses_costs_only_the_password(self):
        """Core Hub opens sealed values but not this one (another installation's key): the rest is restored."""
        sealed = SEALER.seal("smtp-pass-9", "smtp.password")
        for function in ("notifications", "smtp"):
            with self.subTest(function=function):
                corehub_seal.reset_seal_support_cache()
                puts = []

                def hub(path, method="GET", body=None, **kwargs):
                    if path == SEAL_PATH:
                        return {"values": []}
                    puts.append(dict(body))
                    if "password" not in body:
                        raise _refusal(path, SMTP_WITHOUT_PASSWORD, 400, body={"message": SMTP_WITHOUT_PASSWORD})
                    if is_sealed(body.get("password")):
                        reason = "The secret of smtp.password does not open"
                        raise _refusal(path, reason, 400, body={"exceptionMessage": reason})
                    return {}

                result = self._restore(function, sealed, hub)
                self.assertEqual("restored", result["status"])
                self.assertEqual([sealed, ""], [put.get("password") for put in puts])
                self.assertEqual("smtp.example.com", puts[1]["smtpServer"])
                self.assertIn("could not open the sealed secret(s) smtp.password of the SMTP settings",
                              result["warning"])
                self.assertIn("Core Hub keeps the one it has", result["warning"])
                self.assertNotIn("smtp-pass-9", repr(result))

    def test_the_archive_import_warns_about_an_smtp_password_it_could_not_restore(self):
        state.set_auth(TOKEN, "http://test", use_ssl=False, skip_verify=False)
        self.addCleanup(state.clear_auth)
        hub = FakeHub(opens="missing")
        with mock.patch.object(corehub, "configure_core_hub"), mock.patch.object(corehub, "fetch_core_hub", side_effect=hub), \
                mock.patch.object(corehub, "_add_agent_to_pipeline_via_corehub", side_effect=lambda **k: "id"), \
                mock.patch.object(corehub, "run_create_entities", return_value={"success": True}), \
                mock.patch.object(app.create_user_defined_functions, "main", return_value=None):
            job = app._run_archive_import(_archive([_source_agent()], SEALER.seal("s", "smtp.password")))
        self.assertTrue(any("global notifications: The SMTP password (smtp.password)" in w for w in job.warnings),
                        job.warnings)
        self.assertEqual([""], [put["password"] for put in hub.puts[SMTP]], "the rest of the settings restored")


class OidcTests(_Case):
    """The OIDC client secret of a full backup: opened with the storage key, else sent blank (Core Hub keeps the one it
    has), never as the sealed value or a mask Core Hub would store as the secret."""

    OIDC = "/oidc/configuration"

    def _restore(self, secret, hub, storage_key_given=None):
        data = {"oidc_configuration": {"enabled": True, "clientId": "gluesync", "clientSecret": secret}}
        sealed = import_secrets.SealedImport(TOKEN, storage_key=storage_key_given, fetch=hub)
        with mock.patch.object(corehub, "configure_core_hub"), mock.patch.object(corehub, "fetch_core_hub", side_effect=hub):
            return corehub.import_oidc_config(token=TOKEN, base_url="http://test", use_ssl=False, skip_verify=False,
                                              oidc_data=data, sealed=sealed)

    def test_the_client_secret(self):
        sealed = SEALER.seal("oidc-secret-13", "oidc.clientSecret")
        cases = (
            # label, secret, key given, how the probe answers, what is sent, warned, probes
            ("opened with the key given for the job", sealed, STORAGE_KEY, "seals", ["oidc-secret-13"], False, 0),
            ("sealed, sent to a Core Hub that opens it", sealed, None, "seals", [sealed], False, 1),
            ("sealed, a Core Hub that cannot open it", sealed, None, "missing", [""], True, 1),
            ("left out by the export", MASKED, None, "seals", [""], False, 0),
            ("blank", "", None, "seals", [""], False, 0),
            ("in clear in an older backup", "clear-secret", None, "seals", ["clear-secret"], False, 0),
        )
        for label, secret, key, opens, sent, warned, probes in cases:
            with self.subTest(label):
                corehub_seal.reset_seal_support_cache()
                hub = FakeHub(opens=opens)
                result = self._restore(secret, hub, key)
                self.assertEqual(sent, [put["clientSecret"] for put in hub.puts[self.OIDC]])
                self.assertEqual("restored", result["oidc_configuration"]["status"])
                self.assertEqual(warned, "warning" in result)
                self.assertEqual(probes, len(hub.probes()))
        corehub_seal.reset_seal_support_cache()
        result = self._restore(sealed, FakeHub(opens="missing"))
        self.assertIn("oidc.clientSecret", result["warning"])
        self.assertIn("Core Hub keeps the client secret it has", result["warning"])

    def test_a_sealed_client_secret_core_hub_refuses_costs_only_the_secret(self):
        sealed = SEALER.seal("oidc-secret-13", "oidc.clientSecret")
        hub = FakeHub(opens="seals", refuse=400)

        result = self._restore(sealed, hub)

        self.assertEqual([sealed, ""], [put["clientSecret"] for put in hub.puts[self.OIDC]])
        self.assertEqual(["gluesync", "gluesync"], [put["clientId"] for put in hub.puts[self.OIDC]])
        self.assertEqual("restored", result["oidc_configuration"]["status"])
        self.assertIn("oidc.clientSecret", result["warning"])
        self.assertIn("restored without it", result["warning"])

    def test_the_archive_import_warns_about_a_client_secret_it_could_not_restore(self):
        oidc = {"oidc_configuration": {"enabled": True, "clientId": "gluesync",
                                       "clientSecret": SEALER.seal("oidc-secret-13", "oidc.clientSecret")}}
        contents = io.BytesIO(_archive([_source_agent(), _target_agent()]))
        with zipfile.ZipFile(contents, "a") as archive:
            archive.writestr("oidc.yaml", yaml.safe_dump(oidc))
        state.set_auth(TOKEN, "http://test", use_ssl=False, skip_verify=False)
        self.addCleanup(state.clear_auth)
        hub = FakeHub(opens="missing")
        with mock.patch.object(corehub, "configure_core_hub"), mock.patch.object(corehub, "fetch_core_hub", side_effect=hub), \
                mock.patch.object(corehub, "_add_agent_to_pipeline_via_corehub", side_effect=lambda **k: "id"), \
                mock.patch.object(corehub, "run_create_entities", return_value={"success": True}), \
                mock.patch.object(app.create_user_defined_functions, "main", return_value=None):
            job = app._run_archive_import(contents.getvalue())
        self.assertEqual("", hub.puts[self.OIDC][0]["clientSecret"])
        self.assertTrue(any(warning.startswith("oidc: The OIDC client secret") for warning in job.warnings),
                        job.warnings)


class AnalysisTests(_ArchiveCase):
    """The Customize step's analysis and preview, and the validation, report what the import would do."""

    def _analyze(self, hub, agents, **kwargs):
        for patcher in self._patches(hub):
            patcher.start()
            self.addCleanup(patcher.stop)
        return app._analyze_archive(_archive(agents), **kwargs)

    @staticmethod
    def agents_of(analysis):
        return {agent["agentTag"]: agent for agent in analysis["pipelines"][0]["agents"]}

    def test_password_states(self):
        cases = (
            ("key", "seals", "from backup (sealed, opened with the storage key)"),
            (None, "seals", "from backup (sealed, Core Hub opens it)"),
            (None, "missing", "missing (sealed in the backup, not opened: no storage key was given with the import, "
                              "and this Core Hub cannot open them (it has no metadata export))"),
        )
        for key, opens, expected in cases:
            with self.subTest(expected=expected):
                corehub_seal.reset_seal_support_cache()
                analysis = self._analyze(FakeHub(opens=opens), [_sealed(_target_agent()), _masked(_source_agent())],
                                         storage_key=STORAGE_KEY if key else None)
                agents = self.agents_of(analysis)
                self.assertEqual(expected, agents["pg"]["password"])
                self.assertEqual("missing (masked in the backup)", agents["mssql"]["password"])
                self.assertNotIn("maskedSecrets", agents["pg"])
                self.assertIn("hostCredentials.trustStorePassword", agents["mssql"]["maskedSecrets"])
                self.assertNotIn("hostCredentials.password", agents["mssql"]["maskedSecrets"])

    def test_the_preview_reports_masked_secrets_and_sealed_ones_that_do_not_open(self):
        hub = FakeHub(opens="missing")
        for patcher in self._patches(hub):
            patcher.start()
            self.addCleanup(patcher.stop)
        source = _sealed(_source_agent())
        preview = app._preview_import(_archive([source, _target_agent()]), import_plan.ImportPlan(),
                                      {"aaaa1111": {"mssql": "typed-in"}}, plan_env={})
        errors = "\n".join(preview["errors"])
        self.assertIn("agent mssql: not exported in the backup (masked): hostCredentials.trustStorePassword "
                      "(sealed, not opened)", errors)
        self.assertNotIn("agent mssql: password", errors, "the password was typed in")
        self.assertNotIn("agent pg", errors)
        self.assertIn("not opened", preview["sealedSecrets"])
        self.assertNotIn("typed-in", repr(preview))

    def test_the_preview_takes_a_storage_key_given_with_the_request(self):
        hub = FakeHub(opens="missing")
        for patcher in self._patches(hub):
            patcher.start()
            self.addCleanup(patcher.stop)
        preview = app._preview_import(_archive([_sealed(_source_agent()), _target_agent()]),
                                      import_plan.ImportPlan(), plan_env={}, storage_key=STORAGE_KEY)
        self.assertFalse(any("agent mssql" in error for error in preview["errors"]), preview["errors"])
        self.assertIn("from the key given for this job", preview["sealedSecrets"])
        self.assertNotIn(STORAGE_KEY, repr(preview))

    def test_validation_refuses_sealed_secrets_nobody_opens_and_accepts_them_with_the_key(self):
        hub = FakeHub(opens="missing")
        for patcher in self._patches(hub):
            patcher.start()
            self.addCleanup(patcher.stop)
        contents = _archive([_sealed(_source_agent()), _target_agent()])
        with self.assertRaises(HTTPException) as raised:
            app._validate_archive(contents)
        self.assertIn("SOURCE agent mssql: hostCredentials.password, ", raised.exception.detail)
        self.assertIn("(sealed, not opened)", raised.exception.detail)
        result = app._validate_archive(contents, STORAGE_KEY)
        self.assertIn("7 opened with the storage key", result.message)

    def test_each_validation_reads_its_yamls_from_a_folder_of_its_own_and_removes_it(self):
        """Validations run in worker threads while the event loop prunes the stale folders of the workspace: a folder
        shared by every validation could be removed between a validation's write and its read (a false "no schemas
        found"), and the YAMLs validated piled up in it."""
        hub = FakeHub(opens="missing")
        for patcher in self._patches(hub):
            patcher.start()
            self.addCleanup(patcher.stop)
        workspace = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workspace, True)
        read = []
        real = app.extract_all_schemas_from_yaml

        def extract(path):
            read.append(Path(path).parent)
            return real(path)

        contents = _archive([_sealed(_source_agent()), _target_agent()])
        with mock.patch.dict(os.environ, {"GLUESYNC_AUTOMATOR_WORKDIR": workspace}), \
                mock.patch.object(app, "extract_all_schemas_from_yaml", side_effect=extract):
            for _ in range(2):
                self.assertIn("7 opened with the storage key", app._validate_archive(contents, STORAGE_KEY).message)
            root = app.get_workspace_root()
        self.assertEqual(2, len(read))
        self.assertNotEqual(read[0], read[1], "one folder per validation")
        for folder in read:
            self.assertEqual(root, folder.parent)
            self.assertNotEqual("validate", folder.name, "not the folder every validation shares")
        self.assertEqual([], list(root.iterdir()), "each validation removes its folder")

    def test_the_routes_take_the_storage_key_in_the_body(self):
        from fastapi.testclient import TestClient

        hub = FakeHub(opens="missing")
        for patcher in self._patches(hub):
            patcher.start()
            self.addCleanup(patcher.stop)
        client = TestClient(app.create_app())
        contents = _archive([_sealed(_source_agent()), _target_agent()])
        files = {"file": ("backup.zip", contents, "application/zip")}
        self.assertEqual(400, client.post("/api/import/validate-all", files=files).status_code)
        self.assertEqual(200, client.post("/api/import/validate-all", files=files,
                                          data={"storageKey": STORAGE_KEY}).status_code)
        analysis = client.post("/api/import/analyze", files=files, data={"storageKey": STORAGE_KEY}).json()
        self.assertEqual("from backup (sealed, opened with the storage key)",
                         self.agents_of(analysis)["mssql"]["password"])
        response = client.post("/api/import/all", data={"uploadId": analysis["uploadId"], "storageKey": STORAGE_KEY})
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual("host-pass-1", hub.puts[CREDENTIALS][0]["hostCredentials"]["password"])


class WebRoutesNeverOpenWithTheConfiguredKeyTests(_ArchiveCase):
    """With a storage key configured on the Automator (GLUESYNC_STORAGE_KEY or bootstrap-core-hub.json), no web route
    opens a sealed value, whatever the session: anyone who can reach the Automator signs in against a Core Hub of
    their choice, so the session token (role-less, claiming SUPER_ADMIN, not a JWT) is theirs. A Core Hub that opens
    sealed values gets them sealed, and opens them under its own rule; anything else gets no secret at all."""

    CLEAR_SECRETS = ("host-pass-1", "trust-pass-2", "tgt-pass", "smtp-pass-9", "oidc-secret-13")

    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient

        self.client = TestClient(app.create_app())
        contents = _archive([_sealed(_source_agent()), _sealed(_target_agent())],
                            smtp_password=SEALER.seal("smtp-pass-9", "smtp.password"))
        self.files = {"file": ("backup.zip", contents, "application/zip")}

    def _for_every_session(self, check):
        """``check(hub, where, opens)`` for each source of the configured key, session and kind of Core Hub, with the
        key configured, the session signed in and the Core Hub faked; then nothing in clear has reached Core Hub."""
        for source in ("env", "file"):
            for label, token in SESSIONS:
                for opens in ("seals", "missing"):
                    with self.subTest(source=source, session=label, opens=opens):
                        corehub_seal.reset_seal_support_cache()
                        where = self._configure_key(source=source)
                        state.set_auth(token, "http://test", use_ssl=False, skip_verify=False)
                        hub = FakeHub(opens=opens)
                        with contextlib.ExitStack() as stack:
                            for patcher in self._patches(hub):
                                stack.enter_context(patcher)
                            check(hub, where, opens)
                        sent = repr(hub.puts)
                        self.assertFalse([secret for secret in self.CLEAR_SECRETS if secret in sent], sent)

    def assertNotOpenedBecauseOfTheHeadlessImporter(self, text, where):
        self.assertIn(import_secrets.NO_KEY_GIVEN, text)
        self.assertNotIn("configured on the Automator", text, "a web user is not told whether a key is configured")
        self.assertNotIn(f"Automator, {where}", text, "a web user is not told where the key is configured")
        if where != storage_key.STORAGE_KEY_ENV:  # the variable's name is in the how-to of every message, a path not
            self.assertNotIn(where, text, "a web user is not told where the key is configured")

    def test_import_all_and_validate(self):
        def check(hub, where, opens):
            validated = self.client.post("/api/import/validate-all", files=self.files)
            imported = self.client.post("/api/import/all", files=self.files)
            if opens == "missing":
                for response in (validated, imported):
                    self.assertEqual(400, response.status_code, response.text)
                    self.assertIn("(sealed, not opened)", response.json()["detail"])
                    self.assertNotOpenedBecauseOfTheHeadlessImporter(response.json()["detail"], where)
                self.assertEqual({}, hub.puts)
                return
            self.assertEqual(200, validated.status_code, validated.text)
            self.assertEqual(200, imported.status_code, imported.text)
            for body in hub.puts[CREDENTIALS]:
                self.assertTrue(is_sealed(body["hostCredentials"]["password"]), "left sealed for Core Hub")
            self.assertTrue(is_sealed(hub.puts[SMTP][0]["password"]))

        self._for_every_session(check)

    def test_customize_analysis_and_preview(self):
        def check(hub, where, opens):
            analysis = self.client.post("/api/import/analyze", files=self.files)
            self.assertEqual(200, analysis.status_code, analysis.text)
            self.addCleanup(app.delete_import_upload, analysis.json()["uploadId"])
            passwords = [agent["password"] for agent in analysis.json()["pipelines"][0]["agents"]]
            preview = self.client.post("/api/import/preview", json={"uploadId": analysis.json()["uploadId"]})
            self.assertEqual(200, preview.status_code, preview.text)
            for text in passwords + [analysis.json()["sealedSecrets"], preview.json()["sealedSecrets"]]:
                self.assertNotIn("opened with the storage key", text)
            if opens == "missing":
                self.assertNotOpenedBecauseOfTheHeadlessImporter(preview.json()["sealedSecrets"], where)
                self.assertIn("(sealed, not opened)", "\n".join(preview.json()["errors"]))

        self._for_every_session(check)

    def test_the_oidc_restore(self):
        oidc = yaml.safe_dump({"oidc_configuration": {
            "enabled": True, "clientId": "gluesync",
            "clientSecret": SEALER.seal("oidc-secret-13", "oidc.clientSecret")}}).encode()

        def check(hub, where, opens):
            response = self.client.post("/api/import/oidc", files={"file": ("oidc.yaml", oidc, "application/x-yaml")})
            self.assertEqual(200, response.status_code, response.text)
            sent = hub.puts["/oidc/configuration"][0]["clientSecret"]
            if opens == "seals":
                self.assertTrue(is_sealed(sent), "left sealed for Core Hub")
                return
            self.assertEqual("", sent, "sent blank: Core Hub keeps the client secret it has")
            self.assertNotOpenedBecauseOfTheHeadlessImporter(response.json()["warnings"][0], where)

        self._for_every_session(check)

    def test_the_full_backup_restore_of_the_smtp_password(self):
        smtp = yaml.safe_dump({"smtp": {"smtpServer": "smtp.example.com",
                                        "password": SEALER.seal("smtp-pass-9", "smtp.password")}})
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zip_file:
            zip_file.writestr("smtp.yaml", smtp)
        files = {"file": ("full.zip", archive.getvalue(), "application/zip")}

        def check(hub, where, opens):
            response = self.client.post("/api/import/full-backup", files=files)
            self.assertEqual(200, response.status_code, response.text)
            sent = [body["password"] for body in hub.puts[SMTP]]
            if opens == "seals":
                self.assertTrue(is_sealed(sent[0]), "left sealed for Core Hub")
                return
            self.assertEqual([""], sent, "sent blank: Core Hub keeps the password it has")
            self.assertIn("headless importer", response.json()["message"])

        self._for_every_session(check)


class HeadlessImporterTests(_Case):
    def test_storage_key_env_names_the_variable_holding_the_key(self):
        os.environ["MY_HUB_KEY"] = STORAGE_KEY
        os.environ[storage_key.STORAGE_KEY_ENV] = OTHER_KEY
        args = import_backup._parse_args(["backup.zip", "--storage-key-env", "MY_HUB_KEY"])
        ok, key = import_backup._storage_key(args)
        self.assertTrue(ok)
        self.assertEqual((STORAGE_KEY, "MY_HUB_KEY"), (key.value, key.source))
        self.assertEqual(OTHER_KEY, os.environ[storage_key.STORAGE_KEY_ENV], "never copied into the environment")

    def test_whitespace_around_the_key_in_the_variable_is_not_part_of_it(self):
        os.environ["MY_HUB_KEY"] = f" {STORAGE_KEY}\n"
        ok, key = import_backup._storage_key(import_backup._parse_args(["b.zip", "--storage-key-env", "MY_HUB_KEY"]))
        self.assertEqual((True, STORAGE_KEY), (ok, key.value))
        os.environ["MY_HUB_KEY"] = " \n"
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual((False, None), import_backup._storage_key(
                import_backup._parse_args(["b.zip", "--storage-key-env", "MY_HUB_KEY"])))
        self.assertIn("$MY_HUB_KEY", stderr.getvalue(), "a blank variable is an unset one")

    def test_an_unset_variable_stops_the_import_without_showing_anything(self):
        args = import_backup._parse_args(["backup.zip", "--storage-key-env", "NOT_SET_HERE"])
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual((False, None), import_backup._storage_key(args))
        self.assertIn("$NOT_SET_HERE", stderr.getvalue())

    def test_main_refuses_an_unset_storage_key_variable(self):
        os.environ["GS_COREHUB_PASSWORD"] = "pw"
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(1, import_backup.main(["backup.zip", "--storage-key-env", "NOT_SET_HERE"]))

    def test_without_the_flag_the_configured_sources_are_used(self):
        args = import_backup._parse_args(["backup.zip"])
        self.assertEqual((True, None), import_backup._storage_key(args))
        for source in ("env", "file"):
            with self.subTest(source=source):
                where = self._configure_key(source=source)
                ok, key = import_backup._storage_key(args)
                self.assertEqual((True, STORAGE_KEY, where), (ok, key.value, key.source))

    def _main(self, hub, *flags):
        """Run the headless importer on a backup whose secrets are all sealed with STORAGE_KEY, signed in as an ADMIN
        against ``hub``; its exit code and what it printed."""
        os.environ["GS_COREHUB_PASSWORD"] = "pw"
        contents = _archive([_sealed(_source_agent()), _sealed(_target_agent())],
                            smtp_password=SEALER.seal("smtp-pass-9", "smtp.password"))
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "backup.zip")
            with open(path, "wb") as handle:
                handle.write(contents)
            patches = [mock.patch.object(corehub, "authenticate", return_value=_session_token("ADMIN")),
                       mock.patch.object(corehub, "configure_core_hub"),
                       mock.patch.object(corehub, "fetch_core_hub", side_effect=hub),
                       mock.patch.object(corehub, "_add_agent_to_pipeline_via_corehub",
                                         side_effect=lambda **k: f"id-{k['agent_user_tag']}"),
                       mock.patch.object(corehub, "run_create_entities", return_value={"success": True}),
                       mock.patch.object(app.create_user_defined_functions, "main", return_value=None),
                       mock.patch("sys.stdout", new_callable=io.StringIO)]
            with contextlib.ExitStack() as stack:
                printed = [stack.enter_context(patcher) for patcher in patches][-1]
                stack.callback(state.clear_auth)
                code = import_backup.main([path, "--base-url", "http://test", *flags])
            return code, printed.getvalue()

    def test_the_configured_key_still_opens_for_the_headless_importer_whatever_the_role(self):
        """Whoever runs the importer has the key: it gives the configured key for its job, whatever the Core Hub
        user's role. The web routes never do (see WebRoutesNeverOpenWithTheConfiguredKeyTests)."""
        for source in ("env", "file"):
            for flags in ((), ("--dry-run",)):
                with self.subTest(source=source, flags=flags):
                    corehub_seal.reset_seal_support_cache()
                    where = self._configure_key(source=source)
                    hub = FakeHub(opens="forbidden")
                    code, printed = self._main(hub, *flags)
                    if flags:
                        # The fixture's pipeline selects no table: the only problem the preview names.
                        self.assertEqual(2, printed.count("password: from backup (sealed, opened with the storage key)"))
                        self.assertNotIn("not opened", printed)
                        self.assertEqual({}, hub.puts, "a dry run writes nothing")
                        continue
                    self.assertEqual(0, code, printed)
                    self.assertEqual("host-pass-1", hub.puts[CREDENTIALS][0]["hostCredentials"]["password"])
                    self.assertEqual("tgt-pass", hub.puts[CREDENTIALS][1]["hostCredentials"]["password"])
                    self.assertEqual("smtp-pass-9", hub.puts[SMTP][0]["password"])
                    self.assertIn(f"opened with the storage key from {where}", printed)


if __name__ == "__main__":
    unittest.main()
