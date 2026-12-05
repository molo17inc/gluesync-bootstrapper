#!/usr/bin/env python3
"""Offline tests of the Core Hub storage key given to the Automator's routes (strategy C of the enc:v1 contract).

- export: the POST variants of the export routes take ``{include_secrets, storage_key}`` in the body and pass the
  key on; the GET routes take no key; what an export could not do with its secrets travels in the
  X-Gluesync-Export-Warnings header for the page to show;
- import: analyze / preview / import / validate / the full-backup and OIDC restores take the storage key the backup
  was sealed with in the body;
- everywhere: the key is refused in a URL, never echoed, never in a repr, the plan, the stored upload, the state or
  the MCP token file, and hidden from the logs while the request uses it (and only then).
"""

import asyncio
import io
import json
import logging
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import yaml

logging.disable(logging.CRITICAL)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
for path in (PROJECT_ROOT, TESTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from fastapi import UploadFile  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import corehub_seal  # noqa: E402
import export_secrets  # noqa: E402
import import_plan  # noqa: E402
from automator_app import app, corehub  # noqa: E402
from automator_app.state import state  # noqa: E402
from test_bootstrapper_export_secrets import FakeHub as ExportHub  # noqa: E402
from test_bootstrapper_export_secrets import NO_SECRET_WEBHOOKS, WEBHOOKS, _ExportCase  # noqa: E402
from test_bootstrapper_export_secrets import _isolated_key_sources  # noqa: E402
from test_bootstrapper_export_secrets import _named, _zip_texts  # noqa: E402
from test_bootstrapper_import_secrets import CREDENTIALS, STORAGE_KEY, _archive, _ArchiveCase  # noqa: E402
from test_bootstrapper_import_secrets import FakeHub as ImportHub  # noqa: E402
from test_bootstrapper_import_secrets import _sealed, _source_agent, _target_agent  # noqa: E402
from utils import sealed_secrets  # noqa: E402
from utils.redact import REDACTED, redact  # noqa: E402
from utils.sealed_secrets import Opener, is_sealed  # noqa: E402
from utils.storage_key import DEFAULT_STORAGE_KEY  # noqa: E402

KEY = STORAGE_KEY
WARNING = "Secrets were masked, not exported: a test warning"
TOKEN_FILE = PROJECT_ROOT / ".gluesync_mcp_token"

# Each POST export route, the export of automator_app.corehub it runs, and what that export returns.
EXPORTS = {
    "/api/export/pipeline/pipe": ("export_pipeline_entities_package", (b"pipe: {}\n", "application/x-yaml", "p.yaml")),
    "/api/export/pipeline/pipe/full": ("export_pipeline_full_backup", b"PK"),
    "/api/export/all-pipelines": ("export_all_pipelines_yaml", b"PK"),
    "/api/export/full-backup": ("export_full_corehub_backup", b"PK"),
    "/api/export/smtp": ("export_smtp_settings", {"smtp": {"password": "*******"}}),
    "/api/export/oidc": ("export_oidc_config", {"oidc_configuration": {"clientSecret": ""}}),
}


def _hidden_from_logs(value):
    """Whether the log redaction hides ``value`` right now."""
    return import_plan.SECRETS.redact(f"[{value}]") == "[***]"


def _warnings_of(response):
    return json.loads(response.headers.get(app.EXPORT_WARNINGS_HEADER, "[]"))


def _payload_text(response):
    """What an export answered, as text: the files of a ZIP (its deflated bytes would hide any value), else the body."""
    if response.content.startswith(b"PK"):
        return "\n".join(_zip_texts(response.content).values())
    return response.text


class _RouteCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app.create_app())

    def setUp(self):
        state.set_auth("tok", "http://hub", use_ssl=False, skip_verify=False)
        self.addCleanup(state.clear_auth)
        patcher = mock.patch.object(corehub, "configure_core_hub")
        patcher.start()
        self.addCleanup(patcher.stop)

    def assertNotEchoed(self, response, key=KEY):
        self.assertNotIn(key, response.text)
        self.assertNotIn(key.encode(), response.content)
        self.assertNotIn(key, json.dumps(dict(response.headers)))


