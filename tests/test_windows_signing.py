"""Windows Authenticode regressions use synthetic central artifacts only.

No test contacts GitHub, Azure or the central signing service; evidence files
are synthesized exactly like the reusable workflow output and pinned module
constants are patched for the synthetic destination identity.
"""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))
import build_provenance
import ci_config
import release_assets
import test_delivery
import windows_signing


def make_pe(marker):
    data = bytearray(128)
    data[:2] = b"MZ"
    data[60:64] = (64).to_bytes(4, "little")
    data[64:68] = b"PE\0\0"
    data[68:70] = (0x8664).to_bytes(2, "little")
    data[88:90] = (0x20B).to_bytes(2, "little")
    data[90:90 + len(marker)] = marker
    return bytes(data)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


class WindowsSigningTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_delivery.DeliveryTests("test_matrix_only_selected_language")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.name = "example-cli.exe"
        self.original = make_pe(b"unsigned-build")
        self.signed = make_pe(b"authenticode-signed")
        self.commit = "a" * 40
        self.policy_sha = "b" * 40
        self.expected = {
            "repository": "owner/example-component",
            "workflow_ref": "owner/example-component/.github/workflows/publish.yml@refs/heads/main",
            "run_id": "12345",
            "run_attempt": "2",
            "head_sha": self.commit,
            "artifact_id": "98765",
            "artifact_digest": "sha256:" + "2" * 64,
            "unsigned_artifact_id": "67890",
            "unsigned_artifact_digest": "sha256:" + "1" * 64,
        }
        for item in (
                patch.object(windows_signing, "REPOSITORY", "owner/example-component"),
                patch.object(windows_signing, "REPOSITORY_ID", "1234"),
                patch.object(windows_signing, "OWNER_ID", "42"),
                patch.object(windows_signing, "CALLER_WORKFLOW_REFS",
                             (self.expected["workflow_ref"],))):
            item.start()
            self.addCleanup(item.stop)
        self.signed_dir = self.root / "central-signed"
        self.reset_signed_dir(self.evidence())

    def reset_signed_dir(self, evidence):
        shutil.rmtree(self.signed_dir, ignore_errors=True)
        (self.signed_dir / "original").mkdir(parents=True)
        (self.signed_dir / "signed").mkdir()
        (self.signed_dir / "original" / self.name).write_bytes(self.original)
        (self.signed_dir / "signed" / self.name).write_bytes(self.signed)
        (self.signed_dir / "evidence.json").write_text(json.dumps(evidence))

    def evidence(self, **overrides):
        source = {
            "repository": "owner/example-component",
            "repository_id": "1234",
            "owner_id": "42",
            "workflow_ref": self.expected["workflow_ref"],
            "service_workflow_ref": windows_signing.CENTRAL_WORKFLOW,
            "ref": "refs/heads/main",
            "event": "workflow_dispatch",
            "commit": self.commit,
            "run_id": self.expected["run_id"],
            "run_attempt": self.expected["run_attempt"],
            "artifact_id": self.expected["unsigned_artifact_id"],
            "artifact_sha256": self.expected["unsigned_artifact_digest"],
            "policy_ref": windows_signing.CENTRAL_POLICY,
            "policy_sha": self.policy_sha,
        }
        files = [{
            "path": self.name,
            "original_sha256": sha256_bytes(self.original),
            "signed_sha256": sha256_bytes(self.signed),
            "signature": {
                "valid": True, "timestamped": True,
                "subject": windows_signing.PUBLISHER_SUBJECT,
                "profile_eku": windows_signing.PROFILE_EKU,
                "signer_root_sha256": windows_signing.SIGNER_ROOT_SHA256,
                "timestamp_root_sha256": windows_signing.TIMESTAMP_ROOT_SHA256,
            },
        }]
        return {"schema_version": 1, "source": source, "files": files, **overrides}

    def write_built_windows(self):
        path = self.root / "build" / "windows-x64" / self.name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.original)
        path.chmod(0o755)
        build_provenance.record(self.root, "windows-x64", path, True, "synthetic test")
        return path

    def write_all_targets(self):
        for target in ci_config.TARGETS:
            filename = self.fixture.config["cli"] + (".exe" if target == "windows-x64" else "")
            path = self.root / "build" / target / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self.original if target == "windows-x64"
                             else test_delivery.synthetic_universal())
            path.chmod(0o755)
            build_provenance.record(self.root, target, path, True, "synthetic test")

    def prepare_resources_and_icons(self):
        self.write_all_targets()
        (self.root / "assets").mkdir(exist_ok=True)
        (self.root / "assets" / "logo.png").write_bytes((ROOT / "assets" / "logo.png").read_bytes())

    def test_apply_stages_signed_executable_record_and_evidence(self):
        executable = self.write_built_windows()
        record = windows_signing.apply_signed(self.root, self.signed_dir, self.expected)
        self.assertEqual(record["unsigned_sha256"], sha256_bytes(self.original))
        self.assertEqual(record["signed_sha256"], sha256_bytes(self.signed))
        self.assertEqual(executable.read_bytes(), self.signed)
        self.assertEqual(executable.stat().st_mode & 0o777, 0o755)
        stored = json.loads(windows_signing.record_path(self.root).read_text())
        self.assertEqual(stored, record)
        self.assertEqual(windows_signing.evidence_copy_path(self.root).read_bytes(),
                         (self.signed_dir / "evidence.json").read_bytes())
        self.assertEqual(windows_signing.staged_record(self.root), record)
        # The signed bytes now pass the same provenance gate as any built artifact.
        self.assertEqual(build_provenance.verify(self.root, "windows-x64", executable)["target"],
                         "windows-x64")

    def test_apply_rejects_evidence_not_binding_the_built_executable(self):
        self.write_built_windows()
        # Self-consistent central evidence that still does not bind the built bytes.
        other = make_pe(b"other build")
        evidence = self.evidence()
        evidence["files"][0]["original_sha256"] = sha256_bytes(other)
        self.reset_signed_dir(evidence)
        (self.signed_dir / "original" / self.name).write_bytes(other)
        with self.assertRaisesRegex(windows_signing.SigningError, "bind the exact built"):
            windows_signing.apply_signed(self.root, self.signed_dir, self.expected)
        self.assertFalse(windows_signing.record_path(self.root).exists())
        self.assertEqual((self.root / "build" / "windows-x64" / self.name).read_bytes(),
                         self.original)

    def test_apply_rejects_stale_build_provenance(self):
        executable = self.write_built_windows()
        (self.root / "cli" / "main.go").write_text("// changed source\n")
        with self.assertRaisesRegex(ValueError, "stale or mixed-source"):
            windows_signing.apply_signed(self.root, self.signed_dir, self.expected)
        self.assertEqual(executable.read_bytes(), self.original)
        self.assertFalse(windows_signing.record_path(self.root).exists())

    def test_verify_staged_rejects_substituted_executable_without_record(self):
        executable = self.write_built_windows()
        executable.write_bytes(self.signed)
        with self.assertRaisesRegex(windows_signing.SigningError, "record is missing"):
            build_provenance.verify(self.root, "windows-x64", executable)
        executable.write_bytes(self.original)
        windows_signing.apply_signed(self.root, self.signed_dir, self.expected)
        executable.write_bytes(make_pe(b"substituted"))
        with self.assertRaisesRegex(windows_signing.SigningError, "differs from the signed record"):
            build_provenance.verify(self.root, "windows-x64", executable)

    def test_verify_staged_is_windows_only(self):
        executable = self.write_built_windows()
        executable.write_bytes(self.signed)
        with self.assertRaisesRegex(ValueError, "stale or mixed-source"):
            build_provenance.verify(self.root, "macos-arm64", executable)

    def test_verify_evidence_rejects_tampering(self):
        self.write_built_windows()
        mutations = {
            "subject": lambda evidence: evidence["files"][0]["signature"].__setitem__(
                "subject", "CN=Wrong"),
            "eku": lambda evidence: evidence["files"][0]["signature"].__setitem__(
                "profile_eku", "1.2.3"),
            "signer_root": lambda evidence: evidence["files"][0]["signature"].__setitem__(
                "signer_root_sha256", "0" * 64),
            "timestamp_root": lambda evidence: evidence["files"][0]["signature"].__setitem__(
                "timestamp_root_sha256", "0" * 64),
            "unsigned_flag": lambda evidence: evidence["files"][0]["signature"].__setitem__(
                "valid", False),
            "timestamp_flag": lambda evidence: evidence["files"][0]["signature"].__setitem__(
                "timestamped", False),
            "signed_hash": lambda evidence: evidence["files"][0].__setitem__(
                "signed_sha256", "0" * 64),
            "original_hash": lambda evidence: evidence["files"][0].__setitem__(
                "original_sha256", "0" * 64),
            "path": lambda evidence: evidence["files"][0].__setitem__("path", "other.exe"),
            "schema": lambda evidence: evidence.__setitem__("schema_version", 2),
            "repository": lambda evidence: evidence["source"].__setitem__(
                "repository", "owner/other"),
            "repository_id": lambda evidence: evidence["source"].__setitem__("repository_id", "999"),
            "owner_id": lambda evidence: evidence["source"].__setitem__("owner_id", "999"),
            "workflow_ref": lambda evidence: evidence["source"].__setitem__(
                "workflow_ref", "owner/example-component/.github/workflows/other.yml@refs/heads/main"),
            "service_workflow_ref": lambda evidence: evidence["source"].__setitem__(
                "service_workflow_ref", "miyako/4d-windows-signing/.github/workflows/x.yml@" + "c" * 40),
            "ref": lambda evidence: evidence["source"].__setitem__("ref", "refs/heads/dev"),
            "event": lambda evidence: evidence["source"].__setitem__("event", "push"),
            "commit": lambda evidence: evidence["source"].__setitem__("commit", "c" * 40),
            "run_id": lambda evidence: evidence["source"].__setitem__("run_id", "99999"),
            "run_attempt": lambda evidence: evidence["source"].__setitem__("run_attempt", "9"),
            "artifact_id": lambda evidence: evidence["source"].__setitem__("artifact_id", "1"),
            "artifact_sha256": lambda evidence: evidence["source"].__setitem__(
                "artifact_sha256", "sha256:" + "0" * 64),
            "policy_ref": lambda evidence: evidence["source"].__setitem__(
                "policy_ref", "owner/other@refs/heads/main"),
            "policy_sha": lambda evidence: evidence["source"].__setitem__("policy_sha", "zz"),
        }
        for label, mutate in mutations.items():
            evidence = self.evidence()
            mutate(evidence)
            self.reset_signed_dir(evidence)
            with self.subTest(label=label), \
                    self.assertRaises(windows_signing.SigningError):
                windows_signing.verify_evidence(self.signed_dir, self.expected, self.name)
        for label, layout in (
                ("extra_file", lambda: (self.signed_dir / "extra.bin").write_bytes(b"x")),
                ("missing_original", lambda:
                    (self.signed_dir / "original" / self.name).unlink()),
                ("missing_signed", lambda: (self.signed_dir / "signed" / self.name).unlink())):
            self.reset_signed_dir(self.evidence())
            layout()
            with self.subTest(label=label), \
                    self.assertRaises(windows_signing.SigningError):
                windows_signing.verify_evidence(self.signed_dir, self.expected, self.name)

    def test_verify_evidence_rejects_non_pe_and_identical_bytes(self):
        self.write_built_windows()
        (self.signed_dir / "signed" / self.name).write_bytes(b"MZ not a PE")
        with self.assertRaisesRegex(windows_signing.SigningError, "Authenticode evidence"):
            windows_signing.verify_evidence(self.signed_dir, self.expected, self.name)
        (self.signed_dir / "signed" / self.name).write_bytes(self.original)
        evidence = self.evidence()
        evidence["files"][0]["signed_sha256"] = sha256_bytes(self.original)
        (self.signed_dir / "evidence.json").write_text(json.dumps(evidence))
        with self.assertRaisesRegex(windows_signing.SigningError, "Authenticode evidence"):
            windows_signing.verify_evidence(self.signed_dir, self.expected, self.name)

    def test_env_expected_requires_exact_repository_and_caller(self):
        env = {
            "GITHUB_REPOSITORY": self.expected["repository"],
            "GITHUB_WORKFLOW_REF": self.expected["workflow_ref"],
            "GITHUB_RUN_ID": self.expected["run_id"],
            "GITHUB_RUN_ATTEMPT": self.expected["run_attempt"],
            "GITHUB_SHA": self.expected["head_sha"],
            "SIGNED_ARTIFACT_ID": self.expected["artifact_id"],
            "SIGNED_ARTIFACT_DIGEST": self.expected["artifact_digest"],
            "UNSIGNED_ARTIFACT_ID": self.expected["unsigned_artifact_id"],
            "UNSIGNED_ARTIFACT_DIGEST": self.expected["unsigned_artifact_digest"],
        }
        self.assertEqual(windows_signing.env_expected(env), self.expected)
        for label, updates in (
                ("missing", {"GITHUB_RUN_ID": ""}),
                ("repository", {"GITHUB_REPOSITORY": "owner/other"}),
                ("workflow", {"GITHUB_WORKFLOW_REF": "owner/example-component/.github/workflows/ci.yml@refs/heads/main"}),
                ("run_id", {"GITHUB_RUN_ID": "12a45"}),
                ("sha", {"GITHUB_SHA": "short"}),
                ("artifact", {"SIGNED_ARTIFACT_ID": "x"})):
            with self.subTest(label=label), \
                    self.assertRaises(windows_signing.SigningError):
                windows_signing.env_expected({**env, **updates})

    def run_metadata(self, run_updates=None, artifact_updates=None):
        run = {
            "id": int(self.expected["run_id"]), "run_attempt": int(self.expected["run_attempt"]),
            "event": "workflow_dispatch", "path": ".github/workflows/publish.yml",
            "head_branch": "main", "head_sha": self.commit, "repository": {"id": 1234},
        }
        artifact = {
            "id": int(self.expected["artifact_id"]), "expired": False,
            "name": f"windows-signed-{self.expected['run_id']}-{self.expected['run_attempt']}",
            "digest": self.expected["artifact_digest"],
            "workflow_run": {"id": int(self.expected["run_id"]), "head_sha": self.commit,
                             "repository_id": 1234},
        }
        run.update(run_updates or {})
        artifact.update(artifact_updates or {})
        return lambda api, token, endpoint: artifact if "/artifacts/" in endpoint else run

    def test_run_metadata_matches_real_api_shape(self):
        # The REST API reports the workflow path without a leading slash.
        with patch.object(windows_signing, "get_json", self.run_metadata()):
            expected = windows_signing.verify_run_metadata(
                dict(self.expected), "https://api.github.com", "token")
        self.assertEqual(expected["signing_run_attempt"], self.expected["run_attempt"])
        for label, run, artifact in (
                ("leading slash", {"path": "/.github/workflows/publish.yml"}, None),
                ("ci workflow", {"path": ".github/workflows/ci.yml"}, None),
                ("branch", {"head_branch": "feature"}, None),
                ("event", {"event": "push"}, None),
                ("attempt", {"run_attempt": 3}, None),
                ("later attempt", None, {"name": "windows-signed-12345-3"}),
                ("other run", None, {"name": "windows-signed-99999-1"}),
                ("expired", None, {"expired": True}),
                ("digest", None, {"digest": "sha256:" + "3" * 64})):
            with self.subTest(label=label), \
                    patch.object(windows_signing, "get_json", self.run_metadata(run, artifact)), \
                    self.assertRaises(windows_signing.SigningError):
                windows_signing.verify_run_metadata(
                    dict(self.expected), "https://api.github.com", "token")

    def test_rerun_of_failed_jobs_accepts_earlier_signing_attempt(self):
        # Attempt 3 re-runs only the compile job; signing jobs from attempt 2 are reused.
        expected = {**self.expected, "run_attempt": "3"}
        with patch.object(windows_signing, "get_json", self.run_metadata(
                {"run_attempt": 3}, {"name": "windows-signed-12345-2"})):
            expected = windows_signing.verify_run_metadata(
                expected, "https://api.github.com", "token")
        self.assertEqual(expected["signing_run_attempt"], "2")
        windows_signing.verify_evidence(self.signed_dir, expected, self.name)
        self.prepare_resources_and_icons()
        with patch.dict(os.environ, {}, clear=True):
            record = windows_signing.apply_signed(self.root, self.signed_dir, expected)
        self.assertEqual(record["run_attempt"], "2")
        mismatched = {**expected, "signing_run_attempt": "1"}
        with self.assertRaisesRegex(windows_signing.SigningError, "expected caller, run"):
            windows_signing.verify_evidence(self.signed_dir, mismatched, self.name)

    def test_command_failure_is_a_nonzero_process_exit(self):
        import subprocess
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "windows_signing.py"), "verify",
             "--signed-dir", str(self.signed_dir)],
            env={"PATH": os.environ.get("PATH", "")}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("ERROR:", result.stderr)

    def test_assemble_stages_evidence_next_to_signed_executable(self):
        self.prepare_resources_and_icons()
        destination = self.fixture.component / "Resources" / "bin"
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(ci_config.subprocess, "run") as run:
            windows_signing.apply_signed(self.root, self.signed_dir, self.expected)
            ci_config.assemble(self.root)
        self.assertEqual(
            [call.args[0][0] for call in run.call_args_list].count("lipo"), 2)
        evidence = destination / "Windows" / (self.name + ".signing-evidence.json")
        self.assertEqual(evidence.read_bytes(), (self.signed_dir / "evidence.json").read_bytes())
        self.assertEqual((destination / "Windows" / self.name).read_bytes(), self.signed)
        # A record-less build must not stage evidence, and staged evidence must
        # never appear without the fail-closed record.
        windows_signing.record_path(self.root).unlink()
        windows_signing.evidence_copy_path(self.root).unlink()
        self.write_built_windows()
        evidence.unlink(missing_ok=True)
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(ci_config.subprocess, "run"):
            ci_config.assemble(self.root)
        self.assertFalse(evidence.exists())
        evidence.write_bytes(b"{}")
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(ci_config.subprocess, "run"), \
                self.assertRaisesRegex(ValueError, "must not carry signing evidence"):
            ci_config.assemble(self.root)

    def test_package_binds_signed_executable_and_evidence(self):
        self.prepare_resources_and_icons()
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(ci_config.subprocess, "run"):
            windows_signing.apply_signed(self.root, self.signed_dir, self.expected)
            ci_config.assemble(self.root)
            # Staging the signed executable changes component inputs; the real
            # pipeline compiles after assembly, so refresh the compile marker.
            self.fixture.write_status()
            archive = self.fixture.package()
        prefix = (self.fixture.config["repository"] + ".4dbase/Contents/"
                  "Resources/bin/Windows/")
        with zipfile.ZipFile(archive) as zipped:
            binary = zipped.read(prefix + self.name)
            evidence = zipped.read(prefix + self.name + ".signing-evidence.json")
        self.assertEqual(sha256_bytes(binary), sha256_bytes(self.signed))
        self.assertEqual(evidence, (self.signed_dir / "evidence.json").read_bytes())

    def test_package_rejects_missing_or_unowned_evidence(self):
        self.prepare_resources_and_icons()
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(ci_config.subprocess, "run"):
            windows_signing.apply_signed(self.root, self.signed_dir, self.expected)
            ci_config.assemble(self.root)
            self.fixture.write_status()
            evidence = self.fixture.component / "Resources" / "bin" / "Windows" / (
                self.name + ".signing-evidence.json")
            evidence.unlink()
            with self.assertRaisesRegex(ValueError, "requires staged signing evidence"):
                self.fixture.package()
            windows_signing.record_path(self.root).unlink()
            evidence.write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "must not carry signing evidence"):
                self.fixture.package()

    def test_verify_windows_signature_against_published_zip(self):
        self.prepare_resources_and_icons()
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(ci_config.subprocess, "run"):
            windows_signing.apply_signed(self.root, self.signed_dir, self.expected)
            ci_config.assemble(self.root)
            self.fixture.write_status()
            archive = self.fixture.package()
        record = windows_signing.staged_record(self.root)
        config = self.fixture.config
        release_assets.verify_windows_signature(self.root, config, archive, record)
        prefix = (config["repository"] + ".4dbase/Contents/Resources/bin/Windows/")
        tampered = self.root / "dist" / "tampered.zip"
        with zipfile.ZipFile(archive) as source, zipfile.ZipFile(tampered, "w") as output:
            for entry in source.infolist():
                data = source.read(entry.filename)
                if entry.filename == prefix + self.name:
                    data = make_pe(b"substituted")
                output.writestr(entry, data)
        with self.assertRaisesRegex(ValueError, "differs from the signed record"):
            release_assets.verify_windows_signature(self.root, config, tampered, record)
        with zipfile.ZipFile(archive) as source, zipfile.ZipFile(tampered, "w") as output:
            for entry in source.infolist():
                if entry.filename != prefix + self.name + ".signing-evidence.json":
                    output.writestr(entry, source.read(entry.filename))
        with self.assertRaisesRegex(ValueError, "missing the signed Windows executable"):
            release_assets.verify_windows_signature(self.root, config, tampered, record)
        for updates in ({"service_workflow_ref": "owner/other@x"},
                        {"policy_ref": "owner/other@refs/heads/main"},
                        {"policy_sha": "zz"},
                        {"unsigned_sha256": "z" * 64}):
            with self.subTest(updates=updates), \
                    self.assertRaisesRegex(ValueError, "central service record"):
                release_assets.verify_windows_signature(
                    self.root, config, archive, {**record, **updates})
        with self.subTest(updates={"signed_sha256": "0" * 64}), \
                self.assertRaisesRegex(ValueError, "differs from the signed record"):
            release_assets.verify_windows_signature(
                self.root, config, archive, {**record, "signed_sha256": "0" * 64})

    def test_status_cli_reports_unsigned_and_signed(self):
        self.write_built_windows()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(windows_signing.main(
                ["status", "--root", str(self.root)]), 0)
        self.assertEqual(json.loads(output.getvalue()), {"signed": False})
        windows_signing.apply_signed(self.root, self.signed_dir, self.expected)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(windows_signing.main(
                ["status", "--root", str(self.root)]), 0)
        self.assertEqual(json.loads(output.getvalue())["signed_sha256"],
                         sha256_bytes(self.signed))


