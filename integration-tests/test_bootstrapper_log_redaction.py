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
# The connection secrets of an agent that CoreHub's rule names besides the passwords and keys above.
CONNECTION_SECRETS = ("jdbc:sqlserver://db;password=cs-pass", "azure-account-key==", "aws-access-key",
                      "a-credential-value", "specific-cs", "X-Credential-value")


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

    def test_courier_auth_and_every_header_value_are_hidden(self):
        """Every header value of a Courier endpoint, whatever the header's name, as the export seals them all."""
        courier = {"collections": [{
            "name": "demo-api",
            "auth": {"type": "ApiKey", "location": "HEADER", "name": "X-Key", "value": "sk-live-123"},
            "endpoints": [{"headers": [
                {"name": "Authorization", "valueTemplate": "Bearer eyJ.session.token"},
                {"name": "Content-Type", "valueTemplate": "application/json"},
                {"name": "X-Hook-Key", "valueTemplate": "test-hk-2"},
                {"name": "Cookie", "valueTemplate": "sess=test-4", "description": "the session cookie"},
            ]}],
        }, {"name": "basic", "auth": {"type": "Basic", "username": "admin", "password": "hunter2-admin"}},
           {"name": "bearer", "auth": {"type": "Bearer", "token": "eyJ.session.token"}}]}
        hidden = redact(courier)["collections"]
        self.assertEqual({"type": "ApiKey", "location": "HEADER", "name": "X-Key", "value": REDACTED}, hidden[0]["auth"])
        headers = hidden[0]["endpoints"][0]["headers"]
        self.assertEqual([REDACTED] * 4, [header["valueTemplate"] for header in headers])
        self.assertEqual(["Authorization", "Content-Type", "X-Hook-Key", "Cookie"], [header["name"] for header in headers])
        self.assertEqual("the session cookie", headers[3]["description"])
        self.assertEqual({"type": "Basic", "username": "admin", "password": REDACTED}, hidden[1]["auth"])
        self.assertEqual({"type": "Bearer", "token": REDACTED}, hidden[2]["auth"])

    def test_connection_strings_account_keys_access_keys_and_credentials_are_hidden(self):
        """CoreHub's rule names these keys a secret too (pass(word)?|secret|token|private_?key|credential|api_?key|
        access_?key|account_?key|connection_?string): the answer of /pipelines/{id}/config?include_secrets=true holds
        them in clear."""
        config = {"agents": [{
            "agentTag": "azure",
            "hostCredentials": {"host": "db", "port": 1433, "username": "gs", "password": "hunter2-admin",
                                "connectionString": "jdbc:sqlserver://db;password=cs-pass"},
            "hostCredentialsCustomProperties": {"azureAccountKey": "azure-account-key==",
                                                "AWS_ACCESS_KEY": "aws-access-key",
                                                "credential": "a-credential-value", "region": "eu-west-1",
                                                "hasCredential": True, "credentialsFile": None},
            "specificConfiguration": {"connection_string": "specific-cs", "pollingIntervalMs": 1000},
            "courier": {"headers": [{"name": "X-Credential", "valueTemplate": "X-Credential-value"}]},
        }]}
        hidden = redact(config)["agents"][0]
        self.assertEqual({"host": "db", "port": 1433, "username": "gs", "password": REDACTED,
                          "connectionString": REDACTED}, hidden["hostCredentials"])
        self.assertEqual({"azureAccountKey": REDACTED, "AWS_ACCESS_KEY": REDACTED, "credential": REDACTED,
                          "region": "eu-west-1", "hasCredential": True, "credentialsFile": None},
                         hidden["hostCredentialsCustomProperties"])
        self.assertEqual({"connection_string": REDACTED, "pollingIntervalMs": 1000}, hidden["specificConfiguration"])
        self.assertEqual(REDACTED, hidden["courier"]["headers"][0]["valueTemplate"])
        for secret in CONNECTION_SECRETS:
            self.assertNotIn(secret, repr(hidden))

    def test_a_map_of_credentials_stays_readable_key_by_key(self):
        """``credential`` names a secret when it holds one value: the maps of credentials (the connection of an
        agent), and the maps in a list under it, keep their host, port and flags readable, as CoreHub's rule recurses
        into maps."""
        body = {"credentials": {"host": "db", "password": "p"}, "customHostCredentials": {"region": "eu"},
                "credentialsPending": [{"agentTag": "mssql", "reason": "sign-in"}], "hasCredentials": True}
        self.assertEqual({"credentials": {"host": "db", "password": REDACTED},
                          "customHostCredentials": {"region": "eu"},
                          "credentialsPending": [{"agentTag": "mssql", "reason": "sign-in"}],
                          "hasCredentials": True}, redact(body))

    def test_the_pass_branch_of_corehubs_rule_is_hidden(self):
        """CoreHub's rule names a key with ``pass`` a secret (``pass(word)?``): the export seals ``passwd``,
        ``sshPass`` or ``keystorePass`` of the custom credentials and of the specific configuration, so the debug log
        hides them. A flag stays readable (``bypass: false``)."""
        body = {"customHostCredentials": {"passwd": "test-pw-1", "sshPass": "test-pw-2", "keystorePass": "test-pw-3",
                                          "pass": "test-pw-4", "region": "eu", "bypass": False, "passive": True},
                "specificConfiguration": {"sslKeyPass": "test-pw-5", "db_pass": 1234, "pollingIntervalMs": 1000}}
        self.assertEqual({"customHostCredentials": {"passwd": REDACTED, "sshPass": REDACTED, "keystorePass": REDACTED,
                                                    "pass": REDACTED, "region": "eu", "bypass": False,
                                                    "passive": True},
                          "specificConfiguration": {"sslKeyPass": REDACTED, "db_pass": REDACTED,
                                                    "pollingIntervalMs": 1000}}, redact(body))

    def test_each_value_of_a_list_under_a_secret_key_is_hidden(self):
        """CoreHub's rule seals the values of a list one by one, under the key of the list: so does the log."""
        body = {"customHostCredentials": {"credentials": ["test-cred-1", "test-cred-2"], "sshPasses": [["test-pw-3"]],
                                          "hosts": ["db1", "db2"],
                                          "credentialSets": [{"host": "db", "credential": "test-cred-4"}]}}
        self.assertEqual({"customHostCredentials": {"credentials": [REDACTED, REDACTED], "sshPasses": [[REDACTED]],
                                                    "hosts": ["db1", "db2"],
                                                    "credentialSets": [{"host": "db", "credential": REDACTED}]}},
                         redact(body))

    def test_a_scalar_is_hidden_exactly_when_corehubs_rule_names_its_key_a_secret(self):
        """The redaction covers CoreHub's rule (utils.sealed_secrets.SECRET_KEY_PATTERN, which the export seals by),
        with case and separators ignored as the export's keys come in either form."""
        from utils import redact as redaction  # pylint: disable=import-outside-toplevel
        from utils.sealed_secrets import SECRET_KEY_PATTERN  # pylint: disable=import-outside-toplevel

        self.assertEqual((SECRET_KEY_PATTERN.pattern, SECRET_KEY_PATTERN.flags),
                         (redaction.SECRET_KEY_PATTERN.pattern, redaction.SECRET_KEY_PATTERN.flags),
                         "the rule the log hides by is the one the export seals by")

        keys = ("password", "passwd", "sshPass", "secret", "clientSecret", "token", "private_key", "privateKey",
                "credential", "awsCredential", "api_key", "apiKey", "access_key", "AWS_ACCESS_KEY", "account_key",
                "azureAccountKey", "connection_string", "connection-string", "connectionString",
                "host", "port", "region", "username", "database", "pollingIntervalMs", "keyAlias", "schema")
        for key in keys:
            with self.subTest(key=key):
                names_secret = bool(SECRET_KEY_PATTERN.search(key) or SECRET_KEY_PATTERN.search(key.replace("-", "_")))
                self.assertEqual(names_secret, redact({key: "test-value"})[key] == REDACTED)

    def test_every_custom_header_of_a_webhook_and_the_credentials_of_its_url_are_hidden(self):
        """The export counts every custom header value of a webhook as a secret, whatever the header's name, and a
        URL with a user part or a query string: the log hides them (Core Hub's webhook GET and the restore's PUT), and
        the URL's path too, which may be a credential no rule can tell apart (Slack, Teams, Discord)."""
        webhooks = [{"id": "w1", "name": "ops", "webhookSecret": "test-sig-1", "enabled": True,
                     "webhookUrl": "https://admin:test-pw-2@hooks.example.test:8443/ops?token=test-tok-3",
                     "customHeaders": {"Authorization": "Bearer test-tok-4", "X-Hook-Key": "test-hk-5",
                                       "Cookie": "sess=test-6", "X-Optional": None}},
                    {"id": "w2", "webhookUrl": "https://hooks.example.test/audit", "customHeaders": {}}]
        hidden = redact(webhooks)
        self.assertEqual({"Authorization": REDACTED, "X-Hook-Key": REDACTED, "Cookie": REDACTED, "X-Optional": None},
                         hidden[0]["customHeaders"])
        self.assertEqual(REDACTED, hidden[0]["webhookSecret"])
        self.assertEqual(f"https://{REDACTED}@hooks.example.test:8443/{REDACTED}?{REDACTED}", hidden[0]["webhookUrl"])
        self.assertEqual({**webhooks[1], "webhookUrl": f"https://hooks.example.test/{REDACTED}"}, hidden[1],
                         "the path of a URL is hidden, the rest stays readable")
        self.assertEqual("https://hooks.example.test/", redact({"webhookUrl": "https://hooks.example.test/"})["webhookUrl"],
                         "a URL with nothing but its root stays as it is")
        self.assertEqual(("w1", "ops", True), (hidden[0]["id"], hidden[0]["name"], hidden[0]["enabled"]))
        self.assertEqual(REDACTED, redact({"webhookUrl": "http://[::1/broken"})["webhookUrl"], "not a URL: hidden")

    def test_a_webhook_url_with_a_user_part_alone_is_hidden_as_the_export_counts_it(self):
        """A token as the user of the URL (``https://TOKEN@host``), or a password left empty: the export counts it
        as a secret in clear, and the log hides the whole user part."""
        for url in ("https://test-tok-value@hooks.example.test/h", "https://sk_test_x:@hooks.example.test/h",
                    "https://admin:test-pw@hooks.example.test/h"):
            with self.subTest(url=url):
                self.assertEqual(f"https://{REDACTED}@hooks.example.test/{REDACTED}",
                                 redact({"webhookUrl": url})["webhookUrl"])

    def test_a_url_quoted_by_the_error_message_of_a_webhook_delivery_is_hidden(self):
        """Core Hub keeps in a delivery log or dead letter what its HTTP client said of a delivery that failed,
        the URL it could not reach included: its user part, path and query string are hidden, the rest stays
        readable."""
        deliveries = [
            {"id": "d1", "webhookName": "ops", "success": False, "errorMessage":
                "Request timeout has expired [url=https://hooks.example.test/in?token=test-tok-77, "
                "request_timeout=30000 ms]"},
            {"id": "d2", "errorMessage": "Socket timeout has expired [url=https://test-tok-78@hooks.example.test/h, "
                                         "socket_timeout=10000] ms"},
            {"id": "d3", "errorMessage": "failed: https://admin:test-pw-79@[::1]:8443/x?sig=test-sig-80."},
            {"id": "d4", "errorMessage": "Webhook delivery failed with status 500 (https://hooks.example.test/h?)"},
            {"id": "d5", "errorMessage": None, "success": True},
        ]
        hidden = redact(deliveries)
        self.assertEqual("Request timeout has expired [url=https://hooks.example.test/***?***, "
                         "request_timeout=30000 ms]", hidden[0]["errorMessage"])
        self.assertEqual("Socket timeout has expired [url=https://***@hooks.example.test/***, socket_timeout=10000] ms",
                         hidden[1]["errorMessage"])
        self.assertEqual("failed: https://***@[::1]:8443/***?***.", hidden[2]["errorMessage"])
        self.assertEqual("Webhook delivery failed with status 500 (https://hooks.example.test/***?)",
                         hidden[3]["errorMessage"], "a path is hidden even without any other credential")
        self.assertEqual(deliveries[4:], hidden[4:])
        self.assertEqual(("d1", "ops", False), (hidden[0]["id"], hidden[0]["webhookName"], hidden[0]["success"]))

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

    def test_the_pipeline_config_with_secrets_logs_no_connection_secret(self):
        """commons.get_pipeline_config asks Core Hub with include_secrets=true: its debug log must not show them."""
        client = mock.Mock()
        client.request.return_value = {"agents": [{
            "hostCredentials": {"host": "db", "password": "hunter2-admin",
                                "connectionString": "jdbc:sqlserver://db;password=cs-pass"},
            "hostCredentialsCustomProperties": {"azureAccountKey": "azure-account-key==",
                                                "accessKey": "aws-access-key", "credential": "a-credential-value"},
            "specificConfiguration": {"connectionString": "specific-cs"},
        }]}
        with mock.patch.object(commons, "core_hub_client", client), \
                self.assertLogs(commons.logger.name, level=logging.DEBUG) as logs:
            commons.get_pipeline_config("eyJ.session.token", "pipe", use_cache=False)
        log = "\n".join(logs.output)
        for secret in SECRETS + CONNECTION_SECRETS:
            self.assertNotIn(secret, log)
        self.assertIn('"host": "db"', log)
        self.assertIn("/pipelines/pipe/config", log)

    def test_a_credential_in_the_path_of_a_webhook_url_is_not_logged(self):
        """Slack, Teams and Discord put the credential in the URL's path: the export cannot count it, the log hides
        it, in the webhook's URL and in a delivery's error message alike; the host stays readable."""
        url = "https://hooks.slack.test/services/T0TEST/B0TEST/test-path-secret-99"
        webhooks = [{"id": "w1", "webhookUrl": url}]
        deliveries = [{"id": "d1", "errorMessage": f"Request timeout has expired [url={url}, request_timeout=1 ms]"}]
        with self.assertLogs(commons.logger.name, level=logging.DEBUG) as logs:
            commons._log_core_hub_response("GET", "/global-config/webhooks", webhooks, 0.01)
            commons._log_core_hub_response("GET", "/global-config/webhooks/delivery-logs", deliveries, 0.01)
        log = "\n".join(logs.output)
        self.assertNotIn("test-path-secret-99", log)
        self.assertNotIn("T0TEST", log)
        self.assertIn("https://hooks.slack.test/***", log)

    def test_the_webhooks_answer_logs_no_webhook_secret(self):
        """The full backup reads GET /global-config/webhooks, and the restore PUTs it back: their debug log hides
        every custom header value, not only the ones whose name looks like a credential."""
        webhooks = [{"webhookSecret": "sig-AAA", "webhookUrl": "https://hooks.example.test/h?code=url-EEE",
                     "customHeaders": {"Authorization": "Bearer tok-BBB", "X-Hook-Key": "hk-CCC",
                                       "Cookie": "sess=DDD"}}]
        with self.assertLogs(commons.logger.name, level=logging.DEBUG) as logs:
            commons._log_core_hub_response("GET", "/global-config/webhooks", webhooks, 0.01)
            commons._log_core_hub_request("PUT", "/global-config/webhooks", webhooks, None, None)
        log = "\n".join(logs.output)
        for secret in ("sig-AAA", "tok-BBB", "hk-CCC", "sess=DDD", "url-EEE"):
            self.assertNotIn(secret, log)
        self.assertIn("X-Hook-Key", log)
        self.assertIn("hooks.example.test/***", log)

    def test_the_webhook_deliveries_answer_logs_no_url_credential(self):
        """The full backup reads GET /global-config/webhooks/delivery-logs and /dead-letters: the error message of a
        delivery that failed quotes the URL Core Hub could not reach."""
        deliveries = [{"id": "d1", "webhookName": "ops", "success": False,
                       "errorMessage": "Request timeout has expired [url=https://hooks.example.test/in?token=tok-FFF, "
                                       "request_timeout=30000 ms]"}]
        with self.assertLogs(commons.logger.name, level=logging.DEBUG) as logs:
            commons._log_core_hub_response("GET", "/global-config/webhooks/delivery-logs", deliveries, 0.01)
        log = "\n".join(logs.output)
        self.assertNotIn("tok-FFF", log)
        self.assertIn("Request timeout has expired [url=https://hooks.example.test/***?***", log)

    def test_the_courier_endpoints_answer_logs_no_header_value(self):
        """An export with secrets reads GET /api-agent/endpoints?include_secrets=true (courier_export): its debug log
        hides every header value, not only the ones whose name looks like a credential."""
        endpoints = [{"name": "customers", "method": "POST", "headers": [
            {"name": "Authorization", "valueTemplate": "Bearer test-tok-1"},
            {"name": "X-Hook-Key", "valueTemplate": "test-hk-2"},
            {"name": "X-Signature", "valueTemplate": "test-sig-3"},
            {"name": "Cookie", "valueTemplate": "sess=test-4"},
        ]}]
        with self.assertLogs(commons.logger.name, level=logging.DEBUG) as logs:
            commons._log_core_hub_response("GET", "/api-agent/endpoints?include_secrets=true", endpoints, 0.01)
        log = "\n".join(logs.output)
        for secret in ("test-tok-1", "test-hk-2", "test-sig-3", "sess=test-4"):
            self.assertNotIn(secret, log)
        self.assertIn("X-Signature", log)
        self.assertIn("customers", log)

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