class ExportRouteTests(_RouteCase):
    """The plumbing of the export routes: the export functions are mocked."""

    def _recording(self, returned, seen):
        """An export that records how it was called, whether the key was hidden from the logs meanwhile, and adds
        one warning about its secrets."""

        def export(**kwargs):
            seen.append({**kwargs, "hidden": _hidden_from_logs(KEY)})
            if kwargs.get("warnings") is not None:
                kwargs["warnings"].append(WARNING)
            return returned

        return export

    def _call(self, method, path, **kwargs):
        name, returned = EXPORTS[path.split("?")[0]]
        seen = []
        with mock.patch.object(corehub, name, side_effect=self._recording(returned, seen)), \
                mock.patch.object(corehub, "fetch_core_hub", return_value={}):
            response = self.client.request(method, path, **kwargs)
        return response, seen

    def test_the_post_routes_take_the_key_in_the_body_and_answer_the_warnings(self):
        for path in EXPORTS:
            with self.subTest(path=path):
                response, seen = self._call("POST", path, json={"include_secrets": True, "storage_key": KEY})

                self.assertEqual(200, response.status_code, response.text)
                self.assertEqual(1, len(seen))
                self.assertTrue(seen[0]["include_secrets"])
                self.assertEqual(KEY, seen[0]["storage_key"])
                self.assertTrue(seen[0]["hidden"], "the key is hidden from the logs while the export runs")
                self.assertFalse(_hidden_from_logs(KEY), "and only then")
                self.assertEqual([WARNING], _warnings_of(response))
                self.assertNotEchoed(response)

    def test_the_post_routes_take_the_key_as_storageKey_too(self):
        """The import routes take the key as storageKey: an export route sent it so seals with it, never drops it
        (the request model ignores a field it does not know). Both names with the same key are one key."""
        bodies = ({"include_secrets": True, "storageKey": KEY},
                  {"include_secrets": True, "storage_key": KEY, "storageKey": f" {KEY}\n"})
        for path in EXPORTS:
            for body in bodies:
                with self.subTest(path=path, names=sorted(body)):
                    response, seen = self._call("POST", path, json=body)

                    self.assertEqual(200, response.status_code, response.text)
                    self.assertEqual(KEY, seen[0]["storage_key"])
                    self.assertTrue(seen[0]["hidden"], "the key is hidden from the logs while the export runs")
                    self.assertNotEchoed(response)

    def test_two_different_keys_are_refused_before_anything_is_exported(self):
        other = "another-storage-key"
        for path in EXPORTS:
            with self.subTest(path=path):
                response, seen = self._call("POST", path, json={"include_secrets": True, "storage_key": KEY,
                                                                "storageKey": other})
                self.assertEqual(400, response.status_code, response.text)
                self.assertIn("given twice, as storage_key and as storageKey", response.json()["detail"])
                self.assertEqual([], seen)
                self.assertNotEchoed(response)
                self.assertNotEchoed(response, other)
                self.assertFalse(_hidden_from_logs(KEY))

    def test_the_get_routes_take_no_key(self):
        for path in EXPORTS:
            with self.subTest(path=path):
                response, seen = self._call("GET", f"{path}?include_secrets=true")

                self.assertEqual(200, response.status_code, response.text)
                self.assertTrue(seen[0]["include_secrets"])
                self.assertIsNone(seen[0].get("storage_key"))
                self.assertEqual([WARNING], _warnings_of(response))
                plain, seen = self._call("GET", path)
                self.assertEqual(200, plain.status_code, plain.text)
                self.assertFalse(seen[0]["include_secrets"])

    def test_without_secrets_the_key_is_not_needed_and_no_warning_is_sent(self):
        name, returned = EXPORTS["/api/export/all-pipelines"]
        with mock.patch.object(corehub, name, return_value=returned) as export:
            response = self.client.post("/api/export/all-pipelines", json={})
        self.assertEqual(200, response.status_code)
        self.assertFalse(export.call_args.kwargs["include_secrets"])
        self.assertIsNone(export.call_args.kwargs["storage_key"])
        self.assertNotIn(app.EXPORT_WARNINGS_HEADER, response.headers)

    def test_a_key_in_the_url_is_refused_before_anything_is_exported(self):
        for method, path in (("GET", "/api/export/all-pipelines?include_secrets=true&storage_key="),
                             ("GET", "/api/export/full-backup?storageKey="),
                             ("POST", "/api/export/pipeline/pipe?storage_key="),
                             ("POST", "/api/export/full-backup?storage_key=")):
            with self.subTest(path=path):
                route = path.split("?")[0]
                response, seen = self._call(method, path + KEY, json={"include_secrets": True})
                self.assertEqual(400, response.status_code)
                self.assertIn("never taken from a URL", response.json()["detail"])
                self.assertEqual([], seen, route)
                self.assertNotEchoed(response)

    def test_the_routes_need_a_login(self):
        state.clear_auth()
        for path in EXPORTS:
            with self.subTest(path=path):
                response = self.client.post(path, json={"include_secrets": True, "storage_key": KEY})
                self.assertEqual(401, response.status_code)
                self.assertNotEchoed(response)

    def test_a_failed_export_is_logged_while_the_key_is_still_hidden(self):
        previous = logging.root.manager.disable
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, previous)
        for path, (name, _) in EXPORTS.items():
            with self.subTest(path=path):
                failure = RuntimeError(f"Core Hub is down while sealing with {KEY}")
                with mock.patch.object(corehub, name, side_effect=failure), \
                        self.assertLogs(app.logger.name, level=logging.ERROR) as logs:
                    response = self.client.post(path, json={"include_secrets": True, "storage_key": KEY})
                self.assertEqual(500, response.status_code)
                logged = "\n".join(logs.output)
                self.assertIn("Core Hub is down while sealing with ***", logged)
                self.assertNotIn(KEY, logged)
                self.assertFalse(_hidden_from_logs(KEY), "released when the request ends")

    def test_a_failed_export_does_not_quote_the_key_and_releases_it(self):
        with mock.patch.object(corehub, "export_all_pipelines_yaml", side_effect=RuntimeError("Core Hub is down")):
            response = self.client.post("/api/export/all-pipelines", json={"include_secrets": True, "storage_key": KEY})
        self.assertEqual(500, response.status_code)
        self.assertNotEchoed(response)
        self.assertFalse(_hidden_from_logs(KEY))


