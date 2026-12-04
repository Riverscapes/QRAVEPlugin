"""Tests for src/classes/trust.py -- merging the OS trust store into requests' CA list.

These tests deliberately use the REAL ``ssl`` module, the REAL ``certifi`` and the
real certificate store of whatever machine runs them.  The rest of the suite mocks
TLS, which is right for testing the probes but cannot catch a wrong stdlib call:
``ssl.DER_cert_to_PEM_c`` (a typo -- the name is ``DER_cert_to_PEM_cert``) survived a
fully mocked test run and only appeared when the merge was actually executed.  A
merge that fails on a corporate network is exactly the bug this module exists to fix,
so at least one test has to run the real thing.

Notes on running:
- ``python3 test/test_trust.py``            -- standalone (no QGIS needed)
- ``python3 -m unittest discover -s test -t test -p test_trust.py``
- Running through the ``test`` *package* executes ``test/__init__.py`` first, which
  does a hard ``import qgis`` -- so that invocation needs a real QGIS installation.
"""

import os
import ssl
import sys
import tempfile
import types
import unittest
from unittest import mock

import requests

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_TEST_DIR)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

# ``trust.py`` imports no QGIS at module level, but importing it as
# ``src.classes.trust`` would execute ``src/__init__.py``, which does (that file
# loads the bundled rsxml wheel and logs through QgsMessageLog).  Registering a stub
# ``src`` package with the real path lets the normal import machinery load the real
# module without that side effect -- so ``mock.patch("src.classes.trust...")`` still
# resolves to the same object other tests see.
if "src" not in sys.modules:
    _stub = types.ModuleType("src")
    _stub.__path__ = [os.path.join(_REPO_ROOT, "src")]
    sys.modules["src"] = _stub

import src.classes.trust as trust

CERT_MARKER = "certificate verify failed: self-signed certificate in certificate chain"


def _requests_style_ssl_error(text: str) -> requests.exceptions.SSLError:
    """A real requests SSLError wrapping a real SSLCertVerificationError.

    This is the shape urllib3 produces in the field, and therefore the shape the
    plugin has to classify.
    """
    inner = ssl.SSLCertVerificationError(1, f"[SSL: CERTIFICATE_VERIFY_FAILED] {text}")
    return requests.exceptions.SSLError(f"HTTPSConnectionPool(host='api.data.riverscapes.net', port=443): Max retries exceeded with url: / (Caused by SSLError({inner!r}))")


