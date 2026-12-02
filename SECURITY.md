# Security policy

## Supported versions

Security fixes are considered for the latest commit on the default branch of
this repository.

## Reporting a vulnerability

Please report security issues privately.

1. Prefer GitHub's private vulnerability reporting for this repository, if enabled.
2. Otherwise open a security-flagged private channel with the copyright holder via the profile attached to the repository.
3. Include reproduction steps, impact, and whether any secret or personal data is involved.

Do not file a public issue for active credential leaks, auth bypasses, or
remote code execution until a fix is available or the maintainer asks you to.

## What counts as in-scope

- Authentication and token handling for the HTTP API, dashboard, and MCP surface
- Path traversal or unauthorized read/write against the run store
- Cross-user access to runs, decisions, artifacts, or admin delete
- Secret leakage through logs, events, error messages, or skill output
- Bypass of approval holds or catalog screening gates

## What is usually out of scope

- Denial of service against a self-hosted instance you already control
- Missing rate limits on a local single-user deployment
- Issues that require a malicious operator with filesystem access to the host
- Vulnerabilities only in third-party provider APIs

## Operational expectations for operators

- Keep `FLOW_API_TOKEN` / `FLOW_API_TOKENS` private; rotate after any chat or log exposure.
- Do not commit `.env`, SSH keys, or provider credentials.
- Treat `hackdata/` and similar local archives as toxic: they stay gitignored and off remotes.
- Enable delete only deliberately (`FLOW_ALLOW_DELETE`, `FLOW_ADMINS`).
- Configure screening gates before any export-style or public-construct workflow.

## Acceptable use

Prohibited uses are defined in [ACCEPTABLE_USE.md](ACCEPTABLE_USE.md). Reports of
attempted gate bypass or credible prohibited-use facilitation are treated as
security reports.
