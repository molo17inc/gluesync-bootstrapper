#!/usr/bin/env python3
"""A job of the session keeps the session it started with (AutomatorState.session_job, commons.core_hub_job).

The Core Hub client is a module global, and a login re-points it; the session's token and base URL are global state
too. The restores, imports, validations, previews and entity runs run in worker threads while the event loop keeps
serving, logins included (the login takes any Core Hub). Without the pin, a login to another Core Hub during a job
would send the rest of the job there (the secrets it opened, in clear, and the first session's token or password), or
the other session's token to the job's own Core Hub. Each job reads the token and the base URL again and again
(Import All once per pipeline, and once more to mark each pipeline completed), so the pin covers what the job's
code reads, not only the client.
"""

import asyncio
import base64
import io
import logging
import sys
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import yaml

logging.disable(logging.CRITICAL)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

import commons  # noqa: E402
import corehub_seal  # noqa: E402
from automator_app import app  # noqa: E402
from automator_app.state import state  # noqa: E402
from utils import sealed_secrets  # noqa: E402
from utils.core_hub_client import CoreHubClient  # noqa: E402

KEY = "a-test-storage-key"
VICTIM = "http://victim-hub.test"
OTHER = "http://other-hub.test"
SMTP_PASSWORD = "smtp-test-pass-1"
CLIENT_SECRET = "oidc-test-secret-2"


def _login(client, base_url, password="test-password"):
    return client.post("/api/login", json={"baseUrl": base_url, "username": "admin", "password": password})


class _HubCase(unittest.TestCase):
    """The real app and client, with only CoreHubClient.request faked: it records where each request went."""

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app.create_app())

    def setUp(self):
        self.calls = []
        lock = threading.Lock()
        calls = self.calls

        def request(client, path, method="GET", token=None, body=None, params=None, headers=None,
                    expected_error_statuses=None):
            with lock:
                calls.append((client.base_url, token, method, path, body))
            if path == "/authentication/login":
                return {"apiToken": f"token-of-{client.base_url.split('//')[-1]}"}
            return {}

        patcher = mock.patch.object(CoreHubClient, "request", new=request)
        patcher.start()
        self.addCleanup(patcher.stop)
        corehub_seal.reset_seal_support_cache()
        self.addCleanup(corehub_seal.reset_seal_support_cache)
        self.addCleanup(state.clear_auth)
        self.addCleanup(commons.configure_core_hub, commons.CORE_HUB_URL)

    def puts_to(self, path):
        return [(base_url, token, body) for base_url, token, method, called, body in self.calls
                if method == "PUT" and called == path]

    def _restore_with_a_login_meanwhile(self, post):
        """Run ``post`` (a restore) in a thread; while it derives the key that opens its first sealed value, log in to
        another Core Hub. The restore's answer."""
        deriving, logged_in = threading.Event(), threading.Event()
        derive = sealed_secrets._derive_key

        def slow_derive(*args, **kwargs):
            deriving.set()
            logged_in.wait(10)
            return derive(*args, **kwargs)

        answers = []
        self.assertEqual(200, _login(self.client, VICTIM).status_code)
        with mock.patch.object(sealed_secrets, "_derive_key", side_effect=slow_derive):
            restore = threading.Thread(target=lambda: answers.append(post()))
            restore.start()
            self.assertTrue(deriving.wait(10), "the restore opens a sealed value")
            self.assertEqual(200, _login(self.client, OTHER).status_code)
            logged_in.set()
            restore.join(30)
        self.assertEqual(1, len(answers))
        self.assertEqual(OTHER, state.base_url, "the other login went through")
        return answers[0]


