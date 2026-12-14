# Windows Authenticode signing (central service)

The Windows x64 helper (`overlay-cli.exe`) is Authenticode-signed by the central
service in [miyako/4d-windows-signing](https://github.com/miyako/4d-windows-signing)
before assembly. Signing uses Azure Trusted Signing; private keys never leave
the service and this repository holds no signing secret. The architecture,
reusable workflow and evidence format follow [miyako/shadow](https://github.com/miyako/shadow).

Status: **implemented and regression-tested with synthetic artifacts; not yet
exercised end-to-end.** The repository is enrolled in the central service
([miyako/4d-windows-signing#81](https://github.com/miyako/4d-windows-signing/pull/81),
merged as `c812545` after its `policy-check` passed), but no GitHub Actions run
or real signed executable exists yet — the signing canary must still be
dispatched to prove the path.

## Enrollment (performed once, by the service maintainer)

The central service policy must contain exactly this entry before any signing
run is accepted:

```json
{"repository":"miyako/Overlay","repository_id":"1447580760","owner_id":"1725068",
 "caller_workflow_ref":"miyako/Overlay/.github/workflows/windows-signing.yml@refs/heads/main",
 "additional_caller_workflow_refs":["miyako/Overlay/.github/workflows/publish.yml@refs/heads/main"],
 "oidc_subject":"repo:miyako@1725068/Overlay@1447580760:ref:refs/heads/main",
 "ref":"refs/heads/main","event":"workflow_dispatch","files":["overlay-cli.exe"]}
```

## What is signed, and by what

| Item | Value |
| --- | --- |
| Reusable workflow pin | `miyako/4d-windows-signing/.github/workflows/sign-windows.yml@64b109de5473650452815bffe045dc2006abfaf4` |
| Azure account / profile | `fourD-japan` / `fourD-public` (`https://jpe.codesigning.azure.net/`) |
| Publisher subject | `CN=株式会社フォーディー・ジャパン, O=株式会社フォーディー・ジャパン, L=渋谷区, S=Tokyo-to, C=JP` |
| Profile EKU | `1.3.6.1.4.1.311.97.463203905.194164305.189419576.777365369` |
| Signer and timestamp root SHA256 | `5367f20c7ade0e2bca790915056d086b720c33c1fa2a2661acf787e3292e1270` |
| Signed artifact | `windows-signed-{run_id}-{run_attempt}` containing `evidence.json`, `original/overlay-cli.exe`, `signed/overlay-cli.exe` |

Callers pass the freshly built `overlay-cli.exe` artifact id/digest; the
service verifies caller identity through OIDC (`workflow_dispatch` on
`refs/heads/main` of an enrolled caller workflow), signs, timestamps, and
publishes the signed artifact plus machine-readable evidence binding source
commit, run, artifact hashes, policy SHA and signature properties.

## Workflow flow

`.github/workflows/windows-signing.yml` (manual dispatch only, `permissions:
{}`, repo/owner guard on every job):

1. **build** (windows-2022): run the Python CLI tests and build
   `build/windows-x64/overlay-cli.exe` with `build-manifest.json`; upload it as
   `windows-unsigned-...` with id/digest outputs.
2. **sign**: call the pinned central reusable workflow with `id-token: write`.
3. **verify** (ubuntu-24.04): download both artifacts by id, then
   `python scripts/windows_signing.py verify --signed-dir signed-artifact`
   re-checks run metadata against the GitHub API, the exact three-file layout,
   source binding, Authenticode validity, timestamping, publisher subject,
   profile EKU and root hashes, and that signed bytes differ from original.

`publish.yml` performs the same call inline (`windows_sign` → `sign_windows`)
when the release policy requires signing, and the `compile` job applies the
result:

```sh
python scripts/windows_signing.py apply --root . --signed-dir build/windows-signed
```

`apply` verifies the built executable's `build-manifest.json` provenance,
requires the evidence `original/` bytes to bind the exact built binary, stages
the signed executable (mode 0755), writes `build/windows-x64/windows-signing.json`
and `windows-signing-evidence.json`, and validates the record. Assembly then
copies the evidence beside `Resources/bin/Windows/overlay-cli.exe` as
`overlay-cli.exe.signing-evidence.json`; packaging and publication verify it.

## Release policy

`release-policy.json` carries `windows_authenticode_versions` alongside
`apple_notarized_versions`:

```json
{"schema":1,"apple_notarized_versions":[],"windows_authenticode_versions":[]}
```

Exact prefix-free versions, or exactly `["*"]` to require signing for every
release (never mixed). Unlisted versions stay unsigned; a missing or malformed
policy fails closed. Manual `require_windows_signing` (and the helpers'
`--require-windows-signing`) can escalate an unsigned version but can never
downgrade a policy-required one. `scripts/sign_release.py policy --root .`
emits both `apple_signing` and `windows_signing` outputs without touching
secrets.

## Fail-closed gates

* The signed record and evidence are bound to the built binary's provenance
  (`build_provenance.verify`); substituted executables, stale manifests and
  unsigned-with-evidence combinations are rejected at assembly, packaging and
  publication.
* `release_assets.py` verifies the published ZIP contains the recorded signed
  executable and evidence, that the bytes hash to `signed_sha256`, and that the
  embedded evidence re-binds the pinned central workflow, policy SHA and signed
  bytes.
* Unsigned publications must not conceal signing evidence: the acceptance
  report's `windows_signing` step must be exactly `{"status":"not_run"}` when
  the policy does not require signing.

## Local limitations

Windows Authenticode verification requires the central service, Azure
Trusted Signing and GitHub Actions; none is available locally. Every local
regression uses synthetic PE images and synthesized evidence files
(`tests/test_windows_signing.py`). Until an authorized Actions run completes,
the Windows signature path is `not_run` evidence, never `passed`.
