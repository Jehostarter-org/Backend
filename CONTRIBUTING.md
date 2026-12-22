# Contributing to the Jehostarter Backend (Django API)

Read this before opening an issue or pull request.

## Branches

| Branch | Purpose | Who merges into it |
|---|---|---|
| `main` | **Production.** What is deployed. | Release PRs from `develop`, and urgent `hotfix/*` PRs only |
| `develop` | **Development.** Where finished work collects and is tested together. Default branch. | Every normal PR |
| `feat/*`, `fix/*`, `docs/*`, `chore/*`, `refactor/*`, `test/*` | One change each | — |
| `hotfix/*` | Urgent production fix, branched from `main` | — |

Rules:

- Branch from `develop` (hotfixes: from `main`).
- Use a short, descriptive branch name, for example `feat/gold-upgrade-page` or `fix/chaperone-country`.
- Open every normal PR against `develop`. Never commit straight to `develop` or `main`.
- Do not rewrite published history or force-push to `develop` or `main`.

## Release to production

1. When `develop` has been tested and is ready, open a PR **from `develop` into `main`**, titled `release: <short summary>`.
2. List what is going out in the description (the merged PRs since the last release).
3. CI must pass and the PR needs an approval.
4. Merge it with a merge commit. Production deploys from `main`.

## Hotfixes

1. Branch `hotfix/<name>` from `main`.
2. Open the PR into `main`. After it merges, open a second PR (or merge) from `main` into `develop` so the fix isn't lost.

## Planned: staging environment

Not set up yet. The plan is for `develop` to auto-deploy to a separate staging app in Dokploy, with its own database and Stripe test keys, so every merged PR can be checked online before a release. Until then, test `develop` locally.

## Commits

Commits are checked on your machine (a Git hook) and again in CI. They must:

- Use the conventional commit format, in the imperative mood: `feat:`, `fix:`, `docs:`, `chore:`, `refactor:`, `test:`, `perf:`, `ci:`, `build:`, `revert:`, `style:`.
- Have a first line of **at least 75 and at most 100 characters**.
- **End with the related GitHub issue number**, for example `#12`. Open an issue first if there isn't one.

Examples:

- `feat: let gold members browse and book services in their destination country #14`
- `fix: send the user's own country when booking a chaperone instead of always NG #15`
- `docs: explain the develop and main branches and how a release reaches production #16`

Merge commits (`Merge ...`) are exempt.

### One-time setup after cloning

This repository is Python, but the commit check uses Node.js (20+). From the repository root:

```bash
npm install
```

This installs the Git hook that checks every commit message.

## Pull requests

1. Open or pick a GitHub issue.
2. Create a branch from `develop`.
3. Keep the PR small enough to review.
4. Fill in the pull request template and link the issue (`Closes #12`).
5. Add or update tests for the behaviour you changed.
6. Make sure CI passes: commit messages, branch rules, Django tests and the `tests/` pytest suite.

A PR is ready for review when:

- It does what the linked issue describes
- Authorization and validation are handled on the server where relevant
- Loading, empty, and error states exist for user-facing work
- No secrets, keys, or personal data are included
- The description explains what changed and how it was tested

Draft PRs are welcome for early feedback.

## Reporting bugs and proposing features

Use the issue templates. Remove secrets, tokens, and personal data from logs and screenshots.

## Security

Report vulnerabilities privately through GitHub's security advisories (Security tab → Report a vulnerability), not in a public issue.