class LoginDuringARestoreTests(_HubCase):
    def test_the_oidc_restore_puts_the_opened_secret_to_its_own_core_hub_only(self):
        sealer = sealed_secrets.Sealer(KEY, iterations=sealed_secrets.MIN_ITERATIONS)
        oidc = yaml.safe_dump({"oidc_configuration": {
            "enabled": True, "clientId": "gluesync", "clientSecret": sealer.seal(CLIENT_SECRET, "oidc.clientSecret")}})
        files = {"file": ("oidc.yaml", oidc.encode(), "application/x-yaml")}

        response = self._restore_with_a_login_meanwhile(
            lambda: self.client.post("/api/import/oidc", files=files, data={"storageKey": KEY}))

        self.assertEqual(200, response.status_code, response.text)
        puts = self.puts_to("/oidc/configuration")
        self.assertTrue(puts)
        for base_url, token, body in puts:
            self.assertEqual((VICTIM, "token-of-victim-hub.test"), (base_url, token))
        self.assertIn(CLIENT_SECRET, [body.get("clientSecret") for _, _, body in puts])
        self.assertFalse([call for call in self.calls if call[0] == OTHER and call[3] != "/authentication/login"],
                         "nothing of the restore reaches the other Core Hub")

    def test_the_full_backup_restore_puts_the_opened_smtp_password_to_its_own_core_hub_only(self):
        sealer = sealed_secrets.Sealer(KEY, iterations=sealed_secrets.MIN_ITERATIONS)
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zip_file:
            zip_file.writestr("smtp.yaml", yaml.safe_dump({"smtp": {
                "smtpServer": "smtp.example.test", "password": sealer.seal(SMTP_PASSWORD, "smtp.password")}}))
            zip_file.writestr("thresholds.yaml", yaml.safe_dump({"thresholds": {"owner": "victim"}}))
        files = {"file": ("full.zip", archive.getvalue(), "application/zip")}

        response = self._restore_with_a_login_meanwhile(
            lambda: self.client.post("/api/import/full-backup", files=files, data={"storageKey": KEY}))

        self.assertEqual(200, response.status_code, response.text)
        smtp = self.puts_to("/global-config/smtp")
        self.assertEqual([(VICTIM, "token-of-victim-hub.test", SMTP_PASSWORD)],
                         [(base_url, token, body["password"]) for base_url, token, body in smtp])
        self.assertEqual([VICTIM], [base_url for base_url, _, _ in self.puts_to("/global-config/thresholds")],
                         "the sections after it too")
        self.assertFalse([call for call in self.calls if call[0] == OTHER and call[3] != "/authentication/login"])

    def test_the_session_after_the_restore_is_the_other_login(self):
        """The pin is the job's only: the session, and the requests that come after the job, follow the login."""
        self.assertEqual(200, _login(self.client, VICTIM).status_code)
        with state.session_job():
            # from another thread, as another request runs in a context of its own (the test client would run it in
            # a copy of this one)
            answers = []
            login = threading.Thread(target=lambda: answers.append(_login(self.client, OTHER).status_code))
            login.start()
            login.join(30)
            self.assertEqual([200], answers)
            self.assertEqual(VICTIM, commons.active_core_hub_client().base_url)
            self.assertEqual((VICTIM, "token-of-victim-hub.test"), (state.base_url, state.token))
        self.assertEqual(OTHER, commons.active_core_hub_client().base_url)
        self.assertEqual((OTHER, "token-of-other-hub.test"), (state.base_url, state.token))
        commons.fetch_core_hub("/version", token=state.token)
        self.assertEqual((OTHER, "token-of-other-hub.test"), self.calls[-1][:2])


def _pipeline_archive(count=2):
    """A backup of ``count`` pipelines, the secrets of their agents sealed with KEY."""
    sealer = sealed_secrets.Sealer(KEY, iterations=sealed_secrets.MIN_ITERATIONS)
    agents, pipelines = [], []
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for number in range(1, count + 1):
            pipeline_id = f"pipe{number}aaaa"
            source = {"agentType": "SOURCE", "agentTag": "mssql", "agentId": f"src-{number}",
                      "hostCredentials": {"host": "db", "port": 1433, "username": "gs",
                                          "password": sealer.seal(f"host-pass-{number}", "hostCredentials.password")},
                      "customHostCredentials": {}, "specificConfiguration": {}}
            target = {"agentType": "TARGET", "agentTag": "pg", "agentId": f"tgt-{number}",
                      "hostCredentials": {"host": "pg", "port": 5432, "username": "gs",
                                          "password": sealer.seal(f"tgt-pass-{number}", "hostCredentials.password")},
                      "customHostCredentials": {}, "specificConfiguration": {}}
            agents += [source, target]
            pipelines.append({"pipelineId": pipeline_id, "pipelineName": f"Pipeline {number}",
                              "agents": [{key: agent[key] for key in ("agentType", "agentTag", "agentId")}
                                         for agent in (source, target)]})
            archive.writestr(f"backup_Pipeline {number}_{pipeline_id}_20260610_112407.yaml", yaml.safe_dump({
                "exportMetadata": {"pipelineId": pipeline_id, "pipelineName": f"Pipeline {number}"},
                "dbo": {"target": "public", "sourceType": "SQL", "targetType": "SQL",
                        "tables": {"whitelist": ["customers"], "custom": {}}},
            }, sort_keys=False))
        archive.writestr("agents-config.yaml", yaml.safe_dump({"agents": agents, "pipelines": pipelines},
                                                              sort_keys=False))
    return buffer.getvalue()


