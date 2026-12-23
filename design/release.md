# Release

Every package-index upload is triggered from this repo and nothing else: a
matching tag publishes to PyPI, a manual workflow dispatch publishes only to
TestPyPI, and an ordinary push publishes nothing. The two packages are
versioned independently, and the tag selects which one publishes. Publishing runs in
[`.github/workflows/release.yml`](../.github/workflows/release.yml) via Trusted
Publishing (OIDC), so no token is needed.

| Tag pushed | Package published (version source) |
|---|---|
| `boto3-s3-v<version>` | `boto3-s3` library (`pyproject.toml`) |
| `boto3-s3-cli-v<version>` | `boto3-s3-cli` CLI (`cli/pyproject.toml`) |

What ships is the `version` in that package's `pyproject.toml`, **not** the tag.
The tag only triggers the run and must agree with it, or the workflow stops and
publishes nothing. So edit `pyproject.toml` first, then tag to match.

## One-time setup

Trusted Publishing needs matching registrations on the GitHub side and the
index side; no API token is stored anywhere.

1. **GitHub environments**: create `pypi` and `testpypi` in the repository
   settings (Settings > Environments; empty, no protection rules required).
   The workflow's `environment:` resolves to one of them - `pypi` for a tag
   push, `testpypi` for a `workflow_dispatch` dry run - and the OIDC token
   names that environment, which (Test)PyPI verifies.
2. **(Test)PyPI trusted publishers**: on PyPI, register a trusted publisher
   for **each package** (`boto3-s3` and `boto3-s3-cli`): owner `izumo-m`,
   repository `boto3-s3`, workflow `release.yml`, environment `pypi`. On
   TestPyPI, the same two registrations with environment `testpypi` (needed
   only for dry runs). A package that has never been uploaded is registered
   as a *pending* publisher; the project name is claimed on its first
   publish.

The environment name registered on (Test)PyPI must match the workflow's
`environment:` value exactly, or the token exchange is refused and nothing
uploads.

## Choosing the version

What a release promises is what `docs/` promises ([`overview.md`](./overview.md)
section 4), so the version number follows the `docs/` changes since the last
release.

- While the version is 0.x, a change to a `docs/` promise takes a minor
  version, an incompatible one included. Anything else - a reworked mechanism,
  an internal refactoring, a performance gain, a fix that leaves the promises
  as they were - takes a patch. CHANGELOG lines do not decide it: a patch
  release lists its fixes and reworks too. This is what lets the CLI's
  `boto3-s3>=X.Y.Z,<X.Y+1.0` range (step 1 below) take the library's later
  patch releases.
- Performance is part of the promise only where `docs/` states a guarantee.
- Raising the SDK floor takes a minor version: the floor is a requirement on
  the environment, not a change to the API.
- For the CLI, following `aws s3` - a change of behavior, exit code or wording
  to match it - is never a breaking change, since matching `aws s3` is what the
  CLI is for: a fix to a compatibility bug takes a patch, a change made for
  compatibility a minor, never a major. Every option the CLI takes is an
  `aws s3` option, so its version promise covers only the deliberate
  differences from `aws s3` that
  [`aws-differences.md`](../docs/cli/aws-differences.md) records, such as a
  protection it keeps on.

## Releasing

Work happens on `develop`; releases are cut on `main`, and the tag lives on
`main`'s merge commit. Both packages release from this same branch line — the
tag prefix selects which one publishes — so they can go out together (two tags
on one commit) or independently (one tag).

The steps below release `boto3-s3` X.Y.Z. A CLI release follows the same steps
with `cli/pyproject.toml`, `cli/CHANGELOG.md`, and a `boto3-s3-cli-vX.Y.Z` tag.
A joint release puts both tags on the same merge commit, but pushes them in
order (see step 3).

**Before cutting the release, confirm CI is green on `develop`.** The latest
`ci.yml` run on the branch tip must have finished with every job passing - the
whole matrix, including `windows-latest` and each Python version. This is a hard
precondition: a red, cancelled, or still-running job on the tip blocks the
release; fix it, push, and re-confirm before continuing. The release workflow
reruns the source-quality gates before building, but only on `ubuntu-latest` and
only after the tag is pushed, so a platform-specific failure (a Windows-only one,
say) would surface there only by burning a version tag. Verify up front:

    gh run list --branch develop --limit 1   # the tip run and its overall status
    gh run view <run-id>                     # per-job breakdown; --log-failed for a failure