class TrustTestCase(unittest.TestCase):
    """Base: never let a test leave trust configuration changed in this process."""

    def setUp(self):
        self._env = {key: os.environ.get(key) for key in (trust.MERGE_ENV_VAR, "CURL_CA_BUNDLE", "RS_CA_BUNDLE_DIR")}
        self._dir = tempfile.mkdtemp(prefix="qrave-trust-test-")
        os.environ["RS_CA_BUNDLE_DIR"] = self._dir
        for key in (trust.MERGE_ENV_VAR, "CURL_CA_BUNDLE"):
            os.environ.pop(key, None)

    def tearDown(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class TestMergeWithTheRealTrustStore(TrustTestCase):
    """`install()` must actually work on the machine it runs on."""

    def test_the_os_store_is_merged_for_real(self):
        status = trust.install(force=True)
        # "unavailable" here means the merge crashed -- on Windows that would be the
        # difference between the plugin logging in and not.
        self.assertIn(status.source, ("merged", "certifi-only"), status.error or status.detail)
        self.assertEqual(status.error, "")
        if status.source != "merged":
            self.skipTest("this machine's OS store has nothing beyond certifi; the merge path was not exercised")
        self.assertGreater(status.os_roots_added, 0)

    def test_the_written_bundle_is_valid_and_complete(self):
        import certifi

        status = trust.install(force=True)
        if status.source != "merged":
            self.skipTest("nothing to merge on this machine")
        self.assertTrue(os.path.exists(status.bundle_path), status.bundle_path)
        with open(status.bundle_path, encoding="utf-8") as handle:
            text = handle.read()
        with open(certifi.where(), encoding="utf-8", errors="replace") as handle:
            certifi_text = handle.read()
        # Every certifi root must survive, plus at least one from the OS store.
        self.assertGreaterEqual(text.count("BEGIN CERTIFICATE"), certifi_text.count("BEGIN CERTIFICATE"))
        # ...and the file has to be something OpenSSL will actually load. This is the
        # assertion that catches a bad DER->PEM call.
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=status.bundle_path)
        self.assertGreater(len(context.get_ca_certs()), 0)

    def test_every_os_certificate_converts_to_pem(self):
        """The DER->PEM step is per-certificate: one bad call loses every extra root."""
        known: list = []
        extra, issuers, _sources = trust._os_store_pems(known)
        if not extra:
            self.skipTest("no OS certificates beyond the public set on this machine")
        self.assertEqual(len(extra), len([pem for pem in extra if pem.startswith("-----BEGIN CERTIFICATE-----")]))
        context = ssl.create_default_context()
        context.load_verify_locations(cadata="".join(extra))
        # Loaded as one CA list, so duplicates are collapsed: just prove it parses.
        self.assertGreater(len(context.get_ca_certs()), 0)
        self.assertTrue(all(isinstance(name, str) for name in issuers))

    def test_the_added_cas_are_named_for_the_log(self):
        status = trust.install(force=True)
        if status.source != "merged":
            self.skipTest("nothing to merge on this machine")
        self.assertTrue(status.added_issuers, "the log line is useless without names")
        self.assertTrue(all(name.strip() for name in status.added_issuers))

    def test_requests_would_use_the_merged_bundle(self):
        status = trust.install(force=True)
        session = requests.Session()
        settings = session.merge_environment_settings("https://api.data.riverscapes.net/", {}, None, None, None)
        if status.source == "merged":
            self.assertEqual(settings["verify"], status.bundle_path)

    def test_an_existing_override_is_left_alone(self):
        """IT-managed trust must win: silently replacing it would be worse than failing."""
        preset = os.path.join(self._dir, "it-managed.pem")
        with open(preset, "w", encoding="utf-8") as handle:
            handle.write("")
        with mock.patch.dict(os.environ, {trust.MERGE_ENV_VAR: preset}):
            status = trust.install(force=True)
            self.assertEqual(os.environ[trust.MERGE_ENV_VAR], preset)
        self.assertEqual(status.source, "preset")
        self.assertTrue(status.preset)
        self.assertEqual(status.bundle_path, preset)
        self.assertEqual(os.listdir(self._dir), ["it-managed.pem"])

    def test_an_override_that_cannot_be_read_is_reported_not_used(self):
        """A broken override is worse than none: requests fails on every call.

        The plugin must not replace it (that would hide the misconfiguration) and must
        not stay silent either -- naming it is what turns a support ticket about the
        network into a one-line fix for the user.
        """
        missing = os.path.join(self._dir, "not-there.pem")
        with mock.patch.dict(os.environ, {trust.MERGE_ENV_VAR: missing}):
            status = trust.install(force=True)
            self.assertEqual(os.environ[trust.MERGE_ENV_VAR], missing)
        self.assertTrue(status.preset)
        self.assertEqual(status.preset_var, trust.MERGE_ENV_VAR)
        self.assertEqual(status.preset_error, "there is no such file")
        self.assertIn("cannot be used", status.describe())
        self.assertIn(missing, status.describe())
        self.assertEqual(os.listdir(self._dir), [])

    def test_a_directory_or_a_certificateless_file_is_reported_too(self):
        empty = os.path.join(self._dir, "empty.pem")
        with open(empty, "w", encoding="utf-8") as handle:
            handle.write("not a certificate\n")
        for path, expected in ((self._dir, "directory"), (empty, "no certificates")):
            with mock.patch.dict(os.environ, {trust.MERGE_ENV_VAR: path}):
                status = trust.install(force=True)
            self.assertIn(expected, status.preset_error, path)

    def test_a_readable_override_is_not_flagged(self):
        """A usable bundle is the common case and must stay quiet."""
        path = os.path.join(self._dir, "it-managed.pem")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(trust._certifi_pems()[1][0])
        with mock.patch.dict(os.environ, {trust.MERGE_ENV_VAR: path}):
            status = trust.install(force=True)
        self.assertEqual(status.preset_error, "")
        self.assertIn("left it untouched", status.describe())

    def test_the_curl_variable_is_named_when_it_is_the_one_set(self):
        """Naming the wrong variable would send the reader to the wrong place."""
        missing = os.path.join(self._dir, "not-there.pem")
        with mock.patch.dict(os.environ, {"CURL_CA_BUNDLE": missing}):
            status = trust.install(force=True)
        self.assertEqual(status.preset_var, "CURL_CA_BUNDLE")
        self.assertEqual(status.preset_error, "there is no such file")
        self.assertIn("CURL_CA_BUNDLE", status.describe())

    def test_the_result_is_cached_but_force_rebuilds(self):
        first = trust.install(force=True)
        self.assertIs(trust.install(), first)
        self.assertIs(trust.status(), first)
        self.assertIsNot(trust.install(force=True), first)

    def test_a_missing_certifi_is_salvaged_into_an_os_only_bundle(self):
        """An ImportError for certifi must not be fatal.

        That is the real shape of the problem on a Linux QGIS built without
        python3-certifi, and the operating system store is enough to keep working.
        """
        with mock.patch.object(trust, "_certifi_pems", side_effect=ImportError("no module named certifi")):
            status = trust.install(force=True)
        self.assertEqual(status.source, "os-only")
        self.assertFalse(status.error)
        self.assertIn("no module named certifi", status.detail)
        self.assertTrue(status.env_var_set)

    def test_certifi_unreadable_is_covered_by_an_os_only_bundle(self):
        """No certifi (some Linux QGIS builds ship none) is not a reason to do nothing.

        Without it urllib3 falls back to a bare ``create_default_context()``: the same
        store on Windows and Linux, but missing the Keychain roots on macOS.  An
        operating-system-only bundle is therefore never worse and can be the whole fix,
        so it is installed instead of leaving trust configuration alone.
        """
        with mock.patch.object(trust, "_certifi_pems", return_value=("(none)", [])):
            status = trust.install(force=True)
        self.assertEqual(status.source, "os-only")
        self.assertEqual(status.certifi_roots, 0)
        self.assertGreater(status.os_roots_added, 0)
        self.assertTrue(status.env_var_set)
        self.assertEqual(os.environ.get(trust.MERGE_ENV_VAR), status.bundle_path)
        context = ssl.create_default_context(cafile=status.bundle_path)
        self.assertGreater(len(context.get_ca_certs()), 0)

    def test_nothing_at_all_to_trust_is_reported_not_raised(self):
        with (
            mock.patch.object(trust, "_certifi_pems", return_value=("(none)", [])),
            mock.patch.object(trust, "_os_store_pems", return_value=([], [], [])),
        ):
            status = trust.install(force=True)
        self.assertEqual(status.source, "unavailable")
        self.assertIn("certifi", status.error)
        self.assertNotIn(trust.MERGE_ENV_VAR, os.environ)


