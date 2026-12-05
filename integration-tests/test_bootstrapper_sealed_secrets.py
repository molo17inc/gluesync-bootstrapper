#!/usr/bin/env python3
"""Offline tests for utils/sealed_secrets.py: the enc:v1 scheme CoreHub's metadata export shares with the Automator."""

import base64
import sys
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from utils import sealed_secrets  # noqa: E402
from utils.sealed_secrets import (  # noqa: E402
    MASKED_SECRET,
    MIN_ITERATIONS,
    Opener,
    Sealer,
    SealedSecretError,
    is_masked,
    is_sealed,
    open_sealed,
    write_secrets,
)

STORAGE_KEY = "a-storage-key-of-its-own"
PASSWORD = "hostCredentials.password"

# Sealed by CoreHub's MetadataSecretBox test vector: salt 0..15, IV 16..27, 100 000 iterations. The same value is
# opened by MetadataSecretBoxTest in gluesync-kotlin, so the two implementations stay one scheme.
COREHUB_VECTOR = "enc:v1:100000:AAECAwQFBgcICQoLDA0ODw==:EBESExQVFhcYGRob:z9z20+QCsv6lAwsS8H46rzMG/lr83j89uFfiR0rN1iY="


def _sealer():
    return Sealer(STORAGE_KEY, iterations=MIN_ITERATIONS)


def _with_salt(sealed, index):
    """``sealed`` with a salt of its own (the ``index``-th): it derives a key of its own, and does not open."""
    parts = sealed.split(":")
    parts[3] = base64.b64encode(index.to_bytes(16, "big")).decode("ascii")
    return ":".join(parts)


