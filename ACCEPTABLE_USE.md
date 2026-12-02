# Acceptable Use Policy

This policy is part of the ProteinRouter Personal Use License and of any team
or commercial license granted for ProteinRouter. By using the software you
agree to these rules.

These rules are not a substitute for law, institutional oversight, export
controls, or professional ethics. Those still apply to your work.

## Permitted framing

ProteinRouter is software infrastructure for computational structural-biology
workflows: validating specs, routing jobs, recording provenance, and serving a
local dashboard. Bundled examples use ordinary public benchmark structures
such as human serum albumin and ubiquitin.

## Prohibited uses

You must not use ProteinRouter to plan, enable, or carry out work that is
illegal under applicable law, or other restricted activities that require
institutional or legal clearance you do not have. You also must not:

- Bypass, disable, degrade, or evade screening, approval holds, catalog gates,
  or similar safety controls in or around the software.
- Split, obfuscate, or fragment requests in order to evade those controls.
- Use the software to help anyone else do any of the above.

Ordinary benign research, therapeutics, diagnostics, and protective work remain
allowed when they comply with law and institutional oversight.

## Screening and governance hooks

Where the catalog exposes gates such as `biosecurity_screen_configured`,
approval holds (`requires_approval`), or a configured `FLOW_SCREENING_URL`,
treat those controls as required for any export-style or high-consequence
workflow that depends on them.

## Reporting

If you become aware that the software is being used for a prohibited purpose,
stop that use and notify the copyright holder through the project's security
contact in `SECURITY.md`.