class ExportThroughCoreHubTests(_ExportCase, _RouteCase):
    """The export routes with the real exports, against a fake Core Hub that cannot seal (no metadata export)."""

    @classmethod
    def setUpClass(cls):
        _RouteCase.setUpClass.__func__(cls)

    def setUp(self):
        _ExportCase.setUp(self)
        _RouteCase.setUp(self)
        self.hub = ExportHub(seal="missing")
        for patcher in self._patches(self.hub):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _post(self, path, **body):
        return self.client.post(path, json={"include_secrets": True, **body})

    def test_without_a_key_the_secrets_are_masked_and_the_page_is_told_why(self):
        for response in (self._post("/api/export/pipeline/pipe/full"),
                         self.client.get("/api/export/pipeline/pipe/full?include_secrets=true")):
            self.assertEqual(200, response.status_code, response.text)
            warnings = _warnings_of(response)
            self.assertEqual(1, len(warnings), warnings)
            self.assertIn("Secrets were masked, not exported", warnings[0])
            self.assertIn(export_secrets.NO_KEY_GIVEN, warnings[0])
            texts = _zip_texts(response.content)
            self.assertEqual("*******", self.agents_of(texts)["src-agent"]["hostCredentials"]["password"])
            self.assertIn(warnings[0], _named(texts, export_secrets.WARNINGS_FILE_NAME))

    @unittest.skipUnless(sealed_secrets.crypto_available(), "needs the cryptography package")
    def test_the_key_in_the_body_seals_them_where_they_are_written(self):
        response = self._post("/api/export/pipeline/pipe/full", storage_key=KEY)

        self.assertEqual(200, response.status_code, response.text)
        # Only the two values of the fixtures Core Hub did not show are masked, and the page is told; and that the
        # values open only with the key given.
        self.assertEqual([export_secrets.GIVEN_KEY_NOTE, export_secrets.withheld_warning(2)], _warnings_of(response))
        self.assertEqual([], self.hub.seal_bodies, "a key given seals here: Core Hub is not asked")
        self.assertNotEchoed(response)
        password = self.agents_of(_zip_texts(response.content))["src-agent"]["hostCredentials"]["password"]
        self.assertTrue(is_sealed(password))
        self.assertEqual("host-pass-1", Opener(KEY).open(password, "hostCredentials.password"))
        self.assertFalse(_hidden_from_logs(KEY))

    @unittest.skipUnless(sealed_secrets.crypto_available(), "needs the cryptography package")
    def test_the_public_default_key_is_warned_about(self):
        response = self._post("/api/export/smtp", storage_key=DEFAULT_STORAGE_KEY)

        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual([export_secrets.DEFAULT_KEY_WARNING, export_secrets.GIVEN_KEY_NOTE], _warnings_of(response))
        self.assertTrue(is_sealed(response.json()["smtp"]["password"]))

    @unittest.skipUnless(sealed_secrets.crypto_available(), "needs the cryptography package")
    def test_the_oidc_export_seals_the_client_secret_with_the_key_in_the_body(self):
        response = self._post("/api/export/oidc", storage_key=KEY)

        self.assertEqual(200, response.status_code, response.text)
        self.assertNotEchoed(response)
        secret = response.json()["oidc_configuration"]["clientSecret"]
        self.assertTrue(is_sealed(secret))
        self.assertEqual("oidc-secret-13", Opener(KEY).open(secret, "oidc.clientSecret"))
        self.assertEqual([{"include_secrets": "true"}], self.hub.oidc_params)

    def test_the_oidc_export_without_a_key_or_without_secrets(self):
        masked = self.client.get("/api/export/oidc?include_secrets=true")
        self.assertEqual(200, masked.status_code, masked.text)
        self.assertEqual("", masked.json()["oidc_configuration"]["clientSecret"], "blank: Core Hub keeps its own")
        self.assertIn(export_secrets.NO_KEY_GIVEN, _warnings_of(masked)[0])
        plain = self.client.get("/api/export/oidc")
        self.assertEqual(200, plain.status_code, plain.text)
        self.assertEqual("", plain.json()["oidc_configuration"]["clientSecret"])
        self.assertEqual([], _warnings_of(plain))
        self.assertEqual([{"include_secrets": "true"}, None], self.hub.oidc_params, "asked for only with secrets")

    def test_the_smtp_get_route_no_longer_answers_the_password_in_clear(self):
        """GET /api/export/smtp used to ask Core Hub for the password and answer it in clear to a SUPER_ADMIN (README:
        "Changed"): now masked, and with include_secrets sealed or (nothing seals it here) masked with the reason."""
        plain = self.client.get("/api/export/smtp")
        self.assertEqual(200, plain.status_code, plain.text)
        self.assertEqual("*******", plain.json()["smtp"]["password"])
        self.assertNotIn(app.EXPORT_WARNINGS_HEADER, plain.headers)
        asked = self.client.get("/api/export/smtp?include_secrets=true")
        self.assertEqual(200, asked.status_code, asked.text)
        self.assertNotIn("smtp-pass-12", asked.text)
        self.assertEqual("*******", asked.json()["smtp"]["password"])
        self.assertIn(export_secrets.NO_KEY_GIVEN, _warnings_of(asked)[0])

    def test_a_key_configured_on_the_automator_never_seals_a_web_export(self):
        """Anyone who can log in (the login takes any Core Hub: a fake one that says it cannot seal) would otherwise
        have texts of their choice sealed with the configured key, and learn whether it is the public default. Every
        export route, POST without a key and GET with include_secrets: a route that passed the configured key on, or
        fell back to it, would seal with it again."""
        self.hub.webhooks = None  # no webhook warning in the way
        for configured in (KEY, DEFAULT_STORAGE_KEY):
            _isolated_key_sources(self, GLUESYNC_STORAGE_KEY=configured)
            for path in EXPORTS:
                for method in ("POST", "GET"):
                    with self.subTest(default=configured == DEFAULT_STORAGE_KEY, path=path, method=method):
                        corehub_seal.reset_seal_support_cache()
                        if method == "POST":
                            response = self._post(path)
                        else:
                            response = self.client.get(f"{path}?include_secrets=true")
                        self.assertEqual(200, response.status_code, response.text)
                        payload = _payload_text(response)
                        self.assertNotIn("enc:v1:", payload, "sealed by the Automator, with the configured key")
                        self.assertNotIn(configured, payload)
                        warnings = _warnings_of(response)
                        self.assertNotIn(export_secrets.DEFAULT_KEY_WARNING, warnings)
                        self.assertNotIn(export_secrets.GIVEN_KEY_NOTE, warnings)
                        self.assertTrue([w for w in warnings if export_secrets.NO_KEY_GIVEN in w], warnings)
                        self.assertEqual([], self.hub.value_calls(), "nothing to seal reaches Core Hub")
            self.assertIn("*******", _payload_text(self._post("/api/export/pipeline/pipe/full")),
                          "the payload is read: its secrets are masked")
            self.assertEqual("*******", self._post("/api/export/smtp").json()["smtp"]["password"])

    def test_the_webhook_secrets_of_a_full_backup_are_warned_about(self):
        self.hub.webhooks = WEBHOOKS
        expected = export_secrets.webhooks_in_clear_warning(3)
        for response in (self.client.get("/api/export/full-backup"),
                         self.client.get("/api/export/full-backup?include_secrets=true"),
                         self._post("/api/export/full-backup")):
            self.assertEqual(200, response.status_code, response.text)
            self.assertIn(expected, _warnings_of(response))
        # The JSON answer has no webhooks.yaml, no backup and no "Include secrets": its warning says so.
        answer = self.client.get("/api/export/webhooks")
        self.assertEqual(200, answer.status_code, answer.text)
        self.assertEqual([export_secrets.webhooks_in_clear_warning(3, in_backup=False)], _warnings_of(answer))
        self.hub.webhooks = NO_SECRET_WEBHOOKS
        for response in (self.client.get("/api/export/full-backup"), self.client.get("/api/export/webhooks")):
            self.assertEqual(200, response.status_code, response.text)
            self.assertNotIn(app.EXPORT_WARNINGS_HEADER, response.headers)

    def test_the_entities_export_warns_too(self):
        response = self._post("/api/export/pipeline/pipe")

        self.assertEqual(200, response.status_code, response.text)
        warnings = _warnings_of(response)
        self.assertIn(export_secrets.NO_KEY_GIVEN, warnings[0])
        self.assertIn(f"# WARNING: {warnings[0]}", response.text)


