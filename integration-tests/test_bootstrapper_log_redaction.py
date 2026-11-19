#!/usr/bin/env python3
"""Credentials never reach the Bootstrapper's debug log.

fetch_core_hub logs every request and response at DEBUG, and the demo kits ship that level to ELK. The admin
login (password, apiToken), the AI settings export (passphrase, currentPassword) and the Authorization header
of a certificate upload must show as *** there.
"""

import io
import logging
import sys
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import commons  # noqa: E402
from utils.redact import REDACTED, redact  # noqa: E402

SECRETS = ("hunter2-admin", "a passphrase of twelve+", "the current password", "eyJ.session.token", "sk-live-123")


class RedactTests(unittest.TestCase):
    def test_credentials_are_hidden_at_any_depth(self):
        body = {
            "username": "admin",
            "password": "hunter2-admin",
            "currentPassword": "the current password",
            "bundle": {"providers": [{"name": "OpenAI", "apiKey": "sk-live-123"}], "secrets": {"cipher": "x"}},
            "hostCredentials": {"host": "db", "password": "p", "private_key": "k"},
            "Authorization": "Bearer eyJ.session.token",
        }
        hidden = redact(body)
        self.assertEqual("admin", hidden["username"])
        self.assertEqual("OpenAI", hidden["bundle"]["providers"][0]["name"])
        self.assertEqual("db", hidden["hostCredentials"]["host"])
        for path in (("password",), ("currentPassword",), ("bundle", "providers", 0, "apiKey"), ("bundle", "secrets"),
                     ("hostCredentials", "password"), ("hostCredentials", "private_key"), ("Authorization",)):
            value = hidden
            for step in path:
                value = value[step]
            self.assertEqual(REDACTED, value, path)

    def test_flags_and_empty_values_stay_readable(self):
        self.assertEqual({"includeSecrets": True, "hasApiKey": False, "currentPassword": None},
                         redact({"includeSecrets": True, "hasApiKey": False, "currentPassword": None}))

    def test_courier_auth_and_credential_headers_are_hidden(self):
        courier = {"collections": [{
            "name": "demo-api",
            "auth": {"type": "ApiKey", "location": "HEADER", "name": "X-Key", "value": "sk-live-123"},
            "endpoints": [{"headers": [
                {"name": "Authorization", "valueTemplate": "Bearer eyJ.session.token"},
                {"name": "Content-Type", "valueTemplate": "application/json"},
            ]}],
        }, {"name": "basic", "auth": {"type": "Basic", "username": "admin", "password": "hunter2-admin"}},
           {"name": "bearer", "auth": {"type": "Bearer", "token": "eyJ.session.token"}}]}
        hidden = redact(courier)["collections"]
        self.assertEqual({"type": "ApiKey", "location": "HEADER", "name": "X-Key", "value": REDACTED}, hidden[0]["auth"])
        headers = hidden[0]["endpoints"][0]["headers"]
        self.assertEqual(REDACTED, headers[0]["valueTemplate"])
        self.assertEqual("application/json", headers[1]["valueTemplate"])
        self.assertEqual({"type": "Basic", "username": "admin", "password": REDACTED}, hidden[1]["auth"])
        self.assertEqual({"type": "Bearer", "token": REDACTED}, hidden[2]["auth"])

    def test_the_original_is_not_changed(self):
        body = {"password": "hunter2-admin"}
        redact(body)
        self.assertEqual({"password": "hunter2-admin"}, body)


class DebugLogTests(unittest.TestCase):
    def setUp(self):
        # Other test modules switch logging off with logging.disable when imported: this test reads the log.
        previous = logging.root.manager.disable
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, previous)

    def _debug_log_of(self, path, body, response):
        client = mock.Mock()
        client.request.return_value = response
        with mock.patch.object(commons, "core_hub_client", client), \
                self.assertLogs(commons.logger.name, level=logging.DEBUG) as logs:
            commons.fetch_core_hub(path, method="POST", token="eyJ.session.token", body=body)
        return "\n".join(logs.output)

    def test_login_and_ai_settings_export_log_no_credential(self):
        login_log = self._debug_log_of("/authentication/login", {"username": "admin", "password": "hunter2-admin"},
                                       {"apiToken": "eyJ.session.token", "changeRequired": False})
        export_log = self._debug_log_of(
            "/ai-studio/settings/export",
            {"includeSecrets": True, "passphrase": "a passphrase of twelve+", "currentPassword": "the current password"},
            {"format": "gluesync-ai-settings", "providers": [{"name": "OpenAI", "apiKey": "sk-live-123"}]},
        )
        for log in (login_log, export_log):
            for secret in SECRETS:
                self.assertNotIn(secret, log)
        self.assertIn("/authentication/login", login_log)
        self.assertIn('"includeSecrets": true', export_log)
        self.assertIn(REDACTED, export_log)

    def test_the_seal_request_logs_the_field_paths_and_no_secret(self):
        seal_log = self._debug_log_of(
            "/metadata/secrets/seal",
            {"values": [{"field": "specificConfiguration.connectionString", "value": "hunter2-admin"},
                        {"field": "courier.endpoint.headers.0.valueTemplate", "value": "sk-live-123"}]},
            {"values": [{"field": "specificConfiguration.connectionString", "value": "enc:v1:600000:a:b:c"}],
             "defaultStorageKey": False},
        )
        for secret in SECRETS:
            self.assertNotIn(secret, seal_log)
        self.assertIn("specificConfiguration.connectionString", seal_log)
        self.assertIn(REDACTED, seal_log)


