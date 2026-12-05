# AGENTS.md

libvcs is a typed Python library that detects and parses Git, Mercurial, and
Subversion URLs, wraps their command-line tools, and synchronizes local
checkouts against a remote — plus a pytest plugin for testing against real,
disposable VCS repositories. It powers
[vcspull](https://github.com/vcs-python/vcspull).

Follow the conventions already in the tree, and keep a change scoped to what
was asked for.

## What is here

| Path | What it is |
| ---- | ---------- |
| `src/libvcs/url/` | URL detection and parsing for git, hg, svn; rule registry |
| `src/libvcs/cmd/` | Typed wrappers around the `git`, `hg`, `svn` binaries |
| `src/libvcs/sync/` | Repository sync (clone, update, obtain) built on `cmd/` |
| `src/libvcs/_internal/` | Subprocess runner, dataclasses, `QueryList`; no compatibility guarantee |
| `src/libvcs/pytest_plugin.py` | `pytest11` plugin: fixtures for disposable git/hg/svn repos |
| `tests/` | Test suite, laid out to mirror `src/libvcs/` |
| `docs/` | Sphinx (MyST) site; build with `just build-docs` |
| `CHANGES` | Changelog; rendered as the docs changelog page |
| `README.md` | Project overview; listed in `testpaths` (see below) |
| `justfile` | Task runner for tests, lint, ty, and docs |

## Which policy applies

- Documentation, user-facing text, `CHANGES`, release notes, commit messages,
  docstrings, and source comments:
  [.github/WRITING.md](.github/WRITING.md)
- Design, planning, and pull request review decisions:
  [REVIEW.md](REVIEW.md)
- Environment, the gates, tests, documentation builds, releases, and pull
  requests: [.github/CONTRIBUTING.md](.github/CONTRIBUTING.md)

Each of those is the single home for its subject. Where a rule seems to be
stated twice, the file listed above is the one that governs.

## Change discipline

- Make the smallest coherent change that solves the verified problem; keep
  unrelated cleanup out of it.
- Reuse an existing file, helper, API, or test before adding a new one.
- Add a file only for a durable boundary — a distinct responsibility,
  independent reuse, or splitting an oversized module — not for a single-use
  helper or a one-line re-export.
- Add a test for every user-visible behaviour change, and a `CHANGES` entry
  for every change to the public API or pytest fixtures.
- A passing gate is evidence only once it has been shown capable of failing.
  Pair a new test with a deliberate break that proves it bites.
- Before planning code changes, check the owning module and sibling entry
  points against [REVIEW.md](REVIEW.md).

## Python typing

Give callers the most precise signature that covers supported behavior. Use
`object` for a parameter only when every value is valid or when the function
accepts unknown input for validation. Narrow unknown values before using them.
Reserve `Any` for an inherently dynamic interface where Python cannot express
the input contract. Explain the reason there and keep unchecked values out of
the rest of the API.

Before weakening a type, inspect real callers and try a precise alternative.
A union can describe known alternatives, a protocol can name the operations a
caller must provide, and a type parameter can preserve the relationship between
an input and its result. Try both a supported call and a plausible misuse with
ty. Check what downstream callers infer, whether the error is understandable,
and whether existing valid calls still work. Never widen a type, cast a value,
or suppress a diagnostic solely to make the checker pass.

## Domain facts

- `pyproject.toml` runs `--doctest-docutils-modules` over
  `testpaths = ["src/libvcs", "tests", "docs", "README.md"]`. A `>>> `
  prompt anywhere under those paths is a collected, executing test; deleting
  the prompt deletes the test even if the surrounding prose survives.
- A test that shells out to `git`, `hg`, or `svn` skips automatically when
  that binary is not on `PATH` — see `src/libvcs/pytest_plugin.py`.
- libvcs is pre-1.0: a minor version bump may break the public API. See
  [Releasing](.github/CONTRIBUTING.md#releasing).

## References

- Changelog: [`CHANGES`](CHANGES)
- Docs: <https://libvcs.git-pull.com>
- Source: <https://github.com/vcs-python/libvcs>
- Downstream consumer: [vcspull](https://github.com/vcs-python/vcspull)