1. On `develop`, make a single `chore: release X.Y.Z` commit that bumps:
   - `pyproject.toml` `version` to `X.Y.Z`
   - `uv.lock` (run `uv lock` to refresh)
   - `CHANGELOG.md`: rename `[Unreleased]` to `[X.Y.Z] - YYYY-MM-DD`, then update
     the links at the bottom — add `[X.Y.Z]: .../compare/...vX.Y.Z` and repoint
     `[Unreleased]` to `.../compare/boto3-s3-vX.Y.Z...HEAD` (the CLI changelog
     uses the `boto3-s3-cli-vX.Y.Z` tag).
   - For a CLI release: check that `cli/pyproject.toml`'s `boto3-s3` range
     covers the library version the CLI code actually needs — when the CLI uses
     an API added in the library version being released alongside it, the floor
     **must** be that version (`boto3-s3>=X.Y.Z,<X.Y+1.0`). A stale floor
     resolves an older library from PyPI and crashes at runtime. Between
     releases, `develop` intentionally keeps the last *released* floor (the
     workspace resolves the library from source, so development never needs
     an early bump); updating the range is this step, done at release time —
     a pre-release audit that sees the older floor on `develop` is looking at
     the intended state, not a pending action.
2. Merge into `main`, keeping the merge commit as a clear release boundary:
   ```bash
   git switch main && git merge --no-ff develop
   ```
3. Tag that merge commit, push `main` on its own, then push the tag — **the
   tag push is what publishes**. GitHub has been seen not to start its
   dependency graph job for a push that updates `main` together with other
   refs; the graph, and the Dependabot alerts drawn from it, then keep
   describing an older `uv.lock`. For a joint release, publish the **library
   first and wait for its Actions run to finish**: the CLI's install resolves
   `boto3-s3` from PyPI, so the dependency must exist there before the CLI
   lands. The workflow enforces this — a CLI release aborts before upload
   unless the target index already serves a `boto3-s3` version satisfying the
   CLI's dependency range. (For the same reason, a TestPyPI dry run of the CLI
   needs the library dry-published there first.)
   ```bash
   git tag boto3-s3-vX.Y.Z
   git push origin main
   git push origin boto3-s3-vX.Y.Z
   # joint release: after the boto3-s3 run is green on the Actions tab
   git tag boto3-s3-cli-vA.B.C
   git push origin boto3-s3-cli-vA.B.C
   ```
4. Confirm that the run of each pushed tag finished green and that its GitHub
   Release is there. The workflow creates the release after the upload, with the
   changelog section from step 1 as the notes; a version without such a section
   stops the run before anything uploads. The library release carries the
   repository's "Latest" badge; a CLI release never takes it. If only the
   `github-release` job failed, the package is already published: rerun that
   job alone.
   ```bash
   gh run list --workflow release.yml --limit 2
   gh release list --limit 2
   gh run rerun <run-id> --failed   # only if github-release failed
   ```
5. Bring `develop` back level with `main` so the two lines stay in sync:
   ```bash
   git switch develop && git merge --ff-only main && git push origin develop
   ```

Watch the run in the Actions tab. Before building, the release workflow syncs
the locked workspace and reruns formatting, lint, type checking, and the default
test suite; a version, dependency, or source-quality failure uploads nothing.

## Dependabot pull requests

GitHub checks `uv.lock` against its advisory database and, when a locked
version gains a known vulnerability, opens a pull request bumping that one
package. Such PRs always target `main`: GitHub raises security PRs against
the default branch, which is also the branch the repository's alert state is
evaluated on. Work happening on `develop` is no reason to reroute them —
treat the PR like a hotfix:

1. Confirm CI is green on the PR.
2. Merge it into `main`; this is what flips the alert to fixed. Applying the
   bump on `develop` instead leaves the alert open until the next release,
   because alert state tracks `main` only.
3. Leave `develop` as it is. The next release brings the bump in: its step 2
   merges `develop` into `main`, which already holds the bump, and its step 5
   brings `develop` level with that merge. Until then `develop` locks the
   version from before the bump; if `develop` changes `uv.lock` meanwhile, the
   two locks conflict in release step 2, and the lock is regenerated there
   (with the pinned uv, below).

Two notes for perspective: `uv.lock` serves development and CI only — the
published packages declare version ranges, so a lock-only advisory does not
by itself affect users of the released artifacts. And regenerate the lock
only with the uv that `mise.toml` pins, the one the workflows install: uv
generations format the lock slightly differently, so a regeneration from a
mismatched uv rewrites unrelated lock lines alongside the actual bump.
