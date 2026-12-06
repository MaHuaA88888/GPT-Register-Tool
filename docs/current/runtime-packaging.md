# Runtime Packaging

The Windows package ships a pinned CPython under `runtime/python` and the WPF
host prefers it when no interpreter is configured. The setup EXE bundles its
own .NET runtime; the WPF desktop EXE is framework-dependent and requires the
**.NET 10 Desktop Runtime x64** on the target computer. The setup's runtime does
not install a system-wide runtime for the desktop app.

## What ships

| Piece | Location | Owner |
| --- | --- | --- |
| Pinned interpreter | `<package>/runtime/python/python.exe` | `scripts/stage_python_runtime.ps1` |
| Pinned artifact record | `scripts/runtime_manifest.json` | Governance test |
| Staging stamp | `<package>/runtime/python/RUNTIME-STAMP.json` | Staging script |
| Installed dependency set | `<package>/runtime/python/PIP-FREEZE.txt` | Staging script |
| Desktop host | `<package>/dist/net10/SmsWorkbench.exe` | `SmsWorkbench/` |

The interpreter is `astral-sh/python-build-standalone` for `win-x64`, matching
the version CI runs Python tests under. The archive is identified by URL **and**
SHA-256 in the manifest; the staging script refuses to extract on a mismatch,
and the release payload gate refuses to ship a runtime whose stamp disagrees
with the manifest.

The manifest is also the **single source of the minimum version** the project
claims: `pyproject.toml` (`requires-python`), `.github/workflows/ci.yml`,
`pyrightconfig.json`, the ruff `target-version`, both READMEs and the runtime
check in `scripts/preflight_env.py` all state the same minor version, and
`tests/governance/test_python_version_floor.py` fails on any one that drifts.
The floor is 3.12 because that is what is tested; 3.10/3.11 were previously
promised with no job behind them.

## Interpreter resolution

`PythonPathResolver` uses this order:

1. a non-default `runtime.python_path` setting (an explicit operator choice,
   including a development `.venv` or a bare `py`);
2. the bundled `runtime/python/python.exe`;
3. `python` from `PATH`.

Only the unconfigured default (`python`, or an empty setting) may be upgraded to
the bundled runtime. A configured value always wins, so pointing the app at a
venv cannot silently switch interpreters.

## Building a package

Build on Windows with the SDK selected by `global.json` and the project's
Python build dependencies installed. Use the supported entry points:

```powershell
# 1. Stage the pinned interpreter and its dependencies (network required).
.\scripts\stage_python_runtime.ps1

# 2. Build the package. The runtime is copied to runtime\python.
.\scripts\build_installer.ps1

# Dev-only package that relies on a checkout venv instead:
.\scripts\build_installer.ps1 -SkipBundledPython
```

`stage_python_runtime.ps1 -DryRun` validates the manifest and prints the
resolved plan without touching the network; CI and the governance test use it to
keep the script and the manifest honest.

A release build **fails** when the runtime is missing. `-SkipBundledPython`
exists for local packages, not for published assets.

The installer entry point also runs `SmsWorkbench/build_dotnet.ps1`, then writes
the setup EXE, portable ZIP and SHA-256 manifest to `dist/release/`. Rebuild both
applications after changing their project settings: do not use `-SkipPublish`
with an older desktop publish. An already downloaded setup EXE cannot pick up
source changes; use the newly built package.

## Windows 10 startup and CET

