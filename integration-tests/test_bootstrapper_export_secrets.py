#!/usr/bin/env python3
"""Offline tests of how an Automator export writes its secrets (strategy C of the enc:v1 contract with CoreHub).

- utils/storage_key.py: where the storage key comes from, never shown;
- corehub_seal.py: the capability probe of POST /metadata/secrets/seal (cached) and the batched seal call;
- export_secrets.py and the exports of automator_app/corehub.py: every secret is masked without "Include secrets";
  with it a storage key given for the export seals them here (CoreHub is not asked), else CoreHub seals them (one
  call per written file), else they are masked and the archive says why. The key configured on the Automator never
  seals. Never in clear text, but for the webhooks of a full CoreHub backup, which the export warns about.
"""

import base64
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import yaml

logging.disable(logging.CRITICAL)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
for path in (PROJECT_ROOT, TESTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import corehub_seal  # noqa: E402
import export_secrets  # noqa: E402
from fake_corehub import _refusal  # noqa: E402
from utils import storage_key  # noqa: E402
from utils.sealed_secrets import Opener, is_sealed, open_sealed  # noqa: E402
from utils.storage_key import DEFAULT_STORAGE_KEY, StorageKey  # noqa: E402

STORAGE_KEY = "a-storage-key-of-its-own"
MASKED = "*******"
HEADER_MASK = "********"
SEAL_PATH = "/metadata/secrets/seal"
HTML_PAGE = "<!doctype html>\n<html lang=\"en\"><head><title>Gluesync</title></head></html>"
KEY_SOURCES = (storage_key.STORAGE_KEY_ENV, storage_key.BOOTSTRAP_FILE_ENV, storage_key.DATA_DIR_ENV)

# Every clear secret of the fixtures: none may ever appear in an export.
CLEAR_SECRETS = (
    "host-pass-1", "trust-pass-2", "cert-pass-3", "cs-pass-4", "logminer-pass-5", "98765432", "dotted-pass-6",
    "tunnel-key-7", "token-8", "token-9", "specific-cs-10", "header-key-11", "smtp-pass-12", "oidc-secret-13",
)


def _source_agent():
    return {
        "agentType": "SOURCE",
        "agentTag": "mssql",
        "agentId": "src-agent",
        "hostCredentials": {
            "connectionName": "src", "host": "db", "port": 1433, "username": "gs",
            "password": "host-pass-1", "trustStorePassword": "trust-pass-2", "keyStorePassword": "",
            "certificatePassword": "cert-pass-3", "connectionString": "jdbc:x://db;password=cs-pass-4",
            "enableTls": True,
        },
        "hostCredentialsCustomProperties": {
            "logminerPassword": "logminer-pass-5",
            "repAgentPassword": 98765432,
            "usePasswordFile": True,
            "sasl.jaas.password": "dotted-pass-6",
            "sshTunnel": {"host": "bastion", "privateKey": "tunnel-key-7"},
            "tunnels": [{"token": "token-8"}, {"token": "token-9"}],
            "hiddenSecret": "<hidden>",
        },
        "specificConfiguration": {"connectionString": "specific-cs-10", "pollingIntervalMs": 1000},
    }


def _http_target_agent():
    return {
        "agentType": "TARGET",
        "agentTag": "courier-agent",
        "agentId": "tgt-agent",
        "hostCredentials": {"connectionName": "HTTP Target"},
    }


def _courier_block(include_secrets):
    def value(clear):
        return clear if include_secrets else HEADER_MASK  # Core Hub masks header values unless asked for them

    return {"collections": [{"name": "demo-api", "auth": {"type": "Bearer"}, "endpoints": [{
        "name": "customers",
        "headers": [
            {"name": "Content-Type", "valueTemplate": value("application/json")},
            {"name": "X-Api-Key", "valueTemplate": value("header-key-11")},
            {"name": "X-Kept", "valueTemplate": HEADER_MASK},
        ],
    }]}]}


# What the remote seal of the fixtures' agents-config.yaml must send: every secret, with its field path.
AGENT_FIELDS = {
    "hostCredentials.password": "host-pass-1",
    "hostCredentials.trustStorePassword": "trust-pass-2",
    "hostCredentials.certificatePassword": "cert-pass-3",
    "hostCredentials.connectionString": "jdbc:x://db;password=cs-pass-4",
    "customHostCredentials.logminerPassword": "logminer-pass-5",
    "customHostCredentials.repAgentPassword": "98765432",
    "customHostCredentials.sasl.jaas.password": "dotted-pass-6",
    "customHostCredentials.sshTunnel.privateKey": "tunnel-key-7",
    "customHostCredentials.tunnels.0.token": "token-8",
    "customHostCredentials.tunnels.1.token": "token-9",
    "specificConfiguration.connectionString": "specific-cs-10",
    "courier.endpoint.headers.0.valueTemplate": "application/json",
    "courier.endpoint.headers.1.valueTemplate": "header-key-11",
}


def _fake_sealed(field):
    return f"enc:v1:remote:{field}"


class FakeHub:
    """The CoreHub routes an export reads, and the seal route as a CoreHub of ``seal`` kind answers it:
    ``seals`` (one with the metadata export, SUPER_ADMIN), ``forbidden`` (403), ``missing`` (404), ``html`` (an
    older one's UI page),
    ``broken`` (seals nothing: the probe answers, the seal call fails with 500), ``unreachable`` (every seal request,
    the probe too, fails with 502). ``fails_from`` (with ``seals``): the
    seal call with values, counted from 1, from which every one fails (500): a failure in the middle of an export.
    ``webhooks``: what GET /global-config/webhooks answers (CoreHub's list), None for nothing to export.
    ``deliveries``: what GET /global-config/webhooks/delivery-logs and /dead-letters answer (CoreHub's lists of
    WebhookDeliveryLogDto), None for nothing to export."""

    def __init__(self, seal="seals", default_key=False, fails_from=None, webhooks=None, deliveries=None):
        self.seal = seal
        self.default_key = default_key
        self.fails_from = fails_from
        self.webhooks = webhooks
        self.deliveries = deliveries
        self.seal_bodies = []
        self.oidc_params = []

    def __call__(self, path, method="GET", token=None, body=None, params=None, **kwargs):
        if path == SEAL_PATH:
            return self._seal(body)
        if path == "/global-config/webhooks" and self.webhooks is not None:
            return self.webhooks
        if path in ("/global-config/webhooks/delivery-logs", "/global-config/webhooks/dead-letters") \
                and self.deliveries is not None:
            return self.deliveries
        if path == "/global-config/smtp":
            revealed = params == {"include_secrets": "true"}
            return {"smtpServer": "smtp.example.com", "username": "mailer",
                    "password": "smtp-pass-12" if revealed else "<hidden>"}
        if path == "/oidc/configuration":
            self.oidc_params.append(params)
            revealed = params == {"include_secrets": "true"}
            return {"enabled": True, "issuerUrl": "https://idp.example", "clientId": "gluesync",
                    "clientSecret": "oidc-secret-13" if revealed else ""}
        if path == "/pipelines":
            return [{"pipelineId": "pipe", "name": "TestPipe"}]
        if path == "/pipelines/pipe":
            return {"pipelineId": "pipe", "name": "TestPipe"}
        return {}

    def _seal(self, body):
        self.seal_bodies.append(body)
        if self.seal == "forbidden":
            raise _refusal(SEAL_PATH, "Forbidden", 403, "POST")
        if self.seal == "missing":
            raise _refusal(SEAL_PATH, "Not Found", 404, "POST")
        if self.seal == "html":
            return HTML_PAGE
        if self.seal == "unreachable":
            raise _refusal(SEAL_PATH, "Bad Gateway", 502, "POST")
        failing = self.seal == "broken" or (self.fails_from is not None and len(self.value_calls()) >= self.fails_from)
        if failing and body["values"]:
            # an answer that quotes the request: it must never reach a warning
            raise _refusal(SEAL_PATH, json.dumps(body), 500, "POST")
        return {"values": [{"field": item["field"], "value": _fake_sealed(item["field"])} for item in body["values"]],
                "defaultStorageKey": self.default_key}

    def value_calls(self):
        """The seal calls that carried values (the probe carries none)."""
        return [body["values"] for body in self.seal_bodies if body["values"]]

    def probes(self):
        return [body for body in self.seal_bodies if not body["values"]]


def _salt(index):
    """The ``index``-th salt a fake CoreHub draws (standard Base64 of 16 bytes)."""
    return base64.b64encode(index.to_bytes(16, "big")).decode("ascii")


_IV = base64.b64encode(bytes(12)).decode("ascii")
_CIPHERTEXT = base64.b64encode(bytes(17)).decode("ascii")
_SEALED_VALUE = re.compile(r"enc:v1:[A-Za-z0-9+/=:]+")


class SaltingHub(FakeHub):
    """A CoreHub with the metadata export whose seal route answers values of the real shape: sealed with the salt the
    request names (``salt``), else with a new one it draws for the call."""

    def __init__(self):
        super().__init__()
        self.salts_drawn = 0

    def _seal(self, body):
        self.seal_bodies.append(body)
        salt = body.get("salt")
        if body["values"] and salt is None:
            self.salts_drawn += 1
            salt = _salt(self.salts_drawn)
        return {"values": [{"field": item["field"], "value": f"enc:v1:600000:{salt}:{_IV}:{_CIPHERTEXT}"}
                           for item in body["values"]], "defaultStorageKey": False}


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


def _zip_texts(zip_bytes):
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        return {name: archive.read(name).decode("utf-8") for name in archive.namelist()}


def _named(texts, suffix):
    return next(text for name, text in texts.items() if name.endswith(suffix))


class _ExportCase(unittest.TestCase):
    def setUp(self):
        corehub_seal.reset_seal_support_cache()
        self.addCleanup(corehub_seal.reset_seal_support_cache)
        _isolated_key_sources(self)

    def _patches(self, hub):
        import automator_app.corehub as corehub

        def courier(token, pipeline_id, agent, fetch=None, include_secrets=False):
            return _courier_block(include_secrets) if agent.get("agentId") == "tgt-agent" else None

        return [
            mock.patch.object(corehub, "fetch_pipeline_entities", return_value=[]),
            mock.patch.object(corehub, "build_entities_maps", return_value={}),
            mock.patch.object(corehub, "fetch_groups_map", return_value=({}, {}, {})),
            mock.patch.object(corehub, "fetch_pipeline_jobs", return_value=[]),
            mock.patch.object(corehub, "infer_agent_schema_types", return_value=("SQL", "SQL")),
            mock.patch.object(corehub, "enrich_null_column_types_from_discovery", return_value=0),
            mock.patch.object(corehub, "_load_agent_type_catalog", return_value={"mssql": "RDBMS"}),
            mock.patch.object(corehub, "get_pipeline_agents", return_value=[_source_agent(), _http_target_agent()]),
            mock.patch.object(corehub, "export_courier_block", side_effect=courier),
            mock.patch.object(corehub, "_write_ai_settings"),
            mock.patch.object(corehub, "export_user_groups", return_value={}),
            mock.patch.object(corehub, "export_data_access_policies", return_value={}),
            # it reads the pipeline through commons' own client: no network call from a test
            mock.patch.object(corehub, "build_export_header", return_value="# header\n"),
            mock.patch.object(corehub, "fetch_core_hub", side_effect=hub),
        ]

    def _export(self, hub, include_secrets, kind="pipeline", storage_key=None, warnings=None):
        """The texts of an export; ``storage_key``: a key given for it; ``warnings``: gets what it warns about."""
        import automator_app.corehub as corehub

        exports = {
            "pipeline": lambda: corehub.export_pipeline_full_backup(
                token="tok", base_url="http://test", pipeline_id="pipe", use_ssl=False, skip_verify=False,
                include_secrets=include_secrets, storage_key=storage_key, warnings=warnings),
            "all": lambda: corehub.export_all_pipelines_yaml(
                token="tok", base_url="http://test", use_ssl=False, skip_verify=False,
                include_secrets=include_secrets, storage_key=storage_key, warnings=warnings),
            "full": lambda: corehub.export_full_corehub_backup(
                token="tok", base_url="http://test", use_ssl=False, skip_verify=False,
                include_secrets=include_secrets, storage_key=storage_key, warnings=warnings),
        }
        patches = self._patches(hub)
        for patcher in patches:
            patcher.start()
        try:
            return _zip_texts(exports[kind]())
        finally:
            for patcher in reversed(patches):
                patcher.stop()

    def assertNoClearSecret(self, texts):
        for name, text in texts.items():
            for secret in CLEAR_SECRETS:
                self.assertNotIn(secret, text, f"{secret} written in clear in {name}")

    @staticmethod
    def agents_of(texts):
        agents = yaml.safe_load(_named(texts, "agents-config.yaml"))["agents"]
        return {agent["agentId"]: agent for agent in agents}

    @staticmethod
    def smtp_password_of(texts, suffix="global-config.yaml"):
        config = yaml.safe_load(_named(texts, suffix))
        return (config.get("globalNotifications") or config.get("smtp"))["password"]


class MaskTests(_ExportCase):
    """Without "Include secrets": every secret of CoreHub's rule is masked, and nothing is asked of the seal route."""

    def test_every_secret_is_masked_and_nothing_else(self):
        hub = FakeHub()
        texts = self._export(hub, include_secrets=False)

        self.assertNoClearSecret(texts)
        self.assertEqual([], hub.seal_bodies)
        source = self.agents_of(texts)["src-agent"]
        host = source["hostCredentials"]
        for key in ("password", "trustStorePassword", "certificatePassword", "connectionString"):
            self.assertEqual(MASKED, host[key], key)
        self.assertEqual(("", "db", "gs", True), (host["keyStorePassword"], host["host"], host["username"], host["enableTls"]))
        custom = source["customHostCredentials"]
        self.assertEqual({
            "logminerPassword": MASKED, "repAgentPassword": MASKED, "usePasswordFile": True,
            "sasl.jaas.password": MASKED, "sshTunnel": {"host": "bastion", "privateKey": MASKED},
            "tunnels": [{"token": MASKED}, {"token": MASKED}], "hiddenSecret": MASKED,
        }, custom)
        self.assertEqual({"connectionString": MASKED, "pollingIntervalMs": 1000}, source["specificConfiguration"])
        self.assertEqual(MASKED, self.smtp_password_of(texts))
        self.assertNotIn(export_secrets.WARNINGS_FILE_NAME, " ".join(texts))

    def test_header_values_keep_the_courier_mask(self):
        texts = self._export(FakeHub(), include_secrets=False)
        headers = self.agents_of(texts)["tgt-agent"]["courier"]["collections"][0]["endpoints"][0]["headers"]
        self.assertEqual([HEADER_MASK] * 3, [header["valueTemplate"] for header in headers])

    def test_a_masked_password_line_is_annotated(self):
        text = _named(self._export(FakeHub(), include_secrets=False), "agents-config.yaml")
        self.assertIn("password: '*******'  # original password omitted", text)
        self.assertNotIn("trustStorePassword: '*******'  #", text)

    def test_the_full_corehub_backup_masks_smtp_yaml(self):
        hub = FakeHub()
        texts = self._export(hub, include_secrets=False, kind="full")
        self.assertNoClearSecret(texts)
        self.assertEqual(MASKED, self.smtp_password_of(texts, "smtp.yaml"))
        self.assertEqual([], hub.seal_bodies)

    def test_the_oidc_client_secret_is_not_even_asked_for(self):
        hub = FakeHub()
        texts = self._export(hub, include_secrets=False, kind="full")
        self.assertEqual([None], hub.oidc_params)
        oidc = yaml.safe_load(texts["oidc.yaml"])["oidc_configuration"]
        self.assertEqual(("gluesync", ""), (oidc["clientId"], oidc["clientSecret"]))


class RemoteSealTests(_ExportCase):
    """With "Include secrets" and a CoreHub that seals: one batched seal call per written file."""

    def test_agents_config_is_sealed_with_one_call_carrying_every_secret(self):
        hub = FakeHub()
        texts = self._export(hub, include_secrets=True)

        self.assertNoClearSecret(texts)
        self.assertEqual(1, len(hub.probes()))
        agents_call, smtp_call = hub.value_calls()
        self.assertEqual(AGENT_FIELDS, {item["field"]: item["value"] for item in agents_call})
        self.assertEqual(len(AGENT_FIELDS), len(agents_call), "a secret was sent twice")
        self.assertEqual([{"field": "smtp.password", "value": "smtp-pass-12"}], smtp_call)

        agents = self.agents_of(texts)
        source = agents["src-agent"]
        self.assertEqual(_fake_sealed("hostCredentials.password"), source["hostCredentials"]["password"])
        self.assertEqual(_fake_sealed("customHostCredentials.tunnels.1.token"),
                         source["customHostCredentials"]["tunnels"][1]["token"])
        self.assertEqual(MASKED, source["customHostCredentials"]["hiddenSecret"], "<hidden> is never sent to be sealed")
        headers = agents["tgt-agent"]["courier"]["collections"][0]["endpoints"][0]["headers"]
        self.assertEqual([_fake_sealed("courier.endpoint.headers.0.valueTemplate"),
                          _fake_sealed("courier.endpoint.headers.1.valueTemplate"), HEADER_MASK],
                         [header["valueTemplate"] for header in headers])
        self.assertEqual(_fake_sealed("smtp.password"), self.smtp_password_of(texts))
        # The fixtures hold a <hidden> custom secret and a header Core Hub masked: not shown, so nobody seals them.
        self.assertIn("Core Hub did not show 2 secret(s) to this user", _named(texts, export_secrets.WARNINGS_FILE_NAME))

    def test_sealed_lines_are_not_annotated_as_omitted(self):
        text = _named(self._export(FakeHub(), include_secrets=True), "agents-config.yaml")
        self.assertNotIn("# original password omitted", text)

    def test_the_full_corehub_backup_probes_once_and_seals_each_file_once(self):
        hub = FakeHub()
        texts = self._export(hub, include_secrets=True, kind="full")

        self.assertNoClearSecret(texts)
        self.assertEqual(1, len(hub.probes()))
        calls = hub.value_calls()
        self.assertEqual(4, len(calls), "smtp.yaml, oidc.yaml, agents-config.yaml and global-config.yaml: one each")
        self.assertEqual(_fake_sealed("smtp.password"), self.smtp_password_of(texts, "smtp.yaml"))
        self.assertEqual([{"include_secrets": "true"}], hub.oidc_params)
        self.assertEqual(_fake_sealed("oidc.clientSecret"),
                         yaml.safe_load(texts["oidc.yaml"])["oidc_configuration"]["clientSecret"])
        self.assertEqual(_fake_sealed("smtp.password"), self.smtp_password_of(texts, "pipelines/global-config.yaml"))

    def test_every_seal_call_after_the_first_names_the_salt_of_its_first_answer(self):
        """One salt per export, as the import opens at most MAX_DERIVATIONS salts: every file of a full backup
        (smtp.yaml, oidc.yaml and the pipelines' files) is sealed with the salt CoreHub drew for the first one."""
        hub = SaltingHub()
        texts = self._export(hub, include_secrets=True, kind="full")

        calls = [body for body in hub.seal_bodies if body["values"]]
        self.assertEqual(4, len(calls))
        self.assertNotIn("salt", calls[0], "the first call lets Core Hub draw the salt")
        self.assertEqual([_salt(1)] * 3, [body.get("salt") for body in calls[1:]])
        self.assertEqual(1, hub.salts_drawn)
        sealed = [value for text in texts.values() for value in _SEALED_VALUE.findall(text)]
        self.assertEqual({_salt(1)}, {value.split(":")[3] for value in sealed})
        self.assertTrue(any(name.startswith("pipelines/") and _SEALED_VALUE.search(text)
                            for name, text in texts.items()), "the pipelines' files are sealed too")
        self.assertEqual(_salt(1), yaml.safe_load(texts["oidc.yaml"])["oidc_configuration"]["clientSecret"]
                         .split(":")[3])

    def test_the_default_storage_key_of_core_hub_is_warned_about(self):
        texts = self._export(FakeHub(default_key=True), include_secrets=True, kind="all")
        self.assertIn(export_secrets.DEFAULT_KEY_WARNING, texts[export_secrets.WARNINGS_FILE_NAME])

    def test_a_failed_seal_call_masks_the_rest_with_a_warning_that_quotes_nothing(self):
        hub = FakeHub(seal="broken")
        texts = self._export(hub, include_secrets=True)

        self.assertNoClearSecret(texts)
        self.assertEqual(1, len(hub.value_calls()), "after a failed call nothing more is sent to be sealed")
        self.assertEqual(MASKED, self.agents_of(texts)["src-agent"]["hostCredentials"]["password"])
        headers = self.agents_of(texts)["tgt-agent"]["courier"]["collections"][0]["endpoints"][0]["headers"]
        self.assertEqual(HEADER_MASK, headers[1]["valueTemplate"], "a header falls back to the Courier mask")
        self.assertEqual(MASKED, self.smtp_password_of(texts), "the file after the failed call is masked too")
        warnings = _named(texts, export_secrets.WARNINGS_FILE_NAME)
        # The 13 secrets of agents-config.yaml, then the SMTP password of global-config.yaml.
        self.assertIn(export_secrets.failed_seal_warning(14, "Core Hub answered 500"), warnings)
        self.assertIn("Core Hub did not seal 14 secret(s) of this export, which are masked instead", warnings)

    def test_a_seal_call_failing_mid_export_masks_the_rest_never_sealed_with_the_configured_key(self):
        """Core Hub sealed the first file, then a seal call failed: that call's secrets and every one after them are
        masked, even with a storage key configured on the Automator, and the export says so."""
        _isolated_key_sources(self, GLUESYNC_STORAGE_KEY=STORAGE_KEY)
        hub = FakeHub(fails_from=2)
        warnings = []
        texts = self._export(hub, include_secrets=True, kind="full", warnings=warnings)

        self.assertNoClearSecret(texts)
        self.assertEqual(2, len(hub.value_calls()), "smtp.yaml sealed, oidc.yaml failed, then nothing is sent")
        self.assertEqual(_fake_sealed("smtp.password"), self.smtp_password_of(texts, "smtp.yaml"))
        self.assertEqual("", yaml.safe_load(texts["oidc.yaml"])["oidc_configuration"]["clientSecret"])
        self.assertEqual(MASKED, self.agents_of(texts)["src-agent"]["hostCredentials"]["password"])
        self.assertEqual(MASKED, self.smtp_password_of(texts, "pipelines/global-config.yaml"))
        everything = " ".join(texts.values())
        self.assertEqual(1, everything.count("enc:v1:"), "nothing is sealed with the configured key")
        self.assertIn(_fake_sealed("smtp.password"), everything)
        # oidc.yaml's client secret, the 13 secrets of agents-config.yaml and the SMTP password of global-config.yaml
        failed = export_secrets.failed_seal_warning(15, "Core Hub answered 500")
        self.assertIn(failed, warnings)
        self.assertIn(failed, texts[export_secrets.WARNINGS_FILE_NAME])
        self.assertNotIn("configured", " ".join(warnings))
        self.assertNotIn(export_secrets.GIVEN_KEY_NOTE, warnings)
        self.assertNotIn(STORAGE_KEY, " ".join(texts.values()))

    def test_a_writer_whose_seal_call_failed_asks_core_hub_no_more(self):
        fetch = mock.Mock(side_effect=_refusal(SEAL_PATH, "boom", 502, "POST"))
        writer = export_secrets.SecretWriter.sealing_on_corehub("tok", fetch=fetch)
        for _ in range(3):
            batch = writer.batch()
            smtp = batch.resolve(export_secrets.write_smtp_password({"password": "smtp-pass-12"}, batch))
            self.assertEqual(MASKED, smtp["password"])
        self.assertEqual(1, fetch.call_count)
        self.assertEqual(export_secrets.REMOTE, writer.mode)
        self.assertEqual([export_secrets.failed_seal_warning(3, "Core Hub answered 502")], writer.warnings)


class LocalSealTests(_ExportCase):
    """With "Include secrets" and a storage key given for the export: the Automator seals them itself, with that key,
    and CoreHub is not asked to seal, not even whether it can."""

    def test_sealed_values_open_back_with_the_storage_key_where_they_were_written(self):
        hub = FakeHub()  # one that seals: it is not asked to
        texts = self._export(hub, include_secrets=True, storage_key=STORAGE_KEY)

        self.assertNoClearSecret(texts)
        self.assertEqual([], hub.seal_bodies, "no seal call, not even the probe")
        opener = Opener(STORAGE_KEY)
        agents = self.agents_of(texts)
        source = agents["src-agent"]
        for section in ("hostCredentials", "customHostCredentials", "specificConfiguration"):
            self.assertEqual([], open_sealed(source[section], section, opener), section)
        expected = _source_agent()
        expected["customHostCredentials"] = expected.pop("hostCredentialsCustomProperties")
        expected["customHostCredentials"]["repAgentPassword"] = "98765432"
        expected["customHostCredentials"]["hiddenSecret"] = MASKED
        for section in ("hostCredentials", "customHostCredentials", "specificConfiguration"):
            self.assertEqual(expected[section], source[section], section)

        headers = agents["tgt-agent"]["courier"]["collections"][0]["endpoints"][0]["headers"]
        opened = [opener.open(header["valueTemplate"], f"courier.endpoint.headers.{index}.valueTemplate")
                  for index, header in enumerate(headers[:2])]
        self.assertEqual(["application/json", "header-key-11"], opened)
        self.assertEqual(HEADER_MASK, headers[2]["valueTemplate"])
        self.assertEqual("smtp-pass-12", opener.open(self.smtp_password_of(texts), "smtp.password"))
        # The fixtures hold a <hidden> custom secret and a header Core Hub masked: not shown, so nobody seals them.
        warnings = _named(texts, export_secrets.WARNINGS_FILE_NAME)
        self.assertIn("Core Hub did not show 2 secret(s) to this user", warnings)
        self.assertIn(export_secrets.GIVEN_KEY_NOTE, warnings)

    def test_a_key_given_for_the_export_seals_here_and_core_hub_is_never_asked(self):
        """A SUPER_ADMIN who types another installation's key to move pipelines there gets values that open with that
        key, not values Core Hub sealed with its own: Core Hub is not asked to seal, whatever it supports."""
        for seal in ("seals", "missing", "forbidden", "broken"):
            with self.subTest(seal=seal):
                fetch = mock.Mock(side_effect=FakeHub(seal=seal))
                writer = export_secrets.secret_writer_for_export("tok", True, storage_key=STORAGE_KEY, fetch=fetch)
                batch = writer.batch()
                smtp = batch.resolve(export_secrets.write_smtp_password({"password": "smtp-pass-12"}, batch))

                self.assertEqual(export_secrets.LOCAL, writer.mode)
                self.assertEqual("smtp-pass-12", Opener(STORAGE_KEY).open(smtp["password"], "smtp.password"))
                fetch.assert_not_called()
                self.assertEqual([export_secrets.GIVEN_KEY_NOTE], writer.warnings)

    def test_the_oidc_client_secret_of_the_full_backup_opens_back_with_the_key(self):
        hub = FakeHub()
        texts = self._export(hub, include_secrets=True, kind="full", storage_key=STORAGE_KEY)
        self.assertNoClearSecret(texts)
        self.assertEqual([], hub.seal_bodies)
        secret = yaml.safe_load(texts["oidc.yaml"])["oidc_configuration"]["clientSecret"]
        self.assertEqual("oidc-secret-13", Opener(STORAGE_KEY).open(secret, "oidc.clientSecret"))

    def test_one_export_shares_one_salt(self):
        texts = self._export(FakeHub(seal="html"), include_secrets=True, storage_key=STORAGE_KEY)
        host = self.agents_of(texts)["src-agent"]["hostCredentials"]
        salts = {host[key].split(":")[3] for key in ("password", "trustStorePassword", "connectionString")}
        salts.add(self.smtp_password_of(texts).split(":")[3])
        self.assertEqual(1, len(salts))

    def test_a_key_given_for_the_export_is_named_in_its_note_and_the_configured_one_never_seals(self):
        """A key typed for one export may not be Core Hub's: the export says that its values open only with exactly
        that key, without a word about the key itself (no fingerprint, no comparison with any other key). The key
        configured on the Automator never seals: without a key given, the export is Core Hub's to seal, or masked."""
        writer = export_secrets.secret_writer_for_export("tok", True, storage_key=STORAGE_KEY,
                                                         fetch=FakeHub(seal="missing"))
        self.assertEqual(export_secrets.LOCAL, writer.mode)
        self.assertEqual([], writer.warnings, "nothing sealed yet: nothing to say about the key")
        batch = writer.batch()
        batch.resolve({"password": batch.take("hostCredentials.password", "clear")})
        self.assertEqual([export_secrets.GIVEN_KEY_NOTE], writer.warnings)
        self.assertIn("open only with exactly that key", export_secrets.GIVEN_KEY_NOTE)
        self.assertNotIn(STORAGE_KEY, export_secrets.GIVEN_KEY_NOTE)

        _isolated_key_sources(self, GLUESYNC_STORAGE_KEY=STORAGE_KEY)
        for given in (None, "", " \n"):
            with self.subTest(given=given):
                corehub_seal.reset_seal_support_cache()
                writer = export_secrets.secret_writer_for_export("tok", True, storage_key=given,
                                                                 fetch=FakeHub(seal="missing"))
                self.assertEqual(export_secrets.MASK, writer.mode)
                self.assertEqual([export_secrets.not_sealed_warning(corehub_seal.UNSUPPORTED)], writer.warnings)
                writer = export_secrets.secret_writer_for_export("tok", True, storage_key=given, fetch=FakeHub())
                self.assertEqual(export_secrets.REMOTE, writer.mode)

    def test_the_archive_carries_the_note_of_a_key_given_for_it(self):
        import automator_app.corehub as corehub

        patches = self._patches(FakeHub(seal="missing"))
        for patcher in patches:
            patcher.start()
        try:
            texts = _zip_texts(corehub.export_pipeline_full_backup(
                token="tok", base_url="http://test", pipeline_id="pipe", use_ssl=False, skip_verify=False,
                include_secrets=True, storage_key=STORAGE_KEY))
        finally:
            for patcher in reversed(patches):
                patcher.stop()
        self.assertIn(export_secrets.GIVEN_KEY_NOTE, _named(texts, export_secrets.WARNINGS_FILE_NAME))
        self.assertNoClearSecret(texts)
        self.assertNotIn(STORAGE_KEY, " ".join(texts.values()))

    def test_a_key_given_with_whitespace_around_it_seals_with_the_key_itself(self):
        for given in (STORAGE_KEY + " ", f"  {STORAGE_KEY}\n", f"\t{STORAGE_KEY}\r\n"):
            with self.subTest(given=repr(given)):
                writer = export_secrets.secret_writer_for_export("tok", True, storage_key=given,
                                                                 fetch=FakeHub(seal="missing"))
                batch = writer.batch()
                smtp = batch.resolve(export_secrets.write_smtp_password({"password": "smtp-pass-12"}, batch))
                self.assertEqual("smtp-pass-12", Opener(STORAGE_KEY).open(smtp["password"], "smtp.password"))

    def test_the_public_default_key_typed_for_the_export_is_warned_about(self):
        texts = self._export(FakeHub(seal="missing"), include_secrets=True, storage_key=DEFAULT_STORAGE_KEY)
        self.assertTrue(is_sealed(self.agents_of(texts)["src-agent"]["hostCredentials"]["password"]))
        warnings = _named(texts, export_secrets.WARNINGS_FILE_NAME)
        self.assertIn(export_secrets.DEFAULT_KEY_WARNING, warnings)
        self.assertIn(export_secrets.GIVEN_KEY_NOTE, warnings)

    def test_the_configured_key_is_neither_used_nor_told_about_even_when_it_is_the_public_default(self):
        """A caller of the web app could otherwise learn from the warnings whether the configured key is the public
        default one (and have chosen texts sealed with it)."""
        _isolated_key_sources(self, GLUESYNC_STORAGE_KEY=DEFAULT_STORAGE_KEY)
        warnings = []
        texts = self._export(FakeHub(seal="missing"), include_secrets=True, warnings=warnings)
        self.assertNoClearSecret(texts)
        self.assertNotIn("enc:v1:", " ".join(texts.values()))
        self.assertEqual(MASKED, self.agents_of(texts)["src-agent"]["hostCredentials"]["password"])
        self.assertNotIn(export_secrets.DEFAULT_KEY_WARNING, warnings)
        self.assertEqual([export_secrets.not_sealed_warning(corehub_seal.UNSUPPORTED)], warnings)


class NothingSealsTests(_ExportCase):
    """With "Include secrets" but no way to seal: masked, with the reason in the archive. Never in clear."""

    def test_an_old_core_hub_and_no_key_mask_everything_and_say_why(self):
        for seal in ("missing", "html"):
            with self.subTest(seal=seal):
                corehub_seal.reset_seal_support_cache()
                texts = self._export(FakeHub(seal=seal), include_secrets=True)
                self.assertNoClearSecret(texts)
                self.assertEqual(MASKED, self.agents_of(texts)["src-agent"]["hostCredentials"]["password"])
                self.assertEqual(MASKED, self.smtp_password_of(texts))
                warnings = _named(texts, export_secrets.WARNINGS_FILE_NAME)
                self.assertIn("this Core Hub cannot seal secrets (it has no metadata export)", warnings)
                self.assertIn("export from a Core Hub that can seal secrets (one with the metadata export)", warnings)
                self.assertNotIn("2.3.2", warnings, "no release is named: which one ships the seal is not decided")
                self.assertIn(export_secrets.NO_KEY_GIVEN, warnings)
                self.assertIn("Core Hub storage key\" field of the Export card", warnings)

    def test_a_core_hub_that_cannot_seal_masks_even_with_a_key_configured_on_the_automator(self):
        """No key given and a Core Hub that does not seal: masked with the warning, never sealed with the key of
        GLUESYNC_STORAGE_KEY or bootstrap-core-hub.json."""
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        bootstrap = os.path.join(directory, "bootstrap-core-hub.json")
        with open(bootstrap, "w", encoding="utf-8") as handle:
            json.dump({"storageKey": STORAGE_KEY}, handle)
        configured = ({storage_key.STORAGE_KEY_ENV: STORAGE_KEY}, {storage_key.BOOTSTRAP_FILE_ENV: bootstrap})
        for environment in configured:
            for seal, support in (("missing", corehub_seal.UNSUPPORTED), ("forbidden", corehub_seal.NOT_SUPER_ADMIN),
                                  ("unreachable", corehub_seal.UNREACHABLE)):
                with self.subTest(environment=sorted(environment), seal=seal):
                    _isolated_key_sources(self, **environment)
                    self.assertIsNotNone(storage_key.configured_storage_key())
                    corehub_seal.reset_seal_support_cache()
                    hub = FakeHub(seal=seal)
                    warnings = []
                    with mock.patch.object(storage_key, "configured_storage_key",
                                           side_effect=AssertionError("the configured key is never looked up")):
                        texts = self._export(hub, include_secrets=True, warnings=warnings)

                    self.assertNoClearSecret(texts)
                    self.assertNotIn("enc:v1:", " ".join(texts.values()))
                    self.assertEqual(MASKED, self.agents_of(texts)["src-agent"]["hostCredentials"]["password"])
                    self.assertEqual(MASKED, self.smtp_password_of(texts))
                    self.assertEqual([export_secrets.not_sealed_warning(support)], warnings)
                    self.assertIn(warnings[0], _named(texts, export_secrets.WARNINGS_FILE_NAME))

    def test_a_user_who_is_not_super_admin_is_told_so(self):
        texts = self._export(FakeHub(seal="forbidden"), include_secrets=True, kind="full")
        self.assertNoClearSecret(texts)
        warnings = texts[export_secrets.WARNINGS_FILE_NAME]
        self.assertIn("only for a SUPER_ADMIN", warnings)
        self.assertIn("export signed in as a SUPER_ADMIN", warnings)
        self.assertNotIn("GLUESYNC_STORAGE_KEY", warnings, "no storage key shows a secret Core Hub keeps from a user")
        self.assertNotIn(f"pipelines/{export_secrets.WARNINGS_FILE_NAME}", texts, "the full backup lists them once")

    def test_a_key_given_without_aes_gcm_masks_and_does_not_ask_core_hub_instead(self):
        """Core Hub would seal with its own key, which may not be the one typed (the user means that one)."""
        hub = FakeHub()
        with mock.patch.object(export_secrets.sealed_secrets, "crypto_available", return_value=False):
            texts = self._export(hub, include_secrets=True, storage_key=STORAGE_KEY)
        self.assertNoClearSecret(texts)
        self.assertEqual([], hub.seal_bodies)
        self.assertEqual(MASKED, self.agents_of(texts)["src-agent"]["hostCredentials"]["password"])
        warnings = _named(texts, export_secrets.WARNINGS_FILE_NAME)
        self.assertIn(export_secrets.CANNOT_SEAL_WITH_GIVEN_KEY, warnings)
        self.assertIn("'cryptography' package is missing", warnings)

    def test_the_entities_yaml_says_why_in_comments(self):
        import automator_app.corehub as corehub

        patches = self._patches(FakeHub(seal="missing"))
        for patcher in patches:
            patcher.start()
        try:
            text = corehub.export_pipeline_yaml(token="tok", base_url="http://test", pipeline_id="pipe",
                                                use_ssl=False, skip_verify=False, include_secrets=True)
        finally:
            for patcher in reversed(patches):
                patcher.stop()
        self.assertNotIn("smtp-pass-12", text)
        self.assertEqual(MASKED, yaml.safe_load(text)["globalNotifications"]["password"])
        self.assertIn("# WARNING: Secrets were masked, not exported", text)


class WithheldTests(_ExportCase):
    """Core Hub shows the secrets to a SUPER_ADMIN only: what it did not show cannot be sealed, and the export says
    so instead of passing for one with secrets."""

    def test_a_user_who_is_not_super_admin_with_a_key_is_told_how_many_secrets_are_masked(self):
        writer = export_secrets.secret_writer_for_export("tok", True, storage_key=STORAGE_KEY,
                                                         fetch=FakeHub(seal="forbidden"))
        self.assertEqual(export_secrets.LOCAL, writer.mode)
        entry = {"agentType": "SOURCE", "agentTag": "mssql", "agentId": "a",
                 "hostCredentials": {"password": "<hidden>", "trustStorePassword": "<hidden>",
                                     "connectionString": "jdbc:x://db;password=cs-pass-4"},
                 "customHostCredentials": {"apiKey": "<hidden>"},
                 "courier": {"collections": [{"endpoints": [{"headers": [{"name": "X-Api-Key",
                                                                          "valueTemplate": HEADER_MASK}]}]}]}}
        batch = writer.batch()
        agent, smtp = batch.resolve([export_secrets.write_agent_entry(entry, batch),
                                     export_secrets.write_smtp_password({"password": "<hidden>"}, batch)])

        self.assertEqual(MASKED, agent["hostCredentials"]["password"])
        self.assertEqual(HEADER_MASK, agent["courier"]["collections"][0]["endpoints"][0]["headers"][0]["valueTemplate"])
        self.assertEqual(MASKED, smtp["password"])
        self.assertTrue(is_sealed(agent["hostCredentials"]["connectionString"]), "what Core Hub showed is sealed")
        self.assertEqual([export_secrets.GIVEN_KEY_NOTE, export_secrets.withheld_warning(5)], writer.warnings)
        self.assertIn("export signed in as a SUPER_ADMIN", writer.warnings[1])

    def test_the_count_adds_up_over_the_files_of_one_export(self):
        writer = export_secrets.SecretWriter.sealing_on_corehub("tok", fetch=mock.Mock(side_effect=AssertionError))
        for _ in range(2):
            batch = writer.batch()
            batch.resolve(export_secrets.write_smtp_password({"password": "<hidden>"}, batch))
        self.assertEqual([export_secrets.withheld_warning(2)], writer.warnings)

    def test_an_export_without_secrets_says_nothing_about_them(self):
        writer = export_secrets.SecretWriter.masking()
        batch = writer.batch()
        batch.resolve(export_secrets.write_smtp_password({"password": "<hidden>"}, batch))
        self.assertEqual([], writer.warnings)

    def test_the_full_backup_lists_them_in_its_warnings(self):
        texts = self._export(FakeHub(seal="forbidden"), include_secrets=True, kind="full", storage_key=STORAGE_KEY)
        self.assertNoClearSecret(texts)
        self.assertIn("Core Hub did not show 2 secret(s) to this user", texts[export_secrets.WARNINGS_FILE_NAME])


# CoreHub's GET /global-config/webhooks: a list of WebhookConfigurationDto, one with a signing secret and custom
# headers (3 secrets in clear), one with none.
WEBHOOKS = [
    {"id": "w1", "name": "ops", "webhookUrl": "https://hooks.example/ops", "webhookSecret": "hook-signing-14",
     "enabled": True, "customHeaders": {"Authorization": "Bearer hook-token-15", "X-Team": "ops"}},
    {"id": "w2", "name": "audit", "webhookUrl": "https://hooks.example/audit", "webhookSecret": None, "enabled": True,
     "customHeaders": {}},
]
WEBHOOK_SECRETS = ("hook-signing-14", "Bearer hook-token-15")
NO_SECRET_WEBHOOKS = [
    {"id": "w3", "name": "plain", "webhookUrl": "https://hooks.example/plain", "webhookSecret": "",
     "customHeaders": {"X-Empty": ""}},
    {"id": "w4", "name": "bare", "webhookUrl": "https://hooks.example/bare"},
]


class NoteOnceSealedTests(_ExportCase):
    """The note of a key given for the export, and the warning of the public default key, are said once a value is
    sealed with that key: an export that sealed nothing (no secret, or none Core Hub showed) says nothing of it."""

    def test_an_export_that_seals_nothing_says_nothing_about_the_key(self):
        for key in (STORAGE_KEY, DEFAULT_STORAGE_KEY):
            with self.subTest(key=key):
                writer = export_secrets.secret_writer_for_export("tok", True, storage_key=key,
                                                                 fetch=FakeHub(seal="missing"))
                batch = writer.batch()
                batch.resolve(export_secrets.write_smtp_password({"password": "<hidden>"}, batch))
                self.assertEqual([export_secrets.withheld_warning(1)], writer.warnings)

                batch = writer.batch()
                batch.resolve(export_secrets.write_smtp_password({"password": "smtp-pass-12"}, batch))
                said = [export_secrets.DEFAULT_KEY_WARNING] if key == DEFAULT_STORAGE_KEY else []
                self.assertEqual(said + [export_secrets.GIVEN_KEY_NOTE, export_secrets.withheld_warning(1)],
                                 writer.warnings)


class ExactMaskExportTests(_ExportCase):
    """Only ``<hidden>``, the export's own mask (exactly ``*******``) and Core Hub's Courier header mask stand for a
    secret Core Hub did not show: any other run of asterisks is a value someone stored, sealed like any other (Core
    Hub reads only the exact mask as one), never masked and counted as not shown."""

    def test_a_stored_value_of_asterisks_is_sealed(self):
        writer = export_secrets.secret_writer_for_export("tok", True, storage_key=STORAGE_KEY,
                                                         fetch=FakeHub(seal="missing"))
        headers = [{"name": "X-Api-Key", "valueTemplate": HEADER_MASK}, {"name": "X-Other", "valueTemplate": "****"}]
        entry = {"agentType": "SOURCE", "agentTag": "mssql", "agentId": "a",
                 "hostCredentials": {"password": "****", "trustStorePassword": HEADER_MASK,
                                     "certificatePassword": MASKED, "connectionString": "<hidden>"},
                 "courier": {"collections": [{"endpoints": [{"headers": headers}]}]}}
        batch = writer.batch()
        agent = batch.resolve(export_secrets.write_agent_entry(entry, batch))

        opener = Opener(STORAGE_KEY)
        host = agent["hostCredentials"]
        self.assertEqual("****", opener.open(host["password"], "hostCredentials.password"))
        self.assertEqual(HEADER_MASK, opener.open(host["trustStorePassword"], "hostCredentials.trustStorePassword"))
        self.assertEqual((MASKED, MASKED), (host["certificatePassword"], host["connectionString"]))
        written = agent["courier"]["collections"][0]["endpoints"][0]["headers"]
        self.assertEqual(HEADER_MASK, written[0]["valueTemplate"], "Core Hub's own header mask: not shown")
        self.assertEqual("****", opener.open(written[1]["valueTemplate"], "courier.endpoint.headers.1.valueTemplate"))
        self.assertEqual([export_secrets.GIVEN_KEY_NOTE, export_secrets.withheld_warning(3)], writer.warnings)


class WebhookSecretsTests(_ExportCase):
    """The exception to "never in clear": webhooks.yaml of a full CoreHub backup holds the webhook signing secrets and
    custom header values as CoreHub gives them, with or without "Include secrets", since CoreHub's webhook PUT can
    restore them neither sealed nor masked. The export warns whenever it holds one."""

    def _full(self, include_secrets, webhooks, **hub):
        warnings = []
        texts = self._export(FakeHub(webhooks=webhooks, **hub), include_secrets=include_secrets, kind="full",
                             warnings=warnings)
        return texts, warnings

    def test_webhook_secrets_are_kept_for_the_restore_and_warned_about(self):
        expected = export_secrets.webhooks_in_clear_warning(3)
        for include_secrets in (False, True):
            with self.subTest(include_secrets=include_secrets):
                corehub_seal.reset_seal_support_cache()
                texts, warnings = self._full(include_secrets, WEBHOOKS)

                self.assertEqual(WEBHOOKS, yaml.safe_load(texts["webhooks.yaml"])["webhooks"]["value"],
                                 "written as Core Hub gave them: the restore PUTs them back as they are")
                self.assertIn(expected, warnings)
                self.assertIn(expected, texts[export_secrets.WARNINGS_FILE_NAME])
                self.assertIn("webhooks.yaml carries 3 webhook secret(s) in clear", expected)
                for secret in WEBHOOK_SECRETS:
                    self.assertNotIn(secret, expected, "the warning quotes no secret")
                self.assertNoClearSecret(texts)

    def test_a_webhook_whose_url_carries_a_credential_is_warned_about(self):
        """A webhook with no signing secret and no header, whose URL holds the credential (a password, a token in the
        query string): the backup still holds a credential in clear."""
        webhooks = [{"id": "w5", "name": "token-in-url", "webhookUrl": "https://hooks.example.test/in?token=url-tok-16",
                     "webhookSecret": None, "customHeaders": {}}]
        for include_secrets in (False, True):
            with self.subTest(include_secrets=include_secrets):
                corehub_seal.reset_seal_support_cache()
                texts, warnings = self._full(include_secrets, webhooks)
                expected = export_secrets.webhooks_in_clear_warning(1)
                self.assertIn(expected, warnings)
                self.assertIn(expected, texts[export_secrets.WARNINGS_FILE_NAME])
                self.assertNotIn("url-tok-16", expected)

    def test_the_warning_of_the_json_answer_names_no_file(self):
        """GET /api/export/webhooks answers JSON: no webhooks.yaml, no backup, no "Include secrets"."""
        answer = export_secrets.webhooks_in_clear_warning(3, in_backup=False)
        self.assertIn("These webhooks carry 3 secret(s) in clear", answer)
        for word in (export_secrets.WEBHOOKS_FILE_NAME, "backup", "Include secrets"):
            self.assertNotIn(word, answer)
        self.assertIn("this backup", export_secrets.webhooks_in_clear_warning(3))

    def test_no_warning_without_webhooks_or_without_a_secret_in_them(self):
        for include_secrets in (False, True):
            for webhooks in ([], NO_SECRET_WEBHOOKS, None):
                with self.subTest(include_secrets=include_secrets, webhooks=webhooks):
                    corehub_seal.reset_seal_support_cache()
                    texts, warnings = self._full(include_secrets, webhooks)
                    self.assertFalse([w for w in warnings if "webhook" in w], warnings)
                    if not include_secrets:
                        self.assertNotIn(export_secrets.WARNINGS_FILE_NAME, texts, "nothing to warn about")

    def test_the_restore_puts_back_the_webhooks_with_their_secrets(self):
        import automator_app.corehub as corehub

        texts, _ = self._full(False, WEBHOOKS)
        puts = {}

        def fetch(path, method="GET", token=None, body=None, **kwargs):
            if method == "PUT":
                puts[path] = body
            return {}

        with mock.patch.object(corehub, "fetch_core_hub", side_effect=fetch):
            result = corehub.import_webhooks_config(token="tok", base_url="http://test", use_ssl=False,
                                                    skip_verify=False,
                                                    webhooks_data=yaml.safe_load(texts["webhooks.yaml"]))
        self.assertEqual("restored", result["webhooks"]["status"])
        self.assertEqual(WEBHOOKS, puts["/global-config/webhooks"])

    def test_how_many_secrets_a_webhooks_entry_holds(self):
        cases = [
            ({"value": WEBHOOKS}, 3),
            (WEBHOOKS, 3),
            ({"webhooks": WEBHOOKS}, 3),
            ({"items": WEBHOOKS}, 3),
            (WEBHOOKS[0], 3),
            ({"value": NO_SECRET_WEBHOOKS}, 0),
            ({"value": []}, 0),
            ({"error": "Core Hub answered 500"}, 0),
            ({"enabled": True}, 0),
            (None, 0),
            ({"value": [{"webhookSecret": "  "}, {"customHeaders": {"A": "b", "C": None}}, "not a webhook"]}, 1),
            # a URL with a user part (a password, or a user alone: services take a token there) or a query string
            # carries a credential; one without does not
            ({"value": [{"webhookUrl": "https://admin:test-pw@hooks.example.test/ops"}]}, 1),
            ({"value": [{"webhookUrl": "https://hooks.example.test/ops?token=test-tok"}]}, 1),
            ({"value": [{"webhookUrl": "https://test-tok-value@hooks.example.test/h"}]}, 1),
            ({"value": [{"webhookUrl": "https://sk_test_x:@hooks.example.test/h"}]}, 1),
            ({"value": [{"webhookUrl": "https://admin@h.test/x"}]}, 1),
            ({"webhookUrl": "https://example.test/api?code=test-code", "customHeaders": {"X-Key": "k"}}, 2),
            ({"value": [{"webhookUrl": "https://hooks.example.test/ops"}, {"webhookUrl": "https://@h.test/x"},
                        {"webhookUrl": ""}, {"webhookUrl": None}, {"webhookUrl": "http://[::1/broken?x=1"}]}, 0),
        ]
        for webhooks, count in cases:
            with self.subTest(webhooks=webhooks):
                self.assertEqual(count, export_secrets.webhook_secrets_in_clear(webhooks))


def _timeout(url):
    """The error message CoreHub keeps for a delivery that timed out: its HTTP client (Ktor) quotes the URL."""
    return f"Request timeout has expired [url={url}, request_timeout=30000 ms]"


QUOTED_URL = "https://hooks.example.test/in?token=old-url-tok-17"
# The delivery logs (or dead letters) of a webhook deleted since, whose URL held a token: CoreHub's lists of
# WebhookDeliveryLogDto.
DELIVERIES = [
    {"id": "d1", "webhookConfigId": "w-gone", "webhookName": "gone", "eventType": "PIPELINE_STATUS", "success": False,
     "attempt": 3, "errorMessage": _timeout(QUOTED_URL), "durationMs": 30000},
    {"id": "d2", "webhookConfigId": "w-gone", "webhookName": "gone", "eventType": "PIPELINE_STATUS", "success": False,
     "attempt": 1, "errorMessage": _timeout(QUOTED_URL), "durationMs": 30000},
    {"id": "d3", "webhookConfigId": "w2", "webhookName": "audit", "eventType": "PIPELINE_STATUS", "success": False,
     "attempt": 1, "errorMessage": _timeout("https://hooks.example.test/audit"), "durationMs": 30000},
    {"id": "d4", "webhookConfigId": "w2", "webhookName": "audit", "eventType": "PIPELINE_STATUS", "success": True,
     "attempt": 1, "errorMessage": None, "httpStatus": 200, "durationMs": 12},
]


class WebhookDeliverySecretsTests(_ExportCase):
    """The delivery logs and dead letters of webhooks.yaml go as Core Hub gives them: the error message of a delivery
    that failed can quote the URL it could not reach, a token in its query string included, for as long as Core Hub
    keeps them (7 days, 30 for the dead letters), after the webhook itself was deleted or changed."""

    def test_a_url_quoted_by_the_deliveries_of_a_webhook_gone_is_warned_about(self):
        for include_secrets in (False, True):
            with self.subTest(include_secrets=include_secrets):
                corehub_seal.reset_seal_support_cache()
                warnings = []
                texts = self._export(FakeHub(webhooks=[], deliveries=DELIVERIES), include_secrets=include_secrets,
                                     kind="full", warnings=warnings)

                self.assertIn(QUOTED_URL, texts["webhooks.yaml"], "written as Core Hub gave them")
                expected = export_secrets.webhooks_in_clear_warning(1)
                self.assertIn(expected, warnings, "the one URL, quoted four times, counted once")
                self.assertIn(expected, texts[export_secrets.WARNINGS_FILE_NAME])
                self.assertNotIn("old-url-tok-17", expected)
                self.assertIn("delivery logs and dead letters", expected)

    def test_no_warning_for_deliveries_that_quote_no_credential(self):
        corehub_seal.reset_seal_support_cache()
        warnings = []
        self._export(FakeHub(webhooks=NO_SECRET_WEBHOOKS, deliveries=DELIVERIES[2:]), include_secrets=False,
                     kind="full", warnings=warnings)
        self.assertFalse([w for w in warnings if "webhook" in w], warnings)

    def test_how_many_urls_the_deliveries_quote(self):
        listed = [{"id": "w5", "webhookUrl": QUOTED_URL}]
        cases = [
            ({"webhooks": {"value": []}, "delivery_logs": {"value": DELIVERIES}, "dead_letters": {"value": DELIVERIES}},
             1),
            # the URL of a webhook still there is counted with the webhook, not again for its deliveries
            ({"webhooks": {"value": listed}, "delivery_logs": {"value": DELIVERIES}}, 1),
            ({"webhooks": {"value": []}, "dead_letters": {"value": [
                {"errorMessage": _timeout("https://test-tok-18@hooks.example.test/h")},
                {"errorMessage": "Connect timeout has expired [url=https://admin:test-pw-19@hooks.example.test/x, "
                                 "connect_timeout=unknown ms]"},
                {"errorMessage": "Webhook delivery failed with status 500"}]}}, 2),
            ({"delivery_logs": {"error": "Core Hub answered 500"}}, 0),
            ({"delivery_logs": {"value": [{"errorMessage": _timeout("https://hooks.example.test/plain")}]}}, 0),
            (None, 0),
        ]
        for configs, count in cases:
            with self.subTest(configs=configs):
                self.assertEqual(count, export_secrets.webhooks_file_secrets_in_clear(configs))


class OidcWriterTests(unittest.TestCase):
    def test_the_client_secret(self):
        writer = export_secrets.SecretWriter.sealing_on_corehub("tok", fetch=mock.Mock(side_effect=AssertionError))
        batch = writer.batch()
        configs = [{"enabled": True, "clientSecret": ""}, {"enabled": False, "clientSecret": ""},
                   {"enabled": True, "clientSecret": "*******"}]
        written = batch.resolve([export_secrets.write_oidc_client_secret(config, batch) for config in configs])
        self.assertEqual(["", "", ""], [config["clientSecret"] for config in written])
        self.assertEqual([export_secrets.withheld_warning(2)], writer.warnings, "an enabled one has a secret")


class SmtpWriterTests(unittest.TestCase):
    def test_hidden_and_empty_passwords(self):
        writer = export_secrets.SecretWriter.sealing_on_corehub("tok", fetch=mock.Mock(side_effect=AssertionError))
        batch = writer.batch()
        written = batch.resolve([export_secrets.write_smtp_password({"password": value}, batch)
                                 for value in ("<hidden>", "", None)])
        self.assertEqual([MASKED, "", None], [config["password"] for config in written])


class SealSupportTests(unittest.TestCase):
    def setUp(self):
        corehub_seal.reset_seal_support_cache()
        self.addCleanup(corehub_seal.reset_seal_support_cache)

    def test_answers(self):
        cases = {
            corehub_seal.SEALS: {"values": [], "defaultStorageKey": False},
            corehub_seal.NOT_SUPER_ADMIN: _refusal(SEAL_PATH, "Forbidden", 403, "POST"),
            corehub_seal.UNSUPPORTED: _refusal(SEAL_PATH, "Not Found", 404, "POST"),
        }
        cases_405_and_html = [_refusal(SEAL_PATH, "Method Not Allowed", 405, "POST"), HTML_PAGE]
        for expected, answer in list(cases.items()) + [(corehub_seal.UNSUPPORTED, a) for a in cases_405_and_html]:
            with self.subTest(expected=expected, answer=str(answer)[:30]):
                fetch = mock.Mock(side_effect=[answer]) if isinstance(answer, Exception) else mock.Mock(return_value=answer)
                self.assertEqual(expected, corehub_seal.seal_support("tok", fetch=fetch))
                # The answers of an older Core Hub or of another role are expected: not logged as failures.
                fetch.assert_called_once_with(SEAL_PATH, method="POST", token="tok", body={"values": []},
                                              expected_error_statuses=(403, 404, 405))

    def test_a_definite_answer_is_asked_once_per_core_hub_and_token(self):
        fetch = mock.Mock(return_value={"values": []})
        for _ in range(3):
            self.assertEqual(corehub_seal.SEALS, corehub_seal.seal_support("tok", fetch=fetch))
        self.assertEqual(1, fetch.call_count)
        corehub_seal.seal_support("another-token", fetch=fetch)
        self.assertEqual(2, fetch.call_count)

    def test_a_core_hub_that_could_not_be_asked_is_asked_again(self):
        answers = [_refusal(SEAL_PATH, "boom", 500, "POST"), TimeoutError("timed out"), {"unexpected": True},
                   {"values": []}]
        fetch = mock.Mock(side_effect=answers)
        for _ in range(3):
            self.assertEqual(corehub_seal.UNREACHABLE, corehub_seal.seal_support("tok", fetch=fetch))
        self.assertEqual(corehub_seal.SEALS, corehub_seal.seal_support("tok", fetch=fetch))

    def test_a_core_hub_that_could_not_be_asked_is_not_called_too_old(self):
        warning = export_secrets.not_sealed_warning(corehub_seal.UNREACHABLE)
        self.assertIn("could not be asked whether it seals secrets", warning)
        self.assertIn("Export again", warning)
        self.assertNotIn("2.3.2 or later)", warning)

    def test_the_cache_does_not_hold_the_token(self):
        corehub_seal.seal_support("eyJ.session.token", fetch=mock.Mock(return_value={"values": []}))
        self.assertNotIn("eyJ.session.token", repr(corehub_seal._SEAL_SUPPORT_BY_HUB))


class SealCallTests(unittest.TestCase):
    @staticmethod
    def _sealing(path, method="POST", token=None, body=None):
        return {"values": [{"field": v["field"], "value": _fake_sealed(v["field"])} for v in body["values"]],
                "defaultStorageKey": False}

    def test_values_are_sealed_in_order_in_calls_of_at_most_10_000(self):
        fetch = mock.Mock(side_effect=self._sealing)
        pairs = [(f"customHostCredentials.k{index}", f"v{index}") for index in range(5)]
        with mock.patch.object(corehub_seal, "MAX_VALUES_PER_CALL", 2):
            sealed, default_key = corehub_seal.seal(pairs, "tok", fetch=fetch)
        self.assertEqual([_fake_sealed(field) for field, _ in pairs], sealed)
        self.assertFalse(default_key)
        self.assertEqual([2, 2, 1], [len(call.kwargs["body"]["values"]) for call in fetch.call_args_list])

    def test_the_calls_after_the_first_name_the_salt_of_its_answer(self):
        hub = SaltingHub()
        fetch = mock.Mock(side_effect=lambda path, method="POST", token=None, body=None: hub._seal(body))
        pairs = [(f"customHostCredentials.k{index}", f"v{index}") for index in range(5)]
        with mock.patch.object(corehub_seal, "MAX_VALUES_PER_CALL", 2):
            sealed, _ = corehub_seal.seal(pairs, "tok", fetch=fetch)
        self.assertEqual([None, _salt(1), _salt(1)],
                         [call.kwargs["body"].get("salt") for call in fetch.call_args_list])
        self.assertEqual({_salt(1)}, {value.split(":")[3] for value in sealed})

    def test_a_salt_given_is_named_by_every_call(self):
        hub = SaltingHub()
        fetch = mock.Mock(side_effect=lambda path, method="POST", token=None, body=None: hub._seal(body))
        pairs = [(f"customHostCredentials.k{index}", f"v{index}") for index in range(3)]
        with mock.patch.object(corehub_seal, "MAX_VALUES_PER_CALL", 2):
            corehub_seal.seal(pairs, "tok", fetch=fetch, salt=_salt(7))
        self.assertEqual([_salt(7), _salt(7)], [call.kwargs["body"].get("salt") for call in fetch.call_args_list])
        self.assertEqual(0, hub.salts_drawn)

    def test_an_answer_that_is_not_the_sealed_values_is_refused(self):
        answers = [
            {"values": []},
            {"values": [{"field": "hostCredentials.password", "value": "s3cr3t"}]},
            {"values": [{"field": "hostCredentials.keyStorePassword", "value": "enc:v1:x"}]},
            HTML_PAGE,
        ]
        for answer in answers:
            with self.subTest(answer=str(answer)[:40]), self.assertRaises(corehub_seal.SealError):
                corehub_seal.seal([("hostCredentials.password", "s3cr3t")], "tok", fetch=mock.Mock(return_value=answer))

    def test_a_refusal_quotes_neither_the_secrets_nor_core_hub(self):
        refusal = _refusal(SEAL_PATH, '{"values":[{"value":"s3cr3t"}]}', 400, "POST")
        with self.assertRaises(corehub_seal.SealError) as raised:
            corehub_seal.seal([("hostCredentials.password", "s3cr3t")], "tok", fetch=mock.Mock(side_effect=refusal))
        self.assertEqual("Core Hub answered 400", str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)


class StorageKeyTests(unittest.TestCase):
    def setUp(self):
        _isolated_key_sources(self)
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)

    def _bootstrap_file(self, content, name="bootstrap-core-hub.json"):
        path = os.path.join(self.directory, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content if isinstance(content, str) else json.dumps(content))
        return path

    def test_a_given_key_and_the_configured_one_are_found_apart(self):
        """A key given for a job is that key, whatever the Automator has configured; the configured one is the
        environment's, else the file's. Nothing falls back from one to the other: only a key given seals or opens."""
        os.environ[storage_key.BOOTSTRAP_FILE_ENV] = self._bootstrap_file({"storageKey": "from-file"})
        os.environ[storage_key.STORAGE_KEY_ENV] = "from-env"
        key = storage_key.given_storage_key("given")
        self.assertEqual(("given", storage_key.EXPLICIT_SOURCE), (key.value, key.source))
        self.assertIsNone(storage_key.given_storage_key(None))
        self.assertIsNone(storage_key.given_storage_key(""), "no key given is no key, configured or not")
        self.assertEqual("from-env", storage_key.configured_storage_key().value)
        del os.environ[storage_key.STORAGE_KEY_ENV]
        self.assertEqual("from-file", storage_key.configured_storage_key().value)
        named = StorageKey("from-cli", "$MY_KEY")
        self.assertIs(named, storage_key.given_storage_key(named))
        os.environ[storage_key.BOOTSTRAP_FILE_ENV] = os.path.join(self.directory, "none.json")
        self.assertIsNone(storage_key.configured_storage_key())
        self.assertFalse(hasattr(storage_key, "resolve_storage_key"),
                         "no fallback from a given key to the configured one")

    def test_whitespace_around_a_key_is_not_part_of_it(self):
        """A key pasted with a space or a line break around it is the key: sealed with the whitespace, the values
        would open nowhere (a Core Hub with the metadata export strips it as well)."""
        os.environ[storage_key.BOOTSTRAP_FILE_ENV] = self._bootstrap_file({"storageKey": "  from-file\n"})
        self.assertEqual("from-file", storage_key.configured_storage_key().value)
        os.environ[storage_key.STORAGE_KEY_ENV] = " from-env\t"
        self.assertEqual("from-env", storage_key.configured_storage_key().value)
        self.assertEqual("given", storage_key.given_storage_key(" given \n").value)
        self.assertEqual("named", storage_key.given_storage_key(StorageKey("\tnamed ", "$MY_KEY")).value)
        self.assertIsNone(storage_key.given_storage_key(" \n"), "a blank key is no key")
        self.assertIsNone(storage_key.given_storage_key(StorageKey("  ", "$MY_KEY")))
        os.environ[storage_key.STORAGE_KEY_ENV] = "  "
        self.assertEqual("from-file", storage_key.configured_storage_key().value, "a blank variable is no key")
        os.environ[storage_key.BOOTSTRAP_FILE_ENV] = self._bootstrap_file({"storageKey": " \n"})
        self.assertIsNone(storage_key.configured_storage_key(), "nor a blank storageKey")

    def test_only_ascii_whitespace_around_a_key_is_stripped_as_core_hub_strips_it(self):
        """The vector Core Hub's own stripping must agree with: Python's str.strip() and Kotlin's trim() disagree on
        U+0085, and a no-break space is part of a key on both sides."""
        for padding in (" ", "\t", "\n", "\r", "\x0b", "\x0c", " \r\n\t"):
            with self.subTest(padding=repr(padding)):
                self.assertEqual("k", storage_key.given_storage_key(f"{padding}k{padding}").value)
        for kept in ("\xa0", "\x85", "\u2003", "\u200b", "\u3000", "\x1c"):
            with self.subTest(kept=repr(kept)):
                self.assertEqual(f"{kept}k{kept}", storage_key.given_storage_key(f" {kept}k{kept}\n").value)
                self.assertIsNotNone(storage_key.given_storage_key(kept), "not a blank key")
        os.environ[storage_key.STORAGE_KEY_ENV] = "\xa0from-env\n"
        self.assertEqual("\xa0from-env", storage_key.configured_storage_key().value)
        del os.environ[storage_key.STORAGE_KEY_ENV]
        os.environ[storage_key.BOOTSTRAP_FILE_ENV] = self._bootstrap_file({"storageKey": "\x85from-file "})
        self.assertEqual("\x85from-file", storage_key.configured_storage_key().value)

    def test_the_file_is_found_under_data_dir_else_under_opt_gluesync_data(self):
        del os.environ[storage_key.BOOTSTRAP_FILE_ENV]
        os.environ[storage_key.DATA_DIR_ENV] = self.directory
        path = self._bootstrap_file({"apiTokenSecret": "not this one", "storageKey": "from-data-dir"})
        self.assertEqual(path, storage_key.bootstrap_file_path())
        key = storage_key.configured_storage_key()
        self.assertEqual(("from-data-dir", path), (key.value, key.source))
        del os.environ[storage_key.DATA_DIR_ENV]
        self.assertEqual("/opt/gluesync/data/bootstrap-core-hub.json", storage_key.bootstrap_file_path())

    def test_an_unreadable_file_or_one_without_a_key_gives_none_and_is_not_quoted(self):
        for content in ('{"storageKey": "half-a-secret', ["storageKey"], {"storageKey": ""}, {"storageKey": 12},
                        {"apiTokenSecret": "token-secret"}):
            with self.subTest(content=content):
                os.environ[storage_key.BOOTSTRAP_FILE_ENV] = self._bootstrap_file(content)
                with self.assertLogs(storage_key.logger, level=logging.DEBUG) as logs:
                    logging.disable(logging.NOTSET)
                    try:
                        self.assertIsNone(storage_key.configured_storage_key())
                    finally:
                        logging.disable(logging.CRITICAL)
                self.assertNotIn("half-a-secret", "\n".join(logs.output))
                self.assertNotIn("token-secret", "\n".join(logs.output))

    def test_the_key_never_shows(self):
        key = StorageKey("s3cr3t-key", storage_key.STORAGE_KEY_ENV)
        for text in (repr(key), str(key), f"{key}", repr([key])):
            self.assertNotIn("s3cr3t-key", text)
        self.assertFalse(key.is_default)
        self.assertTrue(StorageKey(DEFAULT_STORAGE_KEY, "x").is_default)


