# Moved: Boundroom workflow

repo-automation was renamed Boundroom in 0.3.0. This workflow is now [`docs/workflows/boundroom.md`](boundroom.md). [SPEC-005](https://github.com/raelldottin/boundroom/blob/main/docs/architecture/boundroom-rename.md) explains the rename. The old variable names it kept were removed in v0.7.0.

This file stays, and the sync keeps delivering it, so a consumer that synced before the rename doesn't keep an outdated copy of the workflow. Removing it is a later, separate decision.