OPENED = {f"{kind}-pass-{number}" for kind in ("host", "tgt") for number in (1, 2)}


class LoginDuringAnImportTests(unittest.TestCase):
    """Import All reads the session again for each pipeline: a login to another Core Hub in between changes nothing
    for the import, its token or its re-login."""

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app.create_app())

    def setUp(self):
        self.calls = []
        self.lock = threading.Lock()
        self.logged_in = False
        self.expire_once = False
        self.pipelines = 0
        patcher = mock.patch.object(CoreHubClient, "request", new=self._request())
        patcher.start()
        self.addCleanup(patcher.stop)
        corehub_seal.reset_seal_support_cache()
        self.addCleanup(corehub_seal.reset_seal_support_cache)
        self.addCleanup(state.clear_auth)
        self.addCleanup(commons.configure_core_hub, commons.CORE_HUB_URL)

    def _request(self):
        test = self

        def request(client, path, method="GET", token=None, body=None, params=None, headers=None,
                    expected_error_statuses=None):
            with test.lock:
                test.calls.append((client.base_url, token, method, path, body))
            if path == "/authentication/login":
                return {"apiToken": f"token-of-{client.base_url.split('//')[-1]}-{body['password']}"}
            if method == "PUT" and path.endswith("/config/credentials") and not test.logged_in:
                # while the first pipeline binds its agents: a login to another Core Hub, from another request
                test.logged_in = True
                login = threading.Thread(target=_login, args=(test.client, OTHER, "other-pw"))
                login.start()
                login.join(30)
            if (test.expire_once and test.logged_in and client.base_url == VICTIM
                    and token == "token-of-victim-hub.test-victim-pw"):
                # the first request of the import after the other login: its token has expired
                test.expire_once = False
                raise RuntimeError("401 Unauthorized")
            if path == "/pipelines" and method == "POST":
                with test.lock:
                    test.pipelines += 1
                    return {"pipelineId": f"new-{test.pipelines}"}
            if path.endswith("/agents/add"):
                return {"agentId": f"id-{params['agentInternalName']}-{path.split('/')[2]}"}
            if path.endswith("/discovery/tables"):
                return [{"name": "customers", "schema": "dbo"}]
            if path.endswith("/config") and method == "GET":
                pipeline = path.split("/")[2]
                return {"agents": [{"agentId": f"id-mssql-{pipeline}", "agentType": "SOURCE", "agentTag": "mssql"},
                                   {"agentId": f"id-pg-{pipeline}", "agentType": "TARGET", "agentTag": "pg"}]}
            if path == "/pipelines":
                return []
            if path == "/metadata/secrets/seal":
                raise RuntimeError("404 Not Found")
            return {}

        return request

    def _import_all_with_a_login_meanwhile(self):
        self.assertEqual(200, _login(self.client, VICTIM, "victim-pw").status_code)
        files = {"file": ("backup.zip", _pipeline_archive(), "application/zip")}
        response = self.client.post("/api/import/all", files=files, data={"storageKey": KEY})
        self.assertEqual(200, response.status_code, response.text)
        self.assertTrue(self.logged_in)
        self.assertEqual((OTHER, "token-of-other-hub.test-other-pw"), (state.base_url, state.token),
                         "the other login went through")
        login = next(index for index, call in enumerate(self.calls) if call[0] == OTHER)
        return self.calls[login + 1:]

    def assertNothingReachesTheOtherCoreHub(self, after):
        self.assertTrue([call for call in after if call[0] == VICTIM], "the import went on after the login")
        self.assertEqual([], [call[2:4] for call in after if call[0] == OTHER],
                         "no request of the import reaches the Core Hub of the later login")
        self.assertEqual([], [call[2:4] for call in self.calls if call[0] == VICTIM and "other" in str(call[1])],
                         "nor the token of the later login the Core Hub of the import")
        self.assertFalse([call for call in self.calls if call[0] == OTHER
                          and any(secret in str(call[4]) for secret in OPENED)], "nor an opened secret")

    def test_every_pipeline_goes_to_the_core_hub_the_import_started_with(self):
        after = self._import_all_with_a_login_meanwhile()

        self.assertNothingReachesTheOtherCoreHub(after)
        self.assertIn(("POST", "/pipelines"), [call[2:4] for call in after], "the second pipeline after the login")
        self.assertEqual([(VICTIM, "token-of-victim-hub.test-victim-pw")] * 2,
                         [call[:2] for call in after if call[2:4] in (("PUT", "/pipelines/new-1"),
                                                                     ("PUT", "/pipelines/new-2"))],
                         "each pipeline marked completed on its Core Hub, with the import's token")
        credentials = [call for call in self.calls if call[3].endswith("/config/credentials")]
        self.assertEqual({VICTIM}, {call[0] for call in credentials})
        self.assertEqual(OPENED, {call[4]["hostCredentials"]["password"] for call in credentials},
                         "both pipelines, their secrets opened with the key")
        self.assertEqual(2, self.pipelines)

    def test_a_401_after_the_login_re_logs_in_the_import_s_session_to_its_own_core_hub(self):
        self.expire_once = True
        after = self._import_all_with_a_login_meanwhile()

        self.assertNothingReachesTheOtherCoreHub(after)
        logins = [(call[0], call[4]["password"]) for call in self.calls if call[3] == "/authentication/login"]
        self.assertEqual([(VICTIM, "victim-pw"), (OTHER, "other-pw"), (VICTIM, "victim-pw")], logins)
        self.assertEqual("token-of-other-hub.test-other-pw", state.token, "the later session keeps its own token")