class RecordRedactionTests(unittest.TestCase):
    """The Automator hides the secrets of every log record it makes (automator_app.app's log record factory),
    keeping the record's arguments in their shape: uvicorn's access formatter unpacks them."""

    SECRET = "the-secret-123"

    @classmethod
    def setUpClass(cls):
        import automator_app.app  # noqa: F401  pylint: disable=import-outside-toplevel,unused-import
        import import_plan  # pylint: disable=import-outside-toplevel

        cls.registry = import_plan.SECRETS

    def setUp(self):
        previous = logging.root.manager.disable
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, previous)
        owner = object()
        self.registry.add(owner, [self.SECRET])
        self.addCleanup(self.registry.discard, owner)
        self.stream = io.StringIO()
        self.errors = []
        self.logger = logging.getLogger("test.record.redaction")
        self.logger.propagate = False
        self.logger.setLevel(logging.INFO)

    def _logged(self, formatter, message, *args):
        """What a handler with ``formatter`` writes for ``message % args``; a formatting error fails the test."""
        handler = logging.StreamHandler(self.stream)
        handler.setFormatter(formatter)
        handler.handleError = lambda record: self.errors.append(sys.exc_info()[1])
        self.logger.addHandler(handler)
        try:
            self.logger.info(message, *args)
        finally:
            self.logger.removeHandler(handler)
        self.assertEqual([], self.errors, "a logging error")
        return self.stream.getvalue()

    def _access_line(self, path, status):
        from uvicorn.logging import AccessFormatter  # pylint: disable=import-outside-toplevel

        formatter = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False)
        return self._logged(formatter, '%s - "%s %s HTTP/%s" %d', "127.0.0.1:5000", "GET", path, "1.1", status)

    def test_uvicorns_access_line_of_a_refused_url_with_a_storage_key(self):
        line = self._access_line("/api/export/all-pipelines?include_secrets=true&storage_key=TOPSECRETKEY", 400)
        self.assertNotIn("TOPSECRETKEY", line)
        self.assertEqual('127.0.0.1:5000 - "GET /api/export/all-pipelines?include_secrets=true&storage_key=*** '
                         'HTTP/1.1" 400 Bad Request\n', line)

    def test_uvicorns_access_line_without_a_secret_is_unchanged(self):
        self.assertEqual('127.0.0.1:5000 - "GET /api/export/all-pipelines HTTP/1.1" 200 OK\n',
                         self._access_line("/api/export/all-pipelines", 200))

    def test_the_arguments_keep_their_shape(self):
        records = []
        handler = logging.Handler()
        handler.emit = records.append
        self.logger.addHandler(handler)
        try:
            self.logger.info("sent %s to %s (%d)", self.SECRET, "host", 3)
            self.logger.info("sent %(secret)s", {"secret": self.SECRET})
        finally:
            self.logger.removeHandler(handler)
        self.assertEqual(("***", "host", 3), records[0].args)
        self.assertEqual("sent *** to host (3)", records[0].getMessage())
        self.assertEqual("sent ***", records[1].getMessage())

    def test_a_secret_across_the_format_and_an_argument_is_hidden_too(self):
        line = self._logged(logging.Formatter("%(message)s"), "password=%s and %d more", "not-registered", 2)
        self.assertNotIn("not-registered", line)
        self.assertIn("password=***", line)
        line = self._logged(logging.Formatter("%(message)s"), f"the key {self.SECRET} with %s", "an argument")
        self.assertNotIn(self.SECRET, line)


if __name__ == "__main__":
    unittest.main()
