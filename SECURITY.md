# Security policy

tidy-context (the `fhc` launcher) is an unofficial project and is not affiliated with or endorsed by Anthropic or
Microsoft.

## Reporting a vulnerability

Please report it privately, not in a public issue or pull request. On this repository's **Security** tab, choose
**Report a vulnerability** (GitHub private vulnerability reporting). That opens a private advisory that only you and
the maintainers can see.

Include what you found, how to reproduce it, and which version or commit you tested. Please do not include secrets
or personal data in the report.

## Scope

In scope: this repository's own code.

- `fhc`, the launcher script
- the local proxy and hooks in `hooks/`
- the helper scripts in `tools/` (including `fhc-update`, `fhc-undo`, `fhc-history`, `fhc-sub` and `check-private.py`)
- the `fhc-delegate` skill in `skills/`
- the GitHub workflow in `.github/`

Out of scope: Claude Code itself, Microsoft's FreeHand, and other upstream or third-party software (report those to
their own maintainers), and problems that need an attacker who already has your user account on your machine.

## Supported versions

Only the latest commit on `main` is supported. There are no separate release branches.
