# Contributing

Thanks for considering a contribution. This project is maintained as
time allows; issue responses may not be fast. PRs that include tests
and a clear explanation of intent are the path that moves fastest.

## Issues

Issues are welcome for bug reports, reproducible regressions, or
proposals for substantive changes. For setup or usage questions,
check `QUICK_START.md`, `README.md`, and `RUNBOOK.md` first; those
are the three docs the maintainer would point you at anyway.

For bug reports, please include:

- Python version and OS
- The exact command you ran
- The full traceback or error output
- What you expected instead

## Pull requests

Before submitting:

1. Install dev dependencies: `pip install -r requirements.txt -r requirements-dev.txt`
2. Run the full suite: `pytest`. All tests must pass.
3. If you added or changed behaviour in a pure-data function (parsing,
   transformation, branching, aggregation), add a unit test in `tests/`
   that uses `tmp_path` and synthetic fixtures. No network in tests.
4. If you touched the CLI argparse wiring, add a smoke test that drives
   the script via `subprocess.run` so the wiring itself is exercised,
   not only the internal functions. The existing `tests/test_chatgpt_search.py`
   is a small reference.
5. Update `CHANGELOG.md` under the `[Unreleased]` section.

## Code style

The codebase aims for a senior-developer-proud bar. Concretely:

- Public functions carry a docstring that explains intent and edge
  cases, not signature restatement.
- Comments explain WHY a non-obvious choice was made, not WHAT the
  next line does. Well-named identifiers handle the WHAT.
- Data shapes use `TypedDict`, `dataclass`, or `NamedTuple`. Avoid bare
  dicts with implicit keys for anything that crosses a function
  boundary.
- Network calls have retry with backoff.
- Magic numbers live in named constants.

## Punctuation

Single dashes only. No em-dashes ("--" or the Unicode em-dash). No
double-dashes in prose. CLI flag forms (`--no-bridge`, etc.) are
unaffected.

## Scope

Out of scope for this repo:

- Anything that requires a server, a SaaS, or a shared service. This
  is a single-operator tool by design.
- Features that depend on OpenAI-internal APIs beyond what the existing
  exporter already calls. The surface is already too dependent on
  `backend-api` shapes; expanding it makes the tool more fragile.
- Browser automation as a default path. The cookie bridge is small,
  optional, and auditable; full browser-driver setups are a different
  project's problem.

In scope:

- Bug fixes against the documented behaviour
- Documentation improvements
- Test coverage for areas the suite does not yet exercise
- Compatibility with newer Python or `curl_cffi` versions