class ImportRouteTests(_ArchiveCase):
    """The storage key the backup was sealed with on the import routes, against a fake Core Hub that cannot open
    sealed secrets (one without the metadata export): only the key opens them."""

    def setUp(self):
        super().setUp()
        self.hub = ImportHub(opens="missing")
        self.hidden_during_puts = []
        recording = self.hub._put

        def put(path, body):
            self.hidden_during_puts.append(_hidden_from_logs(KEY))
            return recording(path, body)

        self.hub._put = put
        for patcher in self._patches(self.hub):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app.create_app())
        self.contents = _archive([_sealed(_source_agent()), _target_agent()])
        self.files = {"file": ("backup.zip", self.contents, "application/zip")}

    def assertKeptNowhere(self, *responses):
        for response in responses:
            self.assertNotIn(KEY, response.text)
        self.assertNotIn(KEY, repr(state.snapshot()))
        self.assertNotIn(KEY, self.client.get("/api/state").text)
        if TOKEN_FILE.exists():
            self.assertNotIn(KEY, TOKEN_FILE.read_text(encoding="utf-8", errors="replace"))
        self.assertFalse(_hidden_from_logs(KEY), "released when the request ends")

    def test_analyze_preview_and_import_take_the_key_in_the_body_only_for_that_request(self):
        analysis = self.client.post("/api/import/analyze", files=self.files, data={"storageKey": KEY})
        self.assertEqual(200, analysis.status_code, analysis.text)
        upload_id = analysis.json()["uploadId"]
        self.assertIn("opened with the storage key from the key given for this job", analysis.json()["sealedSecrets"])
        stored = (app._import_sessions_root() / upload_id).rglob("*")
        self.assertFalse(any(KEY.encode() in path.read_bytes() for path in stored if path.is_file()),
                         "the analysed backup is kept without the key")

        without_key = self.client.post("/api/import/preview", json={"uploadId": upload_id})
        self.assertIn("(sealed, not opened)", "\n".join(without_key.json()["errors"]),
                      "the key is not kept with the upload: it is given again")
        preview = self.client.post("/api/import/preview", json={"uploadId": upload_id, "storageKey": KEY})
        self.assertEqual(200, preview.status_code, preview.text)
        self.assertFalse([error for error in preview.json()["errors"] if "agent" in error], preview.json()["errors"])
        self.assertIn("opened with the storage key", preview.json()["sealedSecrets"])

        imported = self.client.post("/api/import/all", data={"uploadId": upload_id, "storageKey": KEY})
        self.assertEqual(200, imported.status_code, imported.text)
        self.assertEqual("host-pass-1", self.hub.puts[CREDENTIALS][0]["hostCredentials"]["password"])
        self.assertTrue(self.hidden_during_puts and all(self.hidden_during_puts),
                        "hidden from the logs while the import runs")
        self.assertKeptNowhere(analysis, without_key, preview, imported)

    def test_import_all_and_validate_with_an_uploaded_file(self):
        validated = self.client.post("/api/import/validate-all", files=self.files, data={"storageKey": KEY})
        self.assertEqual(200, validated.status_code, validated.text)
        imported = self.client.post("/api/import/all", files=self.files, data={"storageKey": KEY})
        self.assertEqual(200, imported.status_code, imported.text)
        self.assertTrue(imported.json()["success"], imported.json())
        self.assertKeptNowhere(validated, imported)

    def test_without_the_key_the_refusal_says_what_to_do_and_quotes_no_secret(self):
        refused = self.client.post("/api/import/all", files=self.files)
        self.assertEqual(400, refused.status_code)
        self.assertIn("(sealed, not opened)", refused.json()["detail"])
        self.assertIn("give the storage key the backup was sealed with (the key typed for its export, else the one of",
                      refused.json()["detail"])
        self.assertNotIn("host-pass-1", refused.text)

    def test_the_key_is_never_part_of_the_plan(self):
        plan = json.dumps({"version": 1, "storageKey": KEY})
        response = self.client.post("/api/import/all", files=self.files, data={"plan": plan})
        self.assertEqual(400, response.status_code)
        self.assertIn("storageKey", response.json()["detail"])
        self.assertKeptNowhere(response)

    def test_a_key_in_the_url_is_refused(self):
        for path in ("/api/import/analyze", "/api/import/all", "/api/import/validate-all", "/api/import/full-backup",
                     "/api/import/oidc"):
            with self.subTest(path=path):
                response = self.client.post(f"{path}?storageKey={KEY}", files=self.files)
                self.assertEqual(400, response.status_code)
                self.assertNotIn(KEY, response.text)
        preview = self.client.post(f"/api/import/preview?storage_key={KEY}", json={"uploadId": "0" * 32})
        self.assertEqual(400, preview.status_code)
        self.assertEqual([], self.hub.calls, "nothing was asked of Core Hub")

    def test_the_full_backup_restore_opens_the_smtp_password_with_the_key(self):
        smtp = {"smtp": {"smtpServer": "smtp.example.com",
                         "password": sealed_secrets.Sealer(KEY, iterations=sealed_secrets.MIN_ITERATIONS)
                         .seal("smtp-pass-9", "smtp.password")}}
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "full.zip"
            import zipfile  # pylint: disable=import-outside-toplevel

            with zipfile.ZipFile(archive, "w") as zip_file:
                zip_file.writestr("smtp.yaml", yaml.safe_dump(smtp))
            files = {"file": ("full.zip", archive.read_bytes(), "application/zip")}
            response = self.client.post("/api/import/full-backup", files=files, data={"storageKey": KEY})
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual("smtp-pass-9", self.hub.puts["/global-config/smtp"][0]["password"])
        self.assertKeptNowhere(response)

    def _full_backup_with_sealed_smtp_and_oidc(self):
        """A full backup whose SMTP password and OIDC client secret are sealed with KEY; and what is hidden from the
        logs at each PUT, by path: (the SMTP password, the client secret)."""
        sealer = sealed_secrets.Sealer(KEY, iterations=sealed_secrets.MIN_ITERATIONS)
        hidden = {}
        recording = self.hub._put

        def put(path, body):
            hidden[path] = (_hidden_from_logs("smtp-pass-9"), _hidden_from_logs("oidc-secret-13"))
            return recording(path, body)

        self.hub._put = put
        import zipfile  # pylint: disable=import-outside-toplevel

        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zip_file:
            zip_file.writestr("smtp.yaml", yaml.safe_dump({"smtp": {
                "smtpServer": "smtp.example.com", "password": sealer.seal("smtp-pass-9", "smtp.password")}}))
            zip_file.writestr("oidc.yaml", yaml.safe_dump({"oidc_configuration": {
                "enabled": True, "clientId": "gluesync",
                "clientSecret": sealer.seal("oidc-secret-13", "oidc.clientSecret")}}))
        return archive.getvalue(), hidden

    def test_a_restore_without_the_sealed_secrets_of_its_caller_hides_what_it_opens_too(self):
        contents, hidden = self._full_backup_with_sealed_smtp_and_oidc()
        corehub.import_full_corehub_backup(token=state.token, base_url="http://hub", use_ssl=False,
                                           skip_verify=False, zip_bytes=contents, storage_key=KEY)
        self.assertEqual((True, True), hidden["/oidc/configuration"])
        self.assertFalse(_hidden_from_logs("smtp-pass-9") or _hidden_from_logs(KEY), "released when it ends")

    def test_the_full_backup_restore_hides_the_secrets_it_opens_while_it_runs(self):
        contents, hidden = self._full_backup_with_sealed_smtp_and_oidc()
        files = {"file": ("full.zip", contents, "application/zip")}
        response = self.client.post("/api/import/full-backup", files=files, data={"storageKey": KEY})

        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual("smtp-pass-9", self.hub.puts["/global-config/smtp"][0]["password"])
        self.assertEqual("oidc-secret-13", self.hub.puts["/oidc/configuration"][0]["clientSecret"])
        self.assertTrue(hidden["/global-config/smtp"][0], "the SMTP password is hidden from the logs once opened")
        self.assertEqual((True, True), hidden["/oidc/configuration"], "and so is the OIDC client secret")
        self.assertFalse(_hidden_from_logs("smtp-pass-9") or _hidden_from_logs("oidc-secret-13"),
                         "released when the restore ends")
        self.assertKeptNowhere(response)

    def test_the_oidc_restore_opens_the_client_secret_with_the_key_in_the_body(self):
        sealer = sealed_secrets.Sealer(KEY, iterations=sealed_secrets.MIN_ITERATIONS)
        oidc = yaml.safe_dump({"oidc_configuration": {
            "enabled": True, "clientId": "gluesync", "clientSecret": sealer.seal("oidc-secret-13", "oidc.clientSecret")}})
        files = {"file": ("oidc.yaml", oidc.encode(), "application/x-yaml")}
        without_key = self.client.post("/api/import/oidc", files=files)
        self.assertEqual(200, without_key.status_code, without_key.text)
        self.assertIn("give the storage key the backup was sealed with (the key typed for its export, else the one of",
                      without_key.json()["warnings"][0])
        response = self.client.post("/api/import/oidc", files=files, data={"storageKey": KEY})
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(["", "oidc-secret-13"],
                         [body["clientSecret"] for body in self.hub.puts["/oidc/configuration"]])
        self.assertTrue(self.hidden_during_puts[-1], "hidden from the logs while the restore runs")
        self.assertKeptNowhere(without_key, response)