class SmtpRouteTests(unittest.TestCase):
    def test_the_smtp_export_route_passes_include_secrets_on(self):
        import automator_app.app as app_module
        import automator_app.corehub as corehub
        from automator_app.state import state
        from fastapi.testclient import TestClient

        state.set_auth("tok", "http://test", use_ssl=False, skip_verify=False)
        self.addCleanup(state.clear_auth)
        client = TestClient(app_module.create_app())
        with mock.patch.object(corehub, "export_smtp_settings", return_value={"smtp": {}}) as export:
            self.assertEqual(200, client.get("/api/export/smtp?include_secrets=true").status_code)
            self.assertEqual(200, client.get("/api/export/smtp").status_code)
        self.assertEqual([True, False], [call.kwargs["include_secrets"] for call in export.call_args_list])


class OidcRouteTests(unittest.TestCase):
    def test_the_oidc_export_route_passes_include_secrets_on(self):
        import automator_app.app as app_module
        import automator_app.corehub as corehub
        from automator_app.state import state
        from fastapi.testclient import TestClient

        state.set_auth("tok", "http://test", use_ssl=False, skip_verify=False)
        self.addCleanup(state.clear_auth)
        client = TestClient(app_module.create_app())
        with mock.patch.object(corehub, "export_oidc_config", return_value={"oidc_configuration": {}}) as export:
            self.assertEqual(200, client.get("/api/export/oidc?include_secrets=true").status_code)
            self.assertEqual(200, client.get("/api/export/oidc").status_code)
            self.assertEqual(200, client.post("/api/export/oidc", json={"include_secrets": True}).status_code)
        self.assertEqual([True, False, True], [call.kwargs["include_secrets"] for call in export.call_args_list])


if __name__ == "__main__":
    unittest.main()
