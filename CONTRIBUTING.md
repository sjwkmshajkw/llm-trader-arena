# Contributing

Thanks for helping make the exam fairer, stricter or easier to run.
This guide covers setup, the checks a change must pass, and the
project rules that are not negotiable.

## Development setup

- Python 3.10 or newer. The arena uses the standard library only --
  no packages to install, no build step.
- Clone the repository and run everything from its root.

```bash
# QA suite against the bundled synthetic sample data
python3 tests/qa_arena.py

# Talk to the simulator directly
printf '%s\n' \
  '{"action":"advance","bars":100}' \
  '{"action":"scan","top_n":5}' \
  '{"action":"exit"}' \
  | python3 arena/simulator.py --session-dir sessions/demo \
      --trader-id demo --market-dir sample_data
```

For driver work you need either an OpenAI-compatible endpoint
(`LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`, or a local `keys.env`
-- see `examples/keys.env.example`) or the `file-agent` backend,
which needs no key: set `"provider": "file-agent"` in the trader
config and answer `pending_decision.json` with `decision.json` in
the session directory.

## Before you open a pull request

1. **Run the QA suite.** `python3 tests/qa_arena.py` must pass in
   full (63 checks at the time of writing). If your change adds
   behavior, add checks for it -- especially for anything touching
   fills, risk rules, plans, checkpoint/resume or timestamps.
2. **Compile everything.** `python3 -m py_compile arena/*.py
   tests/*.py sample_data/*.py` must be clean.
3. **Try the demo.** The recorded run in `examples/demo_run.md`
   should still reproduce. If your change alters its outputs on
   purpose, update the demo in the same pull request and say why.
4. **Update the docs you touched.** Behavior changes belong in
   `docs/` (architecture, decision contract, methodology, risk
   model) and, for user-visible changes, in `CHANGELOG.md` under an
   Unreleased heading.

## Code style

- Standard library only. A new dependency needs a very good reason
  and a discussion first; the zero-install property is a feature.
- Match the surrounding style: plain functions and classes, explicit
  names, comments that explain *why* (especially fairness and risk
  reasoning), not what the next line does.
- Keep the simulator/driver boundary clean. The driver must learn
  about the market only through simulator actions; the simulator
  must not know anything about prompts or providers.
- Reject codes are an API. New validation gets a stable,
  machine-readable code, a ledger record, and a row in
  `docs/DECISION_CONTRACT.md`. Do not rename existing codes.
- Timestamps are load-bearing. Never re-stamp a decision, never let
  a fill claim a time before its bar, and keep `decision_time`,
  `action_time` and `fill_time` distinct.

## Project rules (non-negotiable)

These protect the exam's fairness and the repository's safety. A
change that breaks one will be asked to rework, however good the
rest is.

- **Completed bars only.** No feature, scan, view or fill may use a
  bar that has not completed at decision time. If a change needs
  intrabar data, it needs a design discussion first.
- **Risk rules in code.** Anything described as a limit must be
  enforced by the simulator and covered by a QA check. Prompt text
  is documentation, not enforcement.
- **No secrets, ever.** Never commit API keys, tokens, passwords or
  a real `keys.env`. Examples use placeholders
  (`your-key-here`, `api.example.com`). If you think a secret was
  committed, say so immediately so it can be rotated -- do not just
  delete it in a follow-up commit.
- **No real market data in the repository.** Sample data is
  synthetic and labeled as such. Bring-your-own-data support means
  documenting the format, not committing vendor files, account
  exports or personal trading records.
- **No performance claims.** Do not add user counts, returns,
  rankings or adoption claims to docs or examples. Synthetic-data
  results must be labeled synthetic wherever they appear.
- **Honest failure.** LLM or data failures must not silently advance
  time, skip decisions or fabricate fills. Fail loudly, record what
  happened, and stop for review where the current code does.

## Suggesting larger changes

New scanner categories, backends, risk rules and data adapters all
have documented extension points in `docs/ARCHITECTURE.md`. For
anything that changes fill semantics, the decision contract or
scoring, open an issue first describing the fairness implications:
what information becomes available to whom, at what time, and how
existing results would change. Changes that make the exam stricter
or more auditable are especially welcome.

## License

By contributing, you agree that your contributions are licensed
under the MIT License that covers the project (see `LICENSE`).