class OffTheEventLoopTests(unittest.TestCase):
    """The routes that open sealed values derive keys, up to MAX_DERIVATIONS of them at up to 2 000 000 iterations
    each for a crafted backup: they do that work in a worker thread, never on the event loop, where it would stall
    every other request of the Automator meanwhile."""

    def _threads_of(self, route, owner, name, returned, upload=b"PK"):
        """The threads ``owner.name`` (the synchronous work of ``route``) ran in, when the route is awaited."""
        threads = []

        def record(*args, **kwargs):
            threads.append(threading.get_ident())
            return returned

        with mock.patch.object(app, "_require_session"), mock.patch.object(owner, name, side_effect=record):
            asyncio.run(route(file=UploadFile(io.BytesIO(upload), filename="backup"), storage_key=KEY))
        return threads

    def test_validate_all_and_the_full_backup_and_oidc_restores(self):
        cases = (
            (app.validate_all, app, "_validate_archive", app.ApiMessage(message="ok"), b"PK"),
            (app.import_full_backup, corehub, "import_full_corehub_backup", {}, b"PK"),
            (app.import_oidc, corehub, "import_oidc_config", {}, b"oidc_configuration: {}\n"),
        )
        for route, owner, name, returned, upload in cases:
            with self.subTest(route=route.__name__):
                threads = self._threads_of(route, owner, name, returned, upload)
                self.assertEqual(1, len(threads))
                self.assertNotEqual(threading.get_ident(), threads[0], "run on the event loop's thread")