class CentralServicePinTests(unittest.TestCase):
    def test_constants_pin_the_central_service_and_publisher(self):
        self.assertEqual(windows_signing.REPOSITORY, "miyako/Overlay")
        self.assertEqual(windows_signing.REPOSITORY_ID, "1447580760")
        self.assertEqual(windows_signing.OWNER_ID, "1725068")
        self.assertIn(
            "miyako/4d-windows-signing/.github/workflows/sign-windows.yml@"
            "64b109de5473650452815bffe045dc2006abfaf4", windows_signing.CENTRAL_WORKFLOW)
        self.assertIn(
            "miyako/Overlay/.github/workflows/windows-signing.yml@refs/heads/main",
            windows_signing.CALLER_WORKFLOW_REFS)
        self.assertIn(
            "miyako/Overlay/.github/workflows/publish.yml@refs/heads/main",
            windows_signing.CALLER_WORKFLOW_REFS)
        self.assertEqual(windows_signing.SIGNER_ROOT_SHA256,
                         windows_signing.TIMESTAMP_ROOT_SHA256)
        self.assertEqual(windows_signing.pe_name(), "overlay-cli.exe")
        self.assertTrue(windows_signing.is_pe32plus_x64(make_pe(b"")))
        self.assertFalse(windows_signing.is_pe32plus_x64(b"MZ" + b"\0" * 62))


if __name__ == "__main__":
    unittest.main()
