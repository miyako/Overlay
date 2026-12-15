#!/usr/bin/env python3
"""Fail-closed Windows Authenticode through the shared central signing service.

The reference implementation is miyako/shadow: an unsigned PE built on a
Windows runner is uploaded with actions/upload-artifact v4, and the reusable
workflow miyako/4d-windows-signing/.github/workflows/sign-windows.yml (pinned
to a full commit SHA) signs it with Azure Artifact Signing under OIDC, without
any secret in this repository. The central service returns an artifact with
evidence.json, original/ and signed/; this module verifies that artifact, the
exact built executable it must replace, and records the signed result so
build_provenance.verify, assembly and packaging fail closed instead of
accepting a stale, unsigned or substituted Windows binary.

`verify` is read-only and mirrors the central caller contract. `apply` stages
the signed executable into build/windows-x64 and writes the signing record.
`status` is secret-free. No command publishes, releases or contacts anything
except the GitHub API for this run's own artifact metadata.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "miyako/Overlay"
REPOSITORY_ID = "1447580760"
OWNER_ID = "1725068"
# Both callers must stay exactly allowlisted in the central policy
# (miyako/4d-windows-signing, policy/signing-policy.json) before any run.
CALLER_WORKFLOW_REFS = (
    "miyako/Overlay/.github/workflows/windows-signing.yml@refs/heads/main",
    "miyako/Overlay/.github/workflows/publish.yml@refs/heads/main",
)
# The REST API reports a run's workflow path without a leading slash.
CALLER_WORKFLOW_PATHS = (
    ".github/workflows/windows-signing.yml",
    ".github/workflows/publish.yml",
)
CENTRAL_WORKFLOW = (
    "miyako/4d-windows-signing/.github/workflows/sign-windows.yml"
    "@64b109de5473650452815bffe045dc2006abfaf4"
)
CENTRAL_POLICY = "miyako/4d-windows-signing@refs/heads/main"
PUBLISHER_SUBJECT = (
    "CN=株式会社フォーディー・ジャパン, O=株式会社フォーディー・ジャパン, "
    "L=渋谷区, S=Tokyo-to, C=JP"
)
PROFILE_EKU = "1.3.6.1.4.1.311.97.463203905.194164305.189419576.777365369"
SIGNER_ROOT_SHA256 = "5367f20c7ade0e2bca790915056d086b720c33c1fa2a2661acf787e3292e1270"
TIMESTAMP_ROOT_SHA256 = SIGNER_ROOT_SHA256
RECORD_SCHEMA = 1


class SigningError(ValueError):
    pass


def _cli(root=ROOT):
    from ci_config import load_config
    return load_config(root, initialized=True)["cli"]


def pe_name(root=ROOT):
    """The policy file entry is the artifact basename, e.g. overlay-cli.exe."""
    return _cli(root) + ".exe"


def build_directory(root):
    return Path(root) / "build" / "windows-x64"


def record_path(root):
    return build_directory(root) / "windows-signing.json"


def evidence_copy_path(root):
    return build_directory(root) / "windows-signing-evidence.json"


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def normalize_digest(value):
    match = re.fullmatch(r"(?:sha256:)?([0-9a-fA-F]{64})", str(value or ""))
    if match is None:
        raise SigningError("SHA-256 digest is missing or malformed")
    return match.group(1).lower()


def is_pe32plus_x64(data):
    if len(data) < 64 or data[:2] != b"MZ":
        return False
    offset = int.from_bytes(data[0x3C:0x40], "little")
    if offset < 64 or offset + 26 > len(data) or data[offset:offset + 4] != b"PE\0\0":
        return False
    machine = int.from_bytes(data[offset + 4:offset + 6], "little")
    magic = int.from_bytes(data[offset + 24:offset + 26], "little")
    return machine == 0x8664 and magic == 0x20B


def env_expected(env):
    """Run/artifact identity collected from the current workflow environment."""
    expected = {
        "repository": env.get("GITHUB_REPOSITORY", ""),
        "workflow_ref": env.get("GITHUB_WORKFLOW_REF", ""),
        "run_id": env.get("GITHUB_RUN_ID", ""),
        "run_attempt": env.get("GITHUB_RUN_ATTEMPT", ""),
        "head_sha": env.get("GITHUB_SHA", ""),
        "artifact_id": env.get("SIGNED_ARTIFACT_ID", ""),
        "artifact_digest": env.get("SIGNED_ARTIFACT_DIGEST", ""),
        "unsigned_artifact_id": env.get("UNSIGNED_ARTIFACT_ID", ""),
        "unsigned_artifact_digest": env.get("UNSIGNED_ARTIFACT_DIGEST", ""),
    }
    missing = sorted(name for name, value in expected.items() if not value)
    if missing:
        raise SigningError("missing signing environment values: " + ", ".join(missing))
    if expected["repository"] != REPOSITORY:
        raise SigningError("workflow is running in an unexpected repository")
    if expected["workflow_ref"] not in CALLER_WORKFLOW_REFS:
        raise SigningError("workflow is not an allowlisted central signing caller")
    if (not re.fullmatch(r"[0-9]+", expected["run_id"])
            or not re.fullmatch(r"[0-9]+", expected["run_attempt"])):
        raise SigningError("run identity is malformed")
    if not re.fullmatch(r"[0-9a-f]{40}", expected["head_sha"]):
        raise SigningError("commit SHA is malformed")
    if (not re.fullmatch(r"[1-9][0-9]*", expected["artifact_id"])
            or not re.fullmatch(r"[1-9][0-9]*", expected["unsigned_artifact_id"])):
        raise SigningError("artifact IDs are malformed")
    return expected


def get_json(api_url, token, endpoint):
    request = urllib.request.Request(
        api_url.rstrip("/") + endpoint,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + token,
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def verify_run_metadata(expected, api_url, token):
    """The signed artifact must belong to this exact run and reusable output."""
    if not token or not api_url:
        raise SigningError("GitHub API metadata verification requires a token")
    run = get_json(api_url, token, f"/repos/{REPOSITORY}/actions/runs/{expected['run_id']}")
    if (not isinstance(run, dict) or not isinstance(run.get("repository"), dict)
            or str(run.get("id")) != expected["run_id"]
            or run.get("run_attempt") != int(expected["run_attempt"])
            or run.get("event") != "workflow_dispatch"
            or run.get("path") not in CALLER_WORKFLOW_PATHS
            or run.get("head_branch") != "main"
            or run.get("head_sha") != expected["head_sha"]
            or str((run.get("repository") or {}).get("id")) != REPOSITORY_ID):
        raise SigningError("current run is not the expected manual main signing run")
    artifact = get_json(api_url, token,
                        f"/repos/{REPOSITORY}/actions/artifacts/{expected['artifact_id']}")
    workflow_run = artifact.get("workflow_run") if isinstance(artifact, dict) else None
    # A re-run of only the failed downstream jobs reuses the signing jobs of an
    # earlier attempt of this same run; accept that attempt, never a later one.
    name = re.fullmatch(rf"windows-signed-{re.escape(expected['run_id'])}-([1-9][0-9]*)",
                        str(artifact.get("name", "")) if isinstance(artifact, dict) else "")
    if (not isinstance(workflow_run, dict)
            or name is None
            or int(name.group(1)) > int(expected["run_attempt"])
            or str(artifact.get("id")) != expected["artifact_id"]
            or artifact.get("expired")
            or normalize_digest(artifact.get("digest"))
            != normalize_digest(expected["artifact_digest"])
            or str(workflow_run.get("id")) != expected["run_id"]
            or workflow_run.get("head_sha") != expected["head_sha"]
            or str(workflow_run.get("repository_id")) != REPOSITORY_ID):
        raise SigningError("signed artifact metadata does not match this run and output")
    expected["signing_run_attempt"] = name.group(1)
    return expected


def signing_attempt(expected):
    """Attempt whose signing jobs produced the artifact (defaults to the current one)."""
    return expected.get("signing_run_attempt") or expected["run_attempt"]


def verify_evidence(signed_dir, expected, name=None):
    """Verify the downloaded central artifact layout, evidence and signed bytes."""
    root = Path(signed_dir)
    if not root.is_dir():
        raise SigningError("signed artifact download directory is missing")
    if any(path.is_symlink() for path in root.rglob("*")):
        raise SigningError("signed artifact contains a symbolic link")
    name = name or pe_name()
    actual = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    if actual != {"evidence.json", "original/" + name, "signed/" + name}:
        raise SigningError(
            f"signed artifact has an unexpected file layout: {sorted(actual)}")
    evidence = json.loads((root / "evidence.json").read_text(encoding="utf-8"))
    if not isinstance(evidence, dict) or not isinstance(evidence.get("source"), dict):
        raise SigningError("central evidence source metadata is malformed")
    source = evidence["source"]
    if (evidence.get("schema_version") != 1
            or source.get("repository") != REPOSITORY
            or str(source.get("repository_id")) != REPOSITORY_ID
            or str(source.get("owner_id")) != OWNER_ID
            or source.get("workflow_ref") != expected["workflow_ref"]
            or source.get("service_workflow_ref") != CENTRAL_WORKFLOW
            or source.get("ref") != "refs/heads/main"
            or source.get("event") != "workflow_dispatch"
            or source.get("commit") != expected["head_sha"]
            or str(source.get("run_id")) != expected["run_id"]
            or str(source.get("run_attempt")) != signing_attempt(expected)
            or str(source.get("artifact_id")) != expected["unsigned_artifact_id"]
            or normalize_digest(source.get("artifact_sha256"))
            != normalize_digest(expected["unsigned_artifact_digest"])
            or source.get("policy_ref") != CENTRAL_POLICY
            or not re.fullmatch(r"[0-9a-f]{40}", str(source.get("policy_sha", "")))):
        raise SigningError(
            "central evidence does not bind the expected caller, run, policy or unsigned artifact")
    files = evidence.get("files")
    if not isinstance(files, list) or len(files) != 1:
        raise SigningError("central evidence does not contain exactly one approved PE file")
    item = files[0]
    if not isinstance(item, dict) or not isinstance(item.get("signature"), dict):
        raise SigningError("central PE signature evidence is malformed")
    if item.get("path") != name:
        raise SigningError("central evidence names an unexpected executable")
    original = (root / "original" / name).read_bytes()
    signed = (root / "signed" / name).read_bytes()
    original_hash = hashlib.sha256(original).hexdigest()
    signed_hash = hashlib.sha256(signed).hexdigest()
    signature = item["signature"]
    if (not is_pe32plus_x64(original) or not is_pe32plus_x64(signed)
            or normalize_digest(item.get("original_sha256")) != original_hash
            or normalize_digest(item.get("signed_sha256")) != signed_hash
            or original_hash == signed_hash
            or signature.get("valid") is not True
            or signature.get("timestamped") is not True
            or signature.get("subject") != PUBLISHER_SUBJECT
            or signature.get("profile_eku") != PROFILE_EKU
            or str(signature.get("signer_root_sha256", "")).lower() != SIGNER_ROOT_SHA256
            or str(signature.get("timestamp_root_sha256", "")).lower() != TIMESTAMP_ROOT_SHA256):
        raise SigningError(
            "signed executable bytes or central Authenticode evidence failed verification")
    return evidence


def apply_signed(root, signed_dir, expected):
    """Stage the verified signed executable and bind it to the built manifest."""
    from build_provenance import verify as verify_provenance
    root = Path(root).resolve()
    name = pe_name(root)
    evidence = verify_evidence(signed_dir, expected, name)
    item = evidence["files"][0]
    unsigned = build_directory(root) / name
    if not unsigned.is_file() or unsigned.is_symlink():
        raise SigningError("the built Windows executable is missing from build/windows-x64")
    manifest = verify_provenance(root, "windows-x64", unsigned)
    if normalize_digest(item["original_sha256"]) != manifest["binary_sha256"]:
        raise SigningError("central evidence does not bind the exact built Windows executable")
    if normalize_digest(item["original_sha256"]) != sha256(Path(signed_dir) / "original" / name):
        raise SigningError("central original executable differs from the uploaded bytes")
    signed_bytes = (Path(signed_dir) / "signed" / name).read_bytes()
    if not is_pe32plus_x64(signed_bytes):
        raise SigningError("signed executable is not an x64 PE32+ image")
    unsigned.write_bytes(signed_bytes)
    unsigned.chmod(0o755)
    evidence_copy = evidence_copy_path(root)
    evidence_copy.write_bytes((Path(signed_dir) / "evidence.json").read_bytes())
    record = {
        "schema": RECORD_SCHEMA,
        "target": "windows-x64",
        "unsigned_sha256": manifest["binary_sha256"],
        "signed_sha256": normalize_digest(item["signed_sha256"]),
        "evidence_sha256": sha256(evidence_copy),
        "caller_workflow_ref": expected["workflow_ref"],
        "service_workflow_ref": CENTRAL_WORKFLOW,
        "policy_ref": CENTRAL_POLICY,
        "policy_sha": evidence["source"]["policy_sha"],
        "commit": expected["head_sha"],
        "run_id": expected["run_id"],
        "run_attempt": signing_attempt(expected),
    }
    record_path(root).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    verify_record(root)
    return record


def verify_record(root):
    """Fail closed unless the staged record binds the built manifest and bytes."""
    record_file = record_path(root)
    if not record_file.is_file() or record_file.is_symlink():
        raise SigningError("windows-signing.json record is missing")
    record = json.loads(record_file.read_text(encoding="utf-8"))
    if (not isinstance(record, dict) or record.get("schema") != RECORD_SCHEMA
            or record.get("target") != "windows-x64"
            or record.get("caller_workflow_ref") not in CALLER_WORKFLOW_REFS
            or record.get("service_workflow_ref") != CENTRAL_WORKFLOW
            or record.get("policy_ref") != CENTRAL_POLICY
            or not re.fullmatch(r"[0-9a-f]{40}", str(record.get("policy_sha", "")))
            or not re.fullmatch(r"[0-9a-f]{40}", str(record.get("commit", "")))
            or not re.fullmatch(r"[0-9]+", str(record.get("run_id", "")))
            or not re.fullmatch(r"[0-9]+", str(record.get("run_attempt", "")))
            or not re.fullmatch(r"[0-9a-f]{64}", str(record.get("signed_sha256", "")))
            or not re.fullmatch(r"[0-9a-f]{64}", str(record.get("evidence_sha256", "")))
            or not re.fullmatch(r"[0-9a-f]{64}", str(record.get("unsigned_sha256", "")))):
        raise SigningError("windows-signing.json record is malformed")
    evidence_copy = evidence_copy_path(root)
    if not evidence_copy.is_file() or evidence_copy.is_symlink():
        raise SigningError("windows-signing evidence copy is missing")
    if sha256(evidence_copy) != record["evidence_sha256"]:
        raise SigningError("windows-signing evidence copy does not match the record")
    evidence = json.loads(evidence_copy.read_text(encoding="utf-8"))
    source = evidence.get("source") if isinstance(evidence, dict) else None
    files = evidence.get("files") if isinstance(evidence, dict) else None
    if (not isinstance(source, dict) or not isinstance(files, list) or len(files) != 1
            or source.get("service_workflow_ref") != CENTRAL_WORKFLOW
            or source.get("policy_ref") != CENTRAL_POLICY
            or source.get("policy_sha") != record["policy_sha"]
            or source.get("commit") != record["commit"]
            or str(source.get("run_id")) != record["run_id"]
            or str(source.get("run_attempt")) != record["run_attempt"]
            or not isinstance(files[0], dict)
            or normalize_digest(files[0].get("signed_sha256")) != record["signed_sha256"]
            or normalize_digest(files[0].get("original_sha256")) != record["unsigned_sha256"]):
        raise SigningError("windows-signing evidence does not match the record")
    return record


def verify_staged(root, target, manifest, executable):
    """Called from build_provenance.verify when the Windows bytes differ."""
    if target != "windows-x64":
        raise ValueError("stale or mixed-source CLI build manifest: " + target)
    record = verify_record(root)
    if record["unsigned_sha256"] != manifest["binary_sha256"]:
        raise SigningError("signing record does not bind the built manifest binary")
    if record["signed_sha256"] != sha256(executable):
        raise SigningError("staged Windows executable differs from the signed record")


def staged_record(root):
    record_file = record_path(root)
    if not record_file.is_file() or record_file.is_symlink():
        return None
    return verify_record(root)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("verify", "apply", "status"))
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--signed-dir", type=Path,
                        help="downloaded central windows-signed artifact directory")
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            record = staged_record(args.root)
            print(json.dumps(record or {"signed": False}, indent=2))
            return 0
        expected = env_expected(os.environ)
        verify_run_metadata(
            expected, os.environ.get("GITHUB_API_URL", ""), os.environ.get("GH_TOKEN", ""))
        if args.command == "verify":
            evidence = verify_evidence(args.signed_dir, expected)
            item = evidence["files"][0]
            print("Verified signed Windows executable:",
                  "sha256=" + item["signed_sha256"],
                  "publisher=" + item["signature"]["subject"],
                  "policy=" + evidence["source"]["policy_sha"])
            return 0
        record = apply_signed(args.root, args.signed_dir, expected)
        print("Staged signed Windows executable:",
              "sha256=" + record["signed_sha256"],
              "unsigned_sha256=" + record["unsigned_sha256"])
        return 0
    except (SigningError, OSError, KeyError, TypeError, json.JSONDecodeError,
            urllib.error.URLError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