class NeverShownTests(unittest.TestCase):
    def test_the_request_models_never_show_the_key(self):
        for request in (app.ExportRequest(include_secrets=True, storage_key=KEY),
                        app.FullBackupRequest(include_secrets=True, storage_key=KEY),
                        app.ImportPreviewRequest(uploadId="u", storageKey=KEY)):
            for text in (repr(request), str(request), f"{request!r}"):
                self.assertNotIn(KEY, text)

    def test_a_key_with_whitespace_around_it_is_hidden_without_it(self):
        with app._storage_key_hidden(f" {KEY}\n"):
            self.assertTrue(_hidden_from_logs(KEY), "the key is used without the whitespace")
        self.assertFalse(_hidden_from_logs(KEY))

    def test_the_log_redaction_knows_the_key_by_name(self):
        for line in (f"storageKey={KEY}", f'{{"storage_key": "{KEY}"}}', f"storage_key: '{KEY}'"):
            self.assertNotIn(KEY, import_plan.SECRETS.redact(line), line)
        self.assertIn("storage key from GLUESYNC_STORAGE_KEY",
                      import_plan.SECRETS.redact("Sealing with the storage key from GLUESYNC_STORAGE_KEY"))
        self.assertEqual({"storageKey": REDACTED, "storage_key": REDACTED, "includeSecrets": True},
                         redact({"storageKey": KEY, "storage_key": KEY, "includeSecrets": True}))