class SchemeTests(unittest.TestCase):
    def test_a_value_sealed_by_corehub_opens(self):
        self.assertEqual("s3cr3t-pässword", Opener(STORAGE_KEY).open(COREHUB_VECTOR, PASSWORD))

    def test_a_sealed_value_opens_to_the_secret(self):
        sealed = _sealer().seal("s3cr3t-pässword", PASSWORD)
        self.assertEqual("s3cr3t-pässword", Opener(STORAGE_KEY).open(sealed, PASSWORD))

    def test_the_format_names_the_scheme_the_iterations_and_the_salt(self):
        sealed = _sealer().seal("s3cr3t", PASSWORD)
        prefix, version, iterations, salt, initialization_vector, ciphertext = sealed.split(":")
        self.assertEqual(("enc", "v1", "100000"), (prefix, version, iterations))
        self.assertEqual((16, 12, len("s3cr3t") + 16), tuple(len(base64.b64decode(part)) for part in (salt, initialization_vector, ciphertext)))

    def test_an_export_seals_with_600_000_iterations_unless_told_otherwise(self):
        self.assertEqual("600000", Sealer(STORAGE_KEY).seal("s3cr3t", PASSWORD).split(":")[2])

    def test_one_export_shares_its_salt_and_draws_an_iv_per_value(self):
        sealer = _sealer()
        first, second = sealer.seal("same", PASSWORD), sealer.seal("same", PASSWORD)
        self.assertEqual(first.split(":")[3], second.split(":")[3])
        self.assertNotEqual(first.split(":")[4], second.split(":")[4])

    def test_the_shared_vector_opens_with_its_key_padded_with_ascii_whitespace_only(self):
        """The vector Core Hub's own test opens too: a storage key written with ASCII whitespace around it (in
        bootstrap-core-hub.json, typed, in GLUESYNC_STORAGE_KEY) is the same key on both sides; with any other
        character around it (a no-break space, an em space, an ideographic space, U+001C, which Kotlin's trim() would
        strip) it is another key on both sides. Core Hub strips with trim { it in " \t\n\r\u000B\u000C" }."""
        from utils.storage_key import given_storage_key  # pylint: disable=import-outside-toplevel

        for padding in (" ", "\t", "\n", "\r\n", "\x0b", "\x0c"):
            with self.subTest(padding=repr(padding)):
                key = given_storage_key(f"{padding}{STORAGE_KEY}{padding}").value
                self.assertEqual("s3cr3t-pässword", Opener(key).open(COREHUB_VECTOR, PASSWORD))
        for kept in ("\xa0", "\u2003", "\u3000", "\x1c"):
            with self.subTest(kept=repr(kept)):
                key = given_storage_key(f"{kept}{STORAGE_KEY}\n").value
                with self.assertRaisesRegex(SealedSecretError, "another storage key"):
                    Opener(key).open(COREHUB_VECTOR, PASSWORD)

    def test_another_storage_key_does_not_open(self):
        with self.assertRaisesRegex(SealedSecretError, "another storage key"):
            Opener("another-key").open(COREHUB_VECTOR, PASSWORD)

    def test_a_value_moved_to_another_field_does_not_open(self):
        with self.assertRaises(SealedSecretError):
            Opener(STORAGE_KEY).open(COREHUB_VECTOR, "hostCredentials.keyStorePassword")

    def test_an_edited_value_does_not_open(self):
        edited = COREHUB_VECTOR[:-6] + ("A" if COREHUB_VECTOR[-6] != "A" else "B") + COREHUB_VECTOR[-5:]
        with self.assertRaises(SealedSecretError):
            Opener(STORAGE_KEY).open(edited, PASSWORD)

    def test_malformed_values_are_refused_without_deriving_a_key(self):
        for value in (
            "clear",
            "enc:v1:",
            "enc:v1:100000:AAECAwQFBgcICQoLDA0ODw==:EBESExQVFhcYGRob",
            "enc:v1:100000:not base64:EBESExQVFhcYGRob:z9z20+QCsv6lAwsS8H46rzMG/lr83j89uFfiR0rN1iY=",
            "enc:v1:100000:AAECAwQ=:EBESExQVFhcYGRob:z9z20+QCsv6lAwsS8H46rzMG/lr83j89uFfiR0rN1iY=",
            "enc:v1:100000:AAECAwQFBgcICQoLDA0ODw==:EBESExQVFhcYGRob:AAAA",
        ):
            with self.subTest(value=value), self.assertRaises(SealedSecretError):
                Opener(STORAGE_KEY).open(value, PASSWORD)

    def test_iterations_outside_the_accepted_range_are_refused(self):
        for iterations in ("99999", "2000001", "-1", "+100000", "1e5", "６００００００"):
            value = COREHUB_VECTOR.replace(":100000:", f":{iterations}:")
            with self.subTest(iterations=iterations), self.assertRaisesRegex(SealedSecretError, "iterations"):
                Opener(STORAGE_KEY).open(value, PASSWORD)

    def test_one_opener_derives_a_bounded_number_of_keys(self):
        """Each value names its own salt (and up to 2 000 000 iterations): past MAX_DERIVATIONS salts, a crafted
        backup gets no more key derivations out of an import, and its values do not open. An export has one salt
        (CoreHub's per-request cap is 16 as well)."""
        self.assertEqual(16, sealed_secrets.MAX_DERIVATIONS)
        sealer = _sealer()
        honest = [sealer.seal(f"s3cr3t-{index}", PASSWORD) for index in range(3)]  # one export: one salt
        crafted = [_with_salt(honest[0], index) for index in range(1, 4)]
        with mock.patch.object(sealed_secrets, "MAX_DERIVATIONS", 2), \
                mock.patch.object(sealed_secrets, "_derive_key", wraps=sealed_secrets._derive_key) as derive:
            opener = Opener(STORAGE_KEY)
            self.assertEqual("s3cr3t-0", opener.open(honest[0], PASSWORD))
            with self.assertRaisesRegex(SealedSecretError, "does not open"):
                opener.open(crafted[0], PASSWORD)  # a second salt: derived, and the wrong key
            for value in crafted[1:]:
                with self.subTest(value=value), \
                        self.assertRaisesRegex(SealedSecretError, "too many differently salted values"):
                    opener.open(value, PASSWORD)
            self.assertEqual(["hostCredentials.password"],
                             open_sealed({"password": crafted[2]}, "hostCredentials", opener), "left sealed")
            # A salt already derived still opens.
            self.assertEqual(["s3cr3t-1", "s3cr3t-2"], [opener.open(value, PASSWORD) for value in honest[1:]])
        self.assertEqual(2, derive.call_count)

    def test_the_salt_of_a_sealed_value(self):
        """What the seal calls of one export name after the first: the salt of its first answer."""
        self.assertEqual("AAECAwQFBgcICQoLDA0ODw==", sealed_secrets.salt_of(COREHUB_VECTOR))
        for value in (None, "clear", "enc:v1:remote:hostCredentials.password",
                      COREHUB_VECTOR.replace("AAECAwQFBgcICQoLDA0ODw==", "AAECAwQ="),
                      COREHUB_VECTOR.replace("AAECAwQFBgcICQoLDA0ODw==", "not base64!")):
            with self.subTest(value=value):
                self.assertIsNone(sealed_secrets.salt_of(value))

    def test_an_empty_storage_key_is_refused(self):
        with self.assertRaises(ValueError):
            Sealer("")
        with self.assertRaises(ValueError):
            Opener("")

    def test_markers(self):
        self.assertTrue(is_sealed(COREHUB_VECTOR))
        self.assertFalse(is_sealed("password"))
        self.assertFalse(is_sealed(None))
        self.assertTrue(is_masked(MASKED_SECRET))
        self.assertEqual("*******", MASKED_SECRET, "the only mask an export ever wrote, as Core Hub's")
        # Only the export's mask, exactly: any other run of asterisks is a value someone typed (Core Hub's isExportMask)
        for typed in ("***", "****", "********", " ******* ", "*******\n", "**", "a***", "<hidden>", "", None, 7):
            with self.subTest(value=typed):
                self.assertFalse(is_masked(typed))


