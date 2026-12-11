# Changelog

User-facing changes to slimemold. While it is on `0.x`, a minor release may break things.

`curtains` writes each release's section from its commit messages when the release is cut.
Don't edit this file by hand or add an `Unreleased` section; `curtains` refuses to release while
one is present.

## 0.2.0 - 2026-12-10

### Features

- Add deploy watchdog and kill switch
- Add caller-only steward self-exit

### Fixes

- Reduce CI dependence on macOS runners (#5)

## 0.1.0 - 2026-12-06

### Features

- Sync agent definitions to bellhop
- Schedule agent launches and restarts

### Fixes

- Reconcile scheduled restarts safely