The reported setup crash on Windows 10 21H2 x64, build **19044.1288**, says
`Your Windows doesn't fully support CET. Please install all available Windows updates.`
and records `0x80131506` (`COR_E_EXECUTIONENGINE`). In
[.NET 10.0.15's Thread::StaticInitialize](https://github.com/dotnet/runtime/blob/v10.0.15/src/coreclr/vm/threads.cpp#L7639),
that message is fatal when shadow stacks are enabled but the required special
user-mode APC support is unavailable. Initialization checks both `QueueUserAPC2`
and its ability to deliver the interrupted thread context. This matches the
setup log; it does not establish whether the desktop EXE also crashed.

Starting with .NET 9, both apphost and singlefilehost enable CET compatibility
by default. Both executable projects now set `CETCompat=false`, the
[official application-level workaround](https://learn.microsoft.com/en-us/dotnet/core/compatibility/interop/9.0/cet-support).
The SDK clears the CET compatibility flag in the generated native EXEs, before
Windows selects the process mitigation and before managed startup runs. This
**removes these applications' default opt-in to CET hardware shadow-stack
protection**, including on newer Windows systems. It does not change the
machine-wide exploit protection configuration. An explicitly enforced process
mitigation can still require checking on the target computer.

Keep the existing .NET target and dependency versions: this failure has a
documented application-level fix and does not justify a framework downgrade.
Microsoft's discussions in [runtime#108589](https://github.com/dotnet/runtime/issues/108589)
and [runtime#110920](https://github.com/dotnet/runtime/issues/110920) confirm the
old-patch failure and workaround. Microsoft support still depends on the OS
edition's lifecycle and installed updates; this compatibility change is not a
claim that every unpatched Windows installation is supported.

The setup is distributed as a single EXE. The .NET Windows
[singlefilehost statically links the core runtime](https://github.com/dotnet/runtime/blob/v10.0.15/src/native/corehost/apphost/static/CMakeLists.txt),
so `coreclr.dll`, `clrjit.dll`, `hostfxr.dll` and `hostpolicy.dll` need not appear
as separate bundle entries. The runtime pack marks them `DropFromSingleFile`.
The current WinForms setup has no additional native DLLs in its publish output;
the managed runtime and Windows Forms assemblies are embedded. Comparing
publishes with `IncludeNativeLibrariesForSelfExtract` enabled and disabled
produced identical EXEs, so no packaging option change is needed here. If native
dependencies are added later, follow the
[single-file native library guidance](https://learn.microsoft.com/en-us/dotnet/core/deploying/single-file/overview#native-libraries)
and check again for required sidecars before distributing only the EXE.

For release verification:

1. Build through `scripts/build_installer.ps1` without `-SkipPublish`. Inspect
   both `dist/net10/SmsWorkbench.exe` and the final setup EXE's PE debug
   directory: `IMAGE_DEBUG_TYPE_EX_DLLCHARACTERISTICS` (type 20) must have the
   `IMAGE_DLLCHARACTERISTICS_EX_CET_COMPAT` bit (`0x1`) cleared. The ordinary PE
   optional-header `DllCharacteristics` field is not the CET flag.
2. Inspect the setup bundle's `includedFrameworks`, `.deps.json`, and embedded
   runtime assemblies. Account for native components statically linked into
   singlefilehost; do not treat their absence from the bundle file list as a
   missing-runtime failure. Confirm that copying only the setup EXE does not
   omit required sidecar DLLs.
3. On the target **19044.1288** computer, launch the new setup EXE from a clean
   folder containing only that file and confirm the installer window appears.
   Install into a fresh test directory. Install the .NET Desktop Runtime x64
   required by `dist/net10/SmsWorkbench.runtimeconfig.json`, then launch the
   installed `dist/net10/SmsWorkbench.exe` and confirm its main window appears.
   Check the Application event log for each process separately. Do not count a
   successful build or silent extraction as a successful GUI startup test.

### Verification of this change (2026-12-04)

The available host was Linux ARM64 with PowerShell 7.7.0, not the target Windows
installation. `SmsWorkbench/build_dotnet.ps1` published the desktop successfully
with SDK 10.0.300 and again with SDK 10.0.404 (allowed by `global.json`), using
`EnableWindowsTargeting=true`. Both invocations then failed in the existing
Windows-only cleanup path guard. The installer entry point also stopped at its
Windows-only directory guard; its exact publish command was subsequently run
in isolation with a staged development payload, without bundled Python.
These are cross-publish checks, not successful end-to-end Windows script runs
or a production release build.

Both final EXEs, including the desktop EXE extracted from the setup's embedded
payload, are x64 and have extended DLL characteristics `0x0`; the SDK's apphost
and singlefilehost templates have `0x1`. The setup bundle declares both .NET
frameworks at 10.0.15. All 251 embedded runtime assemblies/resource assemblies
match the runtime packs byte-for-byte, and its native code section matches the
SDK's singlefilehost. The publish directory contains only the setup EXE.

The 49 existing PowerShell-encoding, SDK-lock and line-ending checks passed
(`pytest --noconftest` on those three test files). PowerShell parsing, the format
guard, documentation consistency, the tracked-file line-ending/secret guards,
and `git diff --check` also passed. Windows desktop tests, the full application
test suite, and both GUI launches on build 19044.1288 remain unverified.

## Still external

- **.NET 10 Desktop Runtime x64** for `SmsWorkbench.exe`; the setup EXE carries
  its own runtime and can display its window without a system-wide .NET install.
- **Browser binaries** for Playwright/Camoufox drivers, obtained by the driver
  itself when that path is used.

(Sentinel PoW / Turnstile / SO challenges now run in-process through the bundled
native Rust `sms_tool/sentinel/runtime/sentinel_vm.dll`; Node.js is no longer an
external runtime dependency.)

## Updating the pin

1. Pick the release asset from `python-build-standalone` (`win-x64`,
   `install_only.tar.gz`, the Python version CI uses).
2. Update `scripts/runtime_manifest.json` with the release, asset, URL and
   SHA-256.
3. Re-run `.\scripts\stage_python_runtime.ps1 -Force` and
   `python -m pytest tests/governance/test_runtime_manifest.py`.
4. Rebuild the package and confirm `--doctor --json` runs through the bundled
   interpreter.