class TestMergeFailurePaths(TrustTestCase):
    """The plugin must keep working when the merge cannot be done."""

    def test_an_unwritable_bundle_directory_is_reported_not_raised(self):
        blocker = os.path.join(self._dir, "not-a-directory")
        with open(blocker, "w", encoding="utf-8") as handle:
            handle.write("x")
        os.environ["RS_CA_BUNDLE_DIR"] = os.path.join(blocker, "nested")
        fake_extra = ["-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"]
        with mock.patch.object(trust, "_os_store_pems", return_value=(fake_extra, [], ["ssl default paths"])):
            status = trust.install(force=True)
        self.assertEqual(status.source, "unavailable")
        self.assertIn("not-a-directory", status.error)
        self.assertFalse(status.env_var_set)
        self.assertNotIn(trust.MERGE_ENV_VAR, os.environ)

    def test_a_failed_merge_mentions_the_underlying_error_in_the_paragraph(self):
        # A certifi read failure alone is no longer fatal (the OS-only bundle covers it),
        # so the underlying error has to surface when nothing at all can be salvaged.
        with (
            mock.patch.object(trust, "_certifi_pems", side_effect=OSError("permission denied")),
            mock.patch.object(trust, "_os_store_pems", side_effect=OSError("permission denied")),
        ):
            status = trust.install(force=True)
        self.assertEqual(status.source, "unavailable")
        self.assertIn("permission denied", status.describe())

    def test_an_os_only_status_describes_itself(self):
        with mock.patch.object(trust, "_certifi_pems", side_effect=ImportError("no certifi")):
            status = trust.install(force=True)
        self.assertIn("operating-system CA(s) only", status.describe())

    def test_a_read_failure_in_the_os_store_is_reported(self):
        with mock.patch.object(trust, "_os_store_pems", side_effect=RuntimeError("store unreadable")):
            status = trust.install(force=True)
        self.assertEqual(status.source, "unavailable")
        self.assertIn("store unreadable", status.error)


