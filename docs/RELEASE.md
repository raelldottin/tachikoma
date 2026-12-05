# Release instructions


A Tachikoma release is a source archive built from a version tag on `main`. There is no installer, wheel or PyPI package. Every check that gates a change or a release runs offline with mocked game traffic. A release therefore says nothing about compatibility with the current live game server.

The workflow details live in [.github/workflows/README.md](../.github/workflows/README.md). This page is the short operator procedure.

## Versioning

- **The tag is the version.** No module declares a `__version__`, and the `[project]` table in `pyproject.toml` carries the placeholder version `0.0.0`, never the release version.
- **Dependency locks.** `pyproject.toml` declares the 7 runtime pins of `requirements.txt` and a `ci` dependency group (ruff, PyYAML, and pydantic for the Boundroom-synced automation harness). `uv.lock` resolves them with hashes, and `requirements_lock.txt` is its hash-pinned export of the runtime and `ci` packages. After changing a pin, run `uv lock`, then `uv export --frozen --group ci --no-emit-project --no-annotate --no-header --format requirements-txt -o requirements_lock.txt`. `uv lock --check` (run by hand; no workflow runs it) and `tests/test_dependency_locks.py` fail when the files disagree. `uv sync --frozen --group ci` installs the runtime and `ci` packages from `uv.lock`; plain `uv sync --frozen` installs only the runtime packages and removes everything else from `.venv`, including ruff, which `make lint` needs. `requirements.txt` and `.github/requirements-ci.txt` are unchanged and are still what the workflows install.
- **Format.** `X.Y.Z` or `vX.Y.Z`, with no leading zeros. `scripts/ci.py` rejects anything else before packaging. Existing tags use bare numbers (`1.1.0` to `1.1.8`), so keep that form.
- **Latest release.** `1.1.8`, tagged on `6442298` (#85) and published on 2026-10-19. The roadmap work merged after #91 is not in any release yet.
- **Bump rules are not defined.** The repository has no policy for when to raise the major, minor or patch number. The maintainer chooses the next version.
- **README.md version line.** `README.md` is generated from `README.template` by the hooks in `.githooks/`. They write `git describe` output into `git config current.version`, and run only in a clone with `git config core.hooksPath .githooks`. The line is not tied to releases and can be stale; `main` currently shows `1.1.7-280`.

## CI gates for a change

Every pull request to `main` runs **Blocking CI** (`blocking-ci.yml`). Branch protection on `main` requires the **`CI required`** check, requires the branch to be up to date, and applies to administrators. No review approval is required by branch protection.

`CI required` passes only if both upstream workflows succeed. A failed, cancelled, skipped or missing result fails it (`python scripts/ci.py gate`).

| Job | Workflow | What it checks |
| --- | --- | --- |
| Repository and automation harness | `automation-check.yml` | Workflow policy (read-only permissions, pinned actions, timeouts), every tracked Python file compiles, no tracked file over 1 MiB, no whitespace errors, actionlint 1.7.12, `automation.tests.test_harness` |
| Python lint ratchet | `automation-check.yml` | Ruff findings must match `.github/ruff-baseline.json` exactly (12 recorded legacy findings). New findings fail, and so do baseline entries that have been fixed. `scripts/ci.py` and `tests/test_ci.py` must also be Ruff-formatted. |
| Tests | `python-tests.yml` | The full `tests/test_*.py` unittest suite on Ubuntu, Python 3.13. A Python audit hook fails the run on any socket or HTTP connection, even if a test swallows the error. |

After merge, **Post-merge CI** (`postmerge-ci.yml`) runs the same checks on Ubuntu, macOS and Windows with Python 3.11 and 3.13. Windows runs only a portable smoke subset (`test_security`, `test_game_formulas`, `test_crew_leveling`, `test_ship_layout`, `test_ci`). A post-merge failure is a failure on `main`; it does not undo the merge.

Type checking (`ty`) is advisory and not part of any gate.

### Running the gates locally

```sh
python -m pip install -r .github/requirements-ci.txt
python scripts/ci.py repository
python scripts/ci.py lint
python scripts/ci.py test
python -m ruff format --check scripts/ci.py tests/test_ci.py
make automation-check
```

Queued slices also list their own required validations in `automation/queue/slices.json`, usually `make syntax-check`, `make test` and `git diff --check`. `make lint` still reports the whole-tree legacy Ruff debt and is not the CI gate.

## Cutting a release

1. Make sure the commit to release is on `main` and its Post-merge CI run passed.
2. Optional dry run. This runs every check and builds the archive under a synthetic `0.0.0` tag, without creating a tag or a release:

   ```sh
   gh workflow run release.yml --repo raelldottin/tachikoma --ref main
   ```

   The archive is kept as the `source-release` Actions artifact for 14 days.
3. Tag the commit and push the tag:

   ```sh
   git tag X.Y.Z <commit-on-main>
   git push origin X.Y.Z
   ```

4. The tag push starts **Source release** (`release.yml`):
   - `checks` and `tests` run again on the tagged commit, on the full Ubuntu/macOS/Windows and Python 3.11/3.13 matrix;
   - `build` checks that the tag names the checked-out commit and that the commit is an ancestor of `origin/main`, then writes `tachikoma-X.Y.Z.tar.gz`, `release-manifest.json` and `SHA256SUMS` to `dist/`;
   - `verify` downloads the artifact, checks the digests, and checks that the manifest's tag, version and commit match the workflow;
   - `publish` checks the digests again and creates a **draft** GitHub release with generated notes. It is the only job with `contents: write`, and it does not run project code.
5. Review the draft in GitHub, edit the notes if needed, and publish it by hand. Nothing is published automatically.

If a release for the tag already exists, `publish` fails rather than overwriting it. Resolve the existing draft or release by hand before re-running.

## What the archive contains

The archive is built from Git objects at the tagged commit, not from the working tree, so untracked and uncommitted files never reach it. It contains:

- `run.py`, `requirements.txt`, `LICENSE` and `README.md`;
- the `.py` files under `sdk/`;
- package data under `sdk/` from an explicit allow-list of extensions, currently only `.json`. This ships the bundled scenarios in `sdk/simulation/scenarios/*.json`, so `sdk.simulation.load_scenario("single-account")` works from an extracted archive.

Member order, timestamps (the commit time), ownership (uid/gid 0, no names), file modes (0644, or 0755 for executables) and gzip headers are fixed, so the same commit builds byte-identical archives. `release-manifest.json` and `SHA256SUMS` are unchanged; the manifest's `files` count includes the data files.

It does not contain tests, docs, `automation/`, `scripts/`, logs, captures or device files. Under `sdk/`, anything in a `tests/`, `test/` or `__pycache__/` directory and any file with an extension outside the allow-list is left out. The build refuses the release, instead of quietly dropping the file, when:

- an allowed `sdk/` data file has a path that looks private: a hidden file or directory, or a path word such as `secret`, `password`, `token`, `credential`, `cookie`, `session`, `auth`, `capture`, `device`, `profile`, `dump`, `har`, `pcap`, `log` or `env` (the full list is `RELEASE_PRIVATE_WORDS` in `scripts/ci.py`);
- an `sdk/` `.json` file is not valid UTF-8 JSON.

A test in `tests/test_ci.py` checks every tracked file against these rules and parses every selected `sdk/` `.json` file, so a tracked file that would block a release fails CI first. To ship a new kind of package data, add its extension to `RELEASE_SDK_DATA_SUFFIXES` with a test. Dependencies are not bundled; install them from `requirements.txt`. `pyproject.toml`, `uv.lock` and `requirements_lock.txt` are not in the archive.

## What is manual or undefined

- Choosing the version number (no bump policy).
- Writing release notes beyond GitHub's generated list.
- Publishing the draft release.
- Keeping the `README.md` version line current.
- There is no changelog file.
- No release step runs anything against the live game. Any live verification has to be done and recorded separately, and none has been recorded for the roadmap work (see [known limitations](baseline/known-limitations.md)).

The scheduled `daily-run.yml` workflow is separate from validation and releases. It runs the legacy `run.py` daily sequence with `--run-battle` against the accounts configured in repository secrets. It does not use the roadmap's runner, journal or scheduler.
