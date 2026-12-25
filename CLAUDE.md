# CLAUDE.md

Public repository of Mike's personal Home Assistant add-ons. Home Assistant installs them from this repository's URL.

## Rules

- This repository is public. Never commit personal details, domains, account names, transaction data, tokens, keys, or option values. Those belong in the private [Technology repository](https://github.com/tipton221/technology), which also holds the design notes (for Finance: `docs/finance-app.md`).
- Tests, examples, and fixtures use fictional data only: made-up merchants, card names, account names, masks, amounts, and addresses. Never copy values from Mike's real accounts, YNAB, Plaid, or screenshots, even in tests.
- Before every push, scan the changes against the denylist in the private Technology repository (`docs/ha-addons-privacy.md`). The `Privacy check` workflow runs the same scan on GitHub using the `PRIVATE_TERMS` secret. Pull request descriptions and commit messages are public too, so keep them free of personal details.
- Each add-on lives in its own folder with `config.yaml`, `Dockerfile`, and `README.md`, and is listed in the root `README.md`.
- Bump an add-on's `version` in `config.yaml` with every change, or Home Assistant will not offer the update. The exception is a Dependabot update: after it merges, `.github/workflows/bump-version.yml` raises the patch version automatically when a push changes `finance/Dockerfile` or `finance/requirements.txt` without changing `config.yaml`.
- Dependabot (`.github/dependabot.yml`) checks the Docker images and Python packages daily, waiting 3 days after a release before proposing it, and GitHub Actions weekly. Python minor and major upgrades are ignored and done by hand. `.github/workflows/test.yml` runs the tests and an image build on every pull request. `.github/workflows/dependabot-merge.yml` merges Dependabot's image and package updates once `test` and `scan` pass, then starts the version bump (Mike asked for this on 2026-11-20); GitHub Actions updates are left for a merge by hand.
- Pin dependency and base image versions.
- Changes go through a `claude/*` branch and a pull request. Merge it yourself once the `test` and `scan` checks pass (Mike asked for this on 2026-11-19); fix any failure first, and never merge with a failing or missing check.

## Dates and times

- Mike is in Seattle. Every date or time he gives is Pacific time. The session clock runs in UTC; check `TZ=America/Los_Angeles date` before writing a date.

## Finance add-on

- Tests: `python -m pytest finance/tests` (needs the packages in `finance/requirements.txt` plus pytest).
- Local run: see `finance/README.md`.

## Past errors

Before changing the finance add-on, read the lessons from past audits. They are in the private `finance-apple` repository (`audits/README.md`), because this one is public. When a change fixes an open item there, mark it fixed there, and don't describe the finding here.