def _sealed_by_hub(field):
    """A value of the shape Core Hub's seal route answers (its content does not matter here)."""
    salt, iv, ciphertext = (base64.b64encode(bytes(size)).decode("ascii") for size in (16, 12, 17))
    return f"enc:v1:600000:{salt}:{iv}:{ciphertext}"


class LoginDuringAThreadedRouteTests(unittest.TestCase):
    """The routes that run in a worker thread without being a job of _session_job: a sync route (FastAPI runs it in
    its threadpool), and the async routes that hand work to run_in_threadpool. A login to another Core Hub while
    they run must change nothing for them, as for the imports."""

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app.create_app())

    def setUp(self):
        self.calls = []
        self.lock = threading.Lock()
        self.logged_in = False
        # (method, path) of the request of the route before which another login comes, from another request
        self.login_before = None
        patcher = mock.patch.object(CoreHubClient, "request", new=self._request())
        patcher.start()
        self.addCleanup(patcher.stop)
        corehub_seal.reset_seal_support_cache()
        self.addCleanup(corehub_seal.reset_seal_support_cache)
        self.addCleanup(state.clear_auth)
        self.addCleanup(commons.configure_core_hub, commons.CORE_HUB_URL)

    def login_meanwhile(self):
        """A login to another Core Hub, from another request (another thread, a context of its own)."""
        answers = []
        login = threading.Thread(target=lambda: answers.append(_login(self.client, OTHER).status_code))
        login.start()
        login.join(30)
        self.assertEqual([200], answers)
        self.logged_in = True

    def _request(self):
        test = self

        def request(client, path, method="GET", token=None, body=None, params=None, headers=None,
                    expected_error_statuses=None):
            with test.lock:
                test.calls.append((client.base_url, token, method, path, body))
            if path == "/authentication/login":
                return {"apiToken": f"token-of-{client.base_url.split('//')[-1]}"}
            if (method, path) == test.login_before and not test.logged_in:
                test.login_meanwhile()
            if path == "/global-config/smtp":
                revealed = params == {"include_secrets": "true"}
                return {"smtpServer": "smtp.example.test", "password": SMTP_PASSWORD if revealed else "<hidden>"}
            if path == corehub_seal.SEAL_PATH:
                return {"values": [{"field": item["field"], "value": _sealed_by_hub(item["field"])}
                                   for item in body["values"]], "defaultStorageKey": False}
            if path.endswith("/agents"):
                return [{"agentType": "TARGET", "agentId": "tgt-1"}]
            if path.endswith("/discovery/columns"):
                return {"columns": [{"name": "id"}]}
            return {}

        return request

    def assertOnlyTheLoginReachesTheOtherCoreHub(self):
        self.assertTrue(self.logged_in, "the other login came while the route ran")
        self.assertEqual((OTHER, "token-of-other-hub.test"), (state.base_url, state.token),
                         "the other login went through")
        self.assertEqual([], [call[2:4] for call in self.calls
                              if call[0] == OTHER and call[3] != "/authentication/login"],
                         "no request of the route reaches the Core Hub of the later login")
        self.assertEqual([], [call[2:4] for call in self.calls if call[0] == VICTIM and "other" in str(call[1])],
                         "nor the token of the later login the Core Hub of the route")

    def test_the_full_backup_export_seals_with_its_own_core_hub_only(self):
        """POST /api/export/full-backup (a sync route): the clear secrets it reads go to its own Core Hub to be
        sealed, with its own token, never to the Core Hub of a login that came after it read them."""
        self.assertEqual(200, _login(self.client, VICTIM).status_code)
        self.login_before = ("GET", "/global-config/smtp")

        response = self.client.post("/api/export/full-backup", json={"include_secrets": True})

        self.assertEqual(200, response.status_code, response.text)
        self.assertOnlyTheLoginReachesTheOtherCoreHub()
        seals = [call[:2] for call in self.calls if call[3] == corehub_seal.SEAL_PATH and call[4]["values"]]
        self.assertTrue(seals, "the SMTP password is sealed after the login")
        self.assertEqual({(VICTIM, "token-of-victim-hub.test")}, set(seals))
        self.assertFalse([call for call in self.calls if call[0] == OTHER and SMTP_PASSWORD in str(call[4])])

    def test_the_ai_settings_export_sends_the_current_password_to_its_own_core_hub_only(self):
        self.assertEqual(200, _login(self.client, VICTIM).status_code)
        check = app.ai_settings.check_current_password

        def check_meanwhile(password):
            self.login_meanwhile()  # after the route read the session, before it sends the password
            return check(password)

        with mock.patch.object(app.ai_settings, "check_current_password", side_effect=check_meanwhile):
            self.client.post("/api/export/ai-settings", json={
                "include_secrets": True, "passphrase": "a passphrase of 12+", "current_password": "victim-current-pw"})

        self.assertOnlyTheLoginReachesTheOtherCoreHub()
        exports = [call[:2] for call in self.calls if call[3] == app.ai_settings.EXPORT_PATH]
        self.assertEqual([(VICTIM, "token-of-victim-hub.test")], exports)

    def test_the_entity_plan_preview_reads_the_columns_from_its_own_core_hub(self):
        """The preview reads the target columns lazily, table by table, while it runs."""
        self.assertEqual(200, _login(self.client, VICTIM).status_code)

        def preview(existing_columns=None, **kwargs):
            self.login_meanwhile()
            return {"columns": existing_columns("dbo", "customers")}

        with mock.patch.object(app.entity_plan_runtime, "preview_payload", side_effect=preview):
            response = self.client.post("/api/entities/plan/preview", json={
                "pipelineId": "pipe", "sourceSchema": "dbo", "targetSchema": "public", "tableNames": ["customers"],
                "plan": {}})

        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual({"columns": ["id"]}, response.json())
        self.assertOnlyTheLoginReachesTheOtherCoreHub()
        columns = [call[:2] for call in self.calls if call[3].endswith("/discovery/columns")]
        self.assertEqual([(VICTIM, "token-of-victim-hub.test")], columns)

    def test_the_gs1_save_saves_the_drafts_to_its_own_core_hub(self):
        from automator_app import gs1_routes  # pylint: disable=import-outside-toplevel

        self.assertEqual(200, _login(self.client, VICTIM).status_code)
        plan_id = gs1_routes._keep({"pipelineId": "pipe", "drafts": {"orders": {}}, "existing": {}})

        def save(token, pipeline_id, plan, entities, confirmed):
            self.login_meanwhile()
            commons.fetch_core_hub(f"/pipelines/{pipeline_id}/entities", method="POST", token=token,
                                   body={"entityName": entities[0]})
            return list(entities)

        with mock.patch.object(gs1_routes.gs1_import, "save_drafts", side_effect=save):
            response = self.client.post("/api/gs1/save", json={"planId": plan_id, "entities": ["orders"],
                                                               "confirmed": True})

        self.assertEqual(200, response.status_code, response.text)
        self.assertOnlyTheLoginReachesTheOtherCoreHub()
        saves = [call[:2] for call in self.calls if call[2:4] == ("POST", "/pipelines/pipe/entities")]
        self.assertEqual([(VICTIM, "token-of-victim-hub.test")], saves)


class CoreHubJobTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        calls = self.calls

        def request(client, path, method="GET", token=None, body=None, params=None, headers=None,
                    expected_error_statuses=None):
            calls.append((client.base_url, token, path, body))
            if path == "/authentication/login":
                return {"apiToken": f"token-of-{client.base_url.split('//')[-1]}-{body['password']}"}
            if token in ("expired", "expired-too"):
                raise RuntimeError("401 Unauthorized")
            return {}

        patcher = mock.patch.object(CoreHubClient, "request", new=request)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(commons.clear_token_refresh)
        self.addCleanup(commons.configure_core_hub, commons.CORE_HUB_URL)

    def test_a_job_keeps_its_client_whatever_another_thread_configures(self):
        commons.configure_core_hub(VICTIM, use_ssl=False, skip_verify=False)
        with commons.core_hub_job(VICTIM, use_ssl=False, skip_verify=False):
            thread = threading.Thread(target=commons.configure_core_hub, args=(OTHER,),
                                      kwargs={"use_ssl": False, "skip_verify": False})
            thread.start()
            thread.join()
            self.assertEqual(OTHER, commons.core_hub_client.base_url, "the global client follows the other thread")
            # the job configures the Core Hub of its session again, as each export and restore does: its own client
            self.assertEqual(VICTIM, commons.configure_core_hub(VICTIM, use_ssl=False, skip_verify=False).base_url)
            commons.fetch_core_hub("/global-config/smtp", method="PUT", token="tok", body={"password": "p"})
        self.assertEqual(OTHER, commons.core_hub_client.base_url, "the job never re-points the global client back")
        self.assertEqual(VICTIM, self.calls[-1][0])

    def test_a_job_that_configures_another_core_hub_gets_a_client_of_its_own_and_no_re_login_there(self):
        """The session's password goes to the session's Core Hub only, and the job never re-points the global
        client."""
        commons.configure_core_hub(VICTIM, use_ssl=False, skip_verify=False)
        logins = []
        with commons.core_hub_job(VICTIM, use_ssl=False, skip_verify=False,
                                  refresh=lambda: logins.append(commons.active_core_hub_client().base_url) or "new"):
            commons.configure_core_hub(OTHER, use_ssl=False, skip_verify=False)
            commons.fetch_core_hub("/version", token="tok")
            self.assertEqual(OTHER, self.calls[-1][0])
            with self.assertRaises(RuntimeError):
                commons.fetch_core_hub("/pipelines", token="expired")
        self.assertEqual([], logins, "no re-login of the session to another Core Hub")
        self.assertEqual(VICTIM, commons.core_hub_client.base_url)

    def test_a_job_with_other_ssl_options_for_its_own_core_hub_keeps_its_re_login(self):
        """An entity run may override the SSL options of its session: the same Core Hub, so its re-login stays."""
        logins = []
        with commons.core_hub_job("victim-hub.test", use_ssl=True, skip_verify=True,
                                  refresh=lambda: logins.append("re-login") or "fresh"):
            commons.configure_core_hub("victim-hub.test", use_ssl=False, skip_verify=False)
            commons.fetch_core_hub("/pipelines", token="expired")
        self.assertEqual(["re-login"], logins)
        self.assertEqual(("http://victim-hub.test", "fresh", "/pipelines"), self.calls[-1][:3])

    def test_a_job_reads_the_global_client_and_its_configuration_as_one(self):
        """A job that starts while a login re-points the global client never pairs its configuration with the other
        Core Hub's client."""
        commons.configure_core_hub(VICTIM, use_ssl=False, skip_verify=False)
        with commons._core_hub_config_lock:
            # a login half done: the client of the other Core Hub, the configuration not yet
            commons.set_core_hub_client(CoreHubClient(OTHER, use_ssl=False))
            started = []
            job = threading.Thread(target=lambda: started.append(self._client_of_a_job_for(VICTIM)))
            job.start()
            job.join(0.5)
            self.assertEqual([], started, "the job waits for the configuration")
            commons.set_core_hub_client(CoreHubClient(VICTIM, use_ssl=False))
        job.join(10)
        self.assertEqual([VICTIM], started)

    @staticmethod
    def _client_of_a_job_for(base_url):
        with commons.core_hub_job(base_url, use_ssl=False, skip_verify=False):
            return commons.active_core_hub_client().base_url

    def test_the_worker_of_a_session_job_runs_with_the_pin(self):
        commons.configure_core_hub(VICTIM, use_ssl=False, skip_verify=False)
        state.set_auth("victim-token", VICTIM, use_ssl=False, skip_verify=False)
        self.addCleanup(state.clear_auth)

        def job():
            commons.set_core_hub_client(CoreHubClient(OTHER, use_ssl=False))  # a login meanwhile
            state.set_auth("other-token", OTHER, use_ssl=False, skip_verify=False)
            return (commons.active_core_hub_client().base_url, state.base_url, state.token, state.chronos_token,
                    threading.get_ident())

        *session, thread = asyncio.run(app._session_job(job))
        self.assertEqual([VICTIM, VICTIM, "victim-token", "victim-token"], session)
        self.assertNotEqual(threading.get_ident(), thread, "in a worker thread")
        self.assertEqual((OTHER, "other-token"), (state.base_url, state.token), "the session is the later login's")

    def test_the_re_login_compares_and_sets_the_session_under_the_lock_of_login_and_logout(self):
        """Else a login between the comparison and the write would get the token of the session before it."""
        commons.configure_core_hub(VICTIM, use_ssl=False, skip_verify=False)
        state.set_auth("expired", VICTIM, use_ssl=False, skip_verify=False, username="admin", password="victim-pw")
        self.addCleanup(state.clear_auth)
        held = []

        class Generation(int):
            def __eq__(self, other):
                held.append(state._lock.locked())
                return int(self) == other

            __hash__ = int.__hash__

        state._session_generation = Generation(state._session_generation)
        self.assertEqual("token-of-victim-hub.test-victim-pw", state._refresh_fn())
        self.assertEqual([True], held)
        self.assertEqual("token-of-victim-hub.test-victim-pw", state.token)

    def test_the_re_login_of_a_job_is_the_one_of_its_session_through_its_client_for_the_job_only(self):
        """A 401 during the job: the re-login of the session that started it, to its own Core Hub; never the
        password of a later session sent to the job's Core Hub, nor the job's new token given to the later session."""
        commons.configure_core_hub(VICTIM, use_ssl=False, skip_verify=False)
        state.set_auth("expired", VICTIM, use_ssl=False, skip_verify=False, username="admin", password="victim-pw")
        self.addCleanup(state.clear_auth)
        with state.session_job():
            # another login meanwhile, from another request
            thread = threading.Thread(target=lambda: (
                commons.configure_core_hub(OTHER, use_ssl=False, skip_verify=False),
                state.set_auth("expired-too", OTHER, use_ssl=False, skip_verify=False, username="admin",
                               password="other-pw")))
            thread.start()
            thread.join()
            commons.fetch_core_hub("/pipelines", token="expired")
            job_token = commons.current_core_hub_token("expired")

        logins = [call for call in self.calls if call[2] == "/authentication/login"]
        self.assertEqual([(VICTIM, "victim-pw")], [(url, body["password"]) for url, _, _, body in logins])
        self.assertEqual((VICTIM, "token-of-victim-hub.test-victim-pw", "/pipelines"), self.calls[-1][:3])
        self.assertEqual("token-of-victim-hub.test-victim-pw", job_token)
        self.assertEqual("expired-too", state.token, "the later session keeps its own token")
        self.assertEqual("expired-too", commons.current_core_hub_token("expired-too"), "outside the job too")


if __name__ == "__main__":
    unittest.main()