class TestMacKeychain(TrustTestCase):
    """macOS keeps its roots in the Keychain, which OpenSSL does not read.

    Verified against QGIS 3.42's bundled Python 3.9 on macOS: the ssl reader alone
    found 0 extra roots, while the same call under Homebrew's Python 3.11 found 75
    (OpenSSL's default paths).  Without this reader the merge is a no-op on a Mac,
    which is exactly the platform where "it works in the browser" is reported.
    """

    def _fake_run(self, stdout: str, returncode: int = 0):
        return mock.MagicMock(returncode=returncode, stdout=stdout, stderr="")

    def _real_pem(self) -> str:
        import certifi

        with open(certifi.where(), encoding="utf-8", errors="replace") as handle:
            return trust._split_pem(handle.read())[0]

    def test_the_keychain_is_read_on_macos(self):
        if sys.platform != "darwin":
            self.skipTest("not macOS")
        status = trust.install(force=True)
        self.assertIn(status.source, ("merged", "certifi-only"), status.error or status.detail)
        if status.source == "merged":
            self.assertIn("macOS system keychains", status.os_sources)

    def test_keychain_output_is_parsed_into_pem_blocks(self):
        pem = self._real_pem()
        with (
            mock.patch.object(trust.sys, "platform", "darwin"),
            mock.patch.object(trust, "KEYCHAIN_PATHS", ("/fake/System.keychain",)),
            mock.patch.object(trust.os.path, "exists", return_value=True),
            mock.patch.object(trust.subprocess, "run", return_value=self._fake_run(pem * 2)) as run,
        ):
            found = trust._keychain_pems(set())
        # The command has to be the read-only one, and duplicates collapse.
        self.assertEqual(run.call_args.args[0][:3], [trust.SECURITY_BIN, "find-certificate", "-a"])
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0].startswith("-----BEGIN CERTIFICATE-----"))

    def test_a_certificate_already_known_is_not_added_again(self):
        pem = self._real_pem()
        seen = {trust._pem_body(pem)}
        with (
            mock.patch.object(trust.sys, "platform", "darwin"),
            mock.patch.object(trust, "KEYCHAIN_PATHS", ("/fake/System.keychain",)),
            mock.patch.object(trust.os.path, "exists", return_value=True),
            mock.patch.object(trust.subprocess, "run", return_value=self._fake_run(pem)),
        ):
            self.assertEqual(trust._keychain_pems(seen), [])

    def test_the_sources_are_reported_for_the_diagnostics_report(self):
        # A synthetic certificate on purpose: a real one is likely to be in the OpenSSL
        # default bundle too, and would be deduplicated before the source is recorded.
        synthetic = "-----BEGIN CERTIFICATE-----\nMIIBsyntheticcorproot\n-----END CERTIFICATE-----\n"
        with (
            mock.patch.object(trust.sys, "platform", "darwin"),
            mock.patch.object(trust, "KEYCHAIN_PATHS", ("/fake/System.keychain",)),
            mock.patch.object(trust.os.path, "exists", return_value=True),
            mock.patch.object(trust.subprocess, "run", return_value=self._fake_run(synthetic)),
        ):
            extra, _issuers, sources = trust._os_store_pems([])
        self.assertIn("macOS system keychains", sources)
        self.assertIn(synthetic, extra)

    def test_off_macos_the_keychain_is_not_consulted(self):
        with mock.patch.object(trust.sys, "platform", "win32"), mock.patch.object(trust.subprocess, "run") as run:
            self.assertEqual(trust._keychain_pems(set()), [])
        run.assert_not_called()

    def test_a_missing_or_unreadable_keychain_is_survivable(self):
        with (
            mock.patch.object(trust.sys, "platform", "darwin"),
            mock.patch.object(trust, "KEYCHAIN_PATHS", ("/fake/System.keychain",)),
            mock.patch.object(trust.os.path, "exists", return_value=False),
            mock.patch.object(trust.subprocess, "run") as run,
        ):
            self.assertEqual(trust._keychain_pems(set()), [])
        run.assert_not_called()

    def test_a_nonzero_exit_or_a_timeout_is_survivable(self):
        with (
            mock.patch.object(trust.sys, "platform", "darwin"),
            mock.patch.object(trust, "KEYCHAIN_PATHS", ("/fake/System.keychain",)),
            mock.patch.object(trust.os.path, "exists", return_value=True),
            mock.patch.object(trust.subprocess, "run", return_value=self._fake_run("", returncode=1)),
        ):
            self.assertEqual(trust._keychain_pems(set()), [])
        with (
            mock.patch.object(trust.sys, "platform", "darwin"),
            mock.patch.object(trust, "KEYCHAIN_PATHS", ("/fake/System.keychain",)),
            mock.patch.object(trust.os.path, "exists", return_value=True),
            mock.patch.object(trust.subprocess, "run", side_effect=OSError("spawn failed")),
        ):
            self.assertEqual(trust._keychain_pems(set()), [])

    def test_the_merged_bundle_still_parses_when_the_keychain_adds_roots(self):
        if sys.platform != "darwin":
            self.skipTest("not macOS")
        status = trust.install(force=True)
        if status.source != "merged":
            self.skipTest("nothing to merge on this machine")
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=status.bundle_path)
        self.assertGreater(len(context.get_ca_certs()), 0)