def _entry():
    return {
        "agentTag": "source",
        "hostCredentials": {
            "host": "db",
            "port": 5432,
            "user": "gs",
            "password": "clear-password",
            "trustStorePassword": "clear-trust",
            "keyStorePassword": "",
            "certificatePassword": None,
            "connectionString": "jdbc:x://db;password=clear-cs",
            "enableTls": True,
        },
        "customHostCredentials": {
            "logminerPassword": "clear-logminer",
            "repAgentPassword": 12345678,
            "usePasswordFile": True,
            "sasl.jaas.password": "clear-dotted",
            "sshTunnel": {"host": "bastion", "privateKey": "clear-key"},
            "tunnels": [{"token": "clear-token-0"}, {"token": "clear-token-1"}],
            "blankSecret": "",
        },
        "specificConfiguration": {"connectionString": "clear-specific", "pollingIntervalMs": 1000},
    }


class WriteSecretsTests(unittest.TestCase):
    """The same fields and paths as CoreHub's AgentsConfigYaml, so one side's export opens on the other."""

    def _written(self):
        seen = {}

        def transform(field, text):
            seen[field] = text
            return f"<{field}>"

        return write_secrets(_entry(), transform), seen

    def test_every_secret_goes_through_the_transform_with_its_field_path(self):
        _, seen = self._written()
        self.assertEqual(
            {
                "hostCredentials.password": "clear-password",
                "hostCredentials.trustStorePassword": "clear-trust",
                "hostCredentials.connectionString": "jdbc:x://db;password=clear-cs",
                "customHostCredentials.logminerPassword": "clear-logminer",
                "customHostCredentials.repAgentPassword": "12345678",
                "customHostCredentials.sasl.jaas.password": "clear-dotted",
                "customHostCredentials.sshTunnel.privateKey": "clear-key",
                "customHostCredentials.tunnels.0.token": "clear-token-0",
                "customHostCredentials.tunnels.1.token": "clear-token-1",
                "specificConfiguration.connectionString": "clear-specific",
            },
            seen,
        )

    def test_flags_empty_values_and_other_fields_stay_as_they_are(self):
        written, _ = self._written()
        self.assertEqual("", written["hostCredentials"]["keyStorePassword"])
        self.assertIsNone(written["hostCredentials"]["certificatePassword"])
        self.assertIs(True, written["customHostCredentials"]["usePasswordFile"])
        self.assertEqual("", written["customHostCredentials"]["blankSecret"])
        self.assertEqual(1000, written["specificConfiguration"]["pollingIntervalMs"])
        self.assertEqual("bastion", written["customHostCredentials"]["sshTunnel"]["host"])

    def test_the_entry_it_was_given_is_left_untouched(self):
        entry = _entry()
        write_secrets(entry, lambda field, text: "x")
        self.assertEqual(_entry(), entry)

    def test_sealed_secrets_open_back_where_they_were_written(self):
        sealer = _sealer()
        sealed = write_secrets(_entry(), lambda field, text: sealer.seal(text, field))
        for section in ("hostCredentials", "customHostCredentials", "specificConfiguration"):
            self.assertEqual([], open_sealed(sealed[section], section, Opener(STORAGE_KEY)))
        expected = _entry()
        expected["customHostCredentials"]["repAgentPassword"] = "12345678"
        self.assertEqual(expected, sealed)

    def test_values_that_do_not_open_are_left_sealed_and_named(self):
        sealer = _sealer()
        sealed = write_secrets(_entry(), lambda field, text: sealer.seal(text, field))
        left = open_sealed(sealed["customHostCredentials"], "customHostCredentials", Opener("another-key"))
        self.assertIn("customHostCredentials.sasl.jaas.password", left)
        self.assertIn("customHostCredentials.tunnels.1.token", left)
        self.assertTrue(is_sealed(sealed["customHostCredentials"]["tunnels"][1]["token"]))
        self.assertEqual(left, open_sealed(sealed["customHostCredentials"], "customHostCredentials", None))


class CryptoAvailabilityTests(unittest.TestCase):
    def test_this_environment_has_aes_gcm(self):
        self.assertTrue(sealed_secrets.crypto_available())


if __name__ == "__main__":
    unittest.main()