INDEX_HTML = PROJECT_ROOT / "automator_app" / "static" / "index.html"


class KeyFieldTests(unittest.TestCase):
    def test_no_password_manager_fills_a_storage_key_field(self):
        """A value in the export's key field decides the key that seals the export, and Core Hub is not asked: a
        password manager filling it with the login password would seal the export with that password, silently.
        Browsers ignore autocomplete="off" on a password input, not "new-password"."""
        import re  # pylint: disable=import-outside-toplevel

        page = INDEX_HTML.read_text(encoding="utf-8")
        for field in ("export-storage-key", "import-storage-key"):
            with self.subTest(field=field):
                tag = re.search(r'<input[^>]*id="%s"[^>]*>' % field, page, re.S)
                self.assertIsNotNone(tag)
                self.assertIn('type="password"', tag.group(0))
                self.assertIn('autocomplete="new-password"', tag.group(0))

    def test_no_browser_fills_both_entries_of_the_export_key_with_a_suggested_password(self):
        """Browsers offer a strong password for a pair of new-password fields and fill both with it: the entries would
        match, and the export would be sealed with a random key that opens nowhere. The confirmation is not a password
        field, so a suggestion accepted fills the first entry only and the export is refused; it is masked by CSS, and
        kept out of form history, spellcheck and password managers."""
        import re  # pylint: disable=import-outside-toplevel

        page = INDEX_HTML.read_text(encoding="utf-8")
        form = re.search(r'<form id="export-form".*?</form>', page, re.S).group(0)
        self.assertEqual(1, len(re.findall(r'type="password"', form)), "one password field in the export form")
        tag = re.search(r'<input[^>]*id="export-storage-key-confirm"[^>]*>', form, re.S).group(0)
        for attribute in ('type="text"', 'autocomplete="off"', 'spellcheck="false"', 'autocapitalize="off"',
                          'class="masked-text"', "data-1p-ignore", 'data-lpignore="true"'):
            self.assertIn(attribute, tag)
        self.assertNotIn("new-password", tag)
        styles = (PROJECT_ROOT / "automator_app" / "static" / "styles.css").read_text(encoding="utf-8")
        self.assertRegex(styles, r"\.masked-text\s*\{[^}]*-webkit-text-security:\s*disc")

    def test_the_import_field_asks_for_the_key_the_backup_was_sealed_with(self):
        """A backup sealed with a key typed for its export opens only with that key, not with the exporting Core
        Hub's: the import field does not send the user to the wrong one."""
        import re  # pylint: disable=import-outside-toplevel

        page = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn("Core Hub storage key the backup was sealed with", page)
        self.assertNotIn("storage key of the exporting installation", page)
        for script in ("app.js", "custom_import.js"):
            with self.subTest(script=script):
                text = (PROJECT_ROOT / "automator_app" / "static" / script).read_text(encoding="utf-8")
                self.assertNotIn("key of the exporting", text)
                self.assertIn("the key typed for its export, else that of the Core Hub that exported it",
                              re.sub(r"'\s*\+\s*'", "", text))