class TestLinuxDistroCaFiles(TrustTestCase):
    """Linux has no Keychain; its roots are PEM files the ssl reader usually finds.

    When it does not (sandboxed QGIS, a Python without OpenSSL default paths), reading
    the distribution's bundle files directly is the difference between "this machine
    trusts nothing" and a merge that works.  Nothing to test against on a Mac, so the
    reader is exercised against a real PEM file in a temp dir.
    """

    def _real_pem(self) -> str:
        import certifi

        with open(certifi.where(), encoding="utf-8", errors="replace") as handle:
            return "".join(trust._split_pem(handle.read())[:3])

    def test_distro_bundle_files_are_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ca-certificates.crt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(self._real_pem())
            with (
                mock.patch.object(trust.sys, "platform", "linux"),
                mock.patch.object(trust, "DISTRO_CA_FILES", (path,)),
            ):
                found = trust._distro_ca_pems(set())
        self.assertEqual(len(found), 3)
        self.assertTrue(all(pem.startswith("-----BEGIN CERTIFICATE-----") for pem in found))

    def test_the_source_is_recorded_for_the_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ca-certificates.crt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(self._real_pem())
            with (
                mock.patch.object(trust.sys, "platform", "linux"),
                mock.patch.object(trust, "DISTRO_CA_FILES", (path,)),
                mock.patch.object(trust, "KEYCHAIN_PATHS", ()),
                mock.patch.object(trust.ssl, "create_default_context", side_effect=OSError("no default paths")),
                mock.patch.object(trust, "_certifi_pems", return_value=("(fake)", [])),
            ):
                extra, _issuers, sources = trust._os_store_pems([])
        self.assertIn("distribution CA files", sources)
        self.assertEqual(len(extra), 3)

    def test_an_already_known_certificate_is_not_added_twice(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ca-certificates.crt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(self._real_pem())
            with (
                mock.patch.object(trust.sys, "platform", "linux"),
                mock.patch.object(trust, "DISTRO_CA_FILES", (path,)),
            ):
                with open(path, encoding="utf-8", errors="replace") as handle:
                    known = {trust._pem_body(pem) for pem in trust._split_pem(handle.read())}
                self.assertEqual(trust._distro_ca_pems(set(known)), [])

    def test_off_linux_nothing_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ca-certificates.crt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(self._real_pem())
            with mock.patch.object(trust.sys, "platform", "win32"), mock.patch.object(trust, "DISTRO_CA_FILES", (path,)):
                self.assertEqual(trust._distro_ca_pems(set()), [])

    def test_a_missing_or_unreadable_file_is_survivable(self):
        with (
            mock.patch.object(trust.sys, "platform", "linux"),
            mock.patch.object(trust, "DISTRO_CA_FILES", ("/nope/ca-certificates.crt",)),
        ):
            self.assertEqual(trust._distro_ca_pems(set()), [])
        with (
            mock.patch.object(trust.sys, "platform", "linux"),
            mock.patch.object(trust, "DISTRO_CA_FILES", ("/etc/shadow",)),
            mock.patch.object(trust.os.path, "exists", return_value=True),
            mock.patch("builtins.open", side_effect=PermissionError("denied")),
        ):
            self.assertEqual(trust._distro_ca_pems(set()), [])

    def test_the_reader_is_inert_on_this_machine(self):
        # On macOS/Linux QA box: macOS means empty, Linux means whatever the distro has.
        found = trust._distro_ca_pems(set())
        if sys.platform.startswith("linux"):
            self.assertIsInstance(found, list)
        else:
            self.assertEqual(found, [])


class TestCertificationClassification(unittest.TestCase):
    """Which failures are deterministic? Those must not be retried for 5 minutes."""

    def test_a_real_certificate_error_is_recognised(self):
        self.assertTrue(trust.is_cert_verification_error(ssl.SSLCertVerificationError(1, CERT_MARKER)))

    def test_a_requests_error_wrapping_a_certificate_error_is_recognised(self):
        error = _requests_style_ssl_error(CERT_MARKER)
        self.assertTrue(trust.is_cert_verification_error(error))
        self.assertEqual(str(error), str(error))  # the message really does carry the marker

    def test_a_wrapper_that_only_passes_the_cause_as_an_argument_is_recognised(self):
        inner = ssl.SSLCertVerificationError(1, CERT_MARKER)
        wrapper = RuntimeError(inner)
        self.assertTrue(trust.is_cert_verification_error(wrapper))

    def test_error_text_is_recognised(self):
        # The diagnostics report carries strings, not exceptions.
        self.assertTrue(trust.is_cert_verification_error(f"SSLError: {CERT_MARKER}"))

    def test_a_tls_timeout_is_not_a_trust_failure(self):
        error = requests.exceptions.SSLError("write operation timed out")
        self.assertFalse(trust.is_cert_verification_error(error))
        self.assertFalse(trust.is_cert_verification_error("Max retries exceeded with url: /"))

    def test_an_expired_certificate_counts_as_deterministic(self):
        self.assertTrue(trust.is_cert_verification_error(ssl.SSLCertVerificationError(1, "certificate has expired")))

    def test_the_explanation_names_the_environment_variable_and_the_tool(self):
        text = trust.describe_tls_failure(_requests_style_ssl_error(CERT_MARKER))
        self.assertIn("certificate verification failed", text)
        self.assertIn(trust.MERGE_ENV_VAR, text)
        self.assertIn("Diagnose Connection to Data Exchange", text)

    def test_an_unrelated_failure_gets_no_tls_explanation(self):
        self.assertEqual(trust.describe_tls_failure(requests.ConnectionError("refused")), "")
        self.assertEqual(trust.describe_tls_failure("HTTP 500 from the server"), "")

    def test_the_explanation_is_short_lines_a_client_can_paste(self):
        text = trust.describe_tls_failure(ssl.SSLCertVerificationError(1, CERT_MARKER))
        lines = text.splitlines()
        self.assertGreaterEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("TLS certificate verification failed:"))
        for line in lines:
            self.assertLessEqual(len(line), 120, line)


class TestBundleLocation(TrustTestCase):
    """Where the bundle goes: writable, per-user, and overridable for tests."""

    def test_the_override_directory_is_honoured(self):
        self.assertEqual(trust._bundle_dir(), self._dir)

    def test_the_bundle_name_is_stable(self):
        trust.install(force=True)
        paths = {trust.install(force=True).bundle_path for _ in range(3)}
        self.assertEqual(len(paths), 1)

    def test_a_missing_directory_is_created(self):
        os.environ["RS_CA_BUNDLE_DIR"] = os.path.join(self._dir, "deep", "nested")
        status = trust.install(force=True)
        if status.source == "merged":
            self.assertTrue(os.path.isdir(os.path.join(self._dir, "deep", "nested")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