APP_JS = PROJECT_ROOT / "automator_app" / "static" / "app.js"

# The export download of app.js under Node, with a fetch that records the request and answers one warning.
NODE_SCRIPT = r"""
const calls = [];
globalThis.fetch = async (url, init) => {
  calls.push({ url, init });
  return {
    ok: true,
    headers: new Map([['X-Gluesync-Export-Warnings', '["masked: no key"]'],
                      ['Content-Disposition', 'attachment; filename="b.zip"']]),
    blob: async () => 'zip',
  };
};
const assert = (c, m) => { if (!c) { console.error(m, JSON.stringify(calls)); process.exit(1); } };
const withKey = await postExport('/api/export/all-pipelines', { includeSecrets: true, storageKey: 'K-123' }, 'x', 'f');
assert(withKey.filename === 'b.zip' && withKey.warnings.length === 1, 'warnings and filename');
assert(calls[0].init.method === 'POST' && !calls[0].url.includes('K-123'), 'a POST, the key not in the URL');
assert(JSON.parse(calls[0].init.body).storage_key === 'K-123', 'the key in the body');
await postExport('/api/export/all-pipelines', { includeSecrets: false, storageKey: 'K-123' }, 'x', 'f');
assert(JSON.parse(calls[1].init.body).storage_key === null, 'no key without Include secrets');
const refused = (key, confirmation) => {
  try { typedExportKey(true, key, confirmation); return false; } catch (err) { return /differ/.test(err.message); }
};
assert(typedExportKey(true, 'K-123', 'K-123') === 'K-123', 'a key typed twice alike');
assert(refused('K-123', 'K-124') && refused('K-123', '') && refused('', 'K-123'), 'two entries that differ');
assert(typedExportKey(true, '', '') === '', 'no key');
assert(typedExportKey(false, 'K-123', 'other') === '', 'no key without Include secrets');
console.log('ok');
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class ExportDownloadJsTests(unittest.TestCase):
    def test_the_page_posts_the_key_in_the_body_and_reads_the_warnings(self):
        source = APP_JS.read_text(encoding="utf-8")
        helpers = source[source.index("const EXPORT_WARNINGS_HEADER"):source.index("const api = {")]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "t.mjs").write_text(helpers + NODE_SCRIPT, encoding="utf-8")
            proc = subprocess.run(["node", "t.mjs"], cwd=tmp, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)

    def test_every_export_of_the_page_takes_the_key_typed_twice(self):
        """The Export card's key decides alone the key that seals the export: a key mistyped in its hidden field would
        seal secrets that open nowhere, so the page sends it only once its confirmation matches."""
        source = APP_JS.read_text(encoding="utf-8")
        options = source[source.index("const exportOptions = () => {"):]
        options = options[:options.index("};")]
        self.assertIn("typedExportKey(includeSecrets, exportStorageKeyInput", options)
        self.assertIn("exportStorageKeyConfirmInput", options)
        self.assertNotIn("exportStorageKeyInput?.value || '') :", options, "never the first field alone")

    def test_the_page_never_puts_the_key_in_a_url(self):
        for name in ("app.js", "custom_import.js"):
            source = (APP_JS.parent / name).read_text(encoding="utf-8")
            self.assertNotIn("include_secrets', 'true'", source, f"{name}: the export options travel in the body")
            for line in source.splitlines():
                if "storage" in line.lower() and ("`/api/" in line or "URLSearchParams" in line or "?" in line
                                                  and "fetch(" in line):
                    self.fail(f"{name}: the storage key may reach a URL: {line.strip()}")


if __name__ == "__main__":
    unittest.main()
