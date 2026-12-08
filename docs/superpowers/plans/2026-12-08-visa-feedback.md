# Visa feedback Implementation Plan

> Use superpowers:executing-plans for integration, with independent file-scoped agents for finance, materials and lifecycle.

**Goal:** Repair nine Word-reported Visa problems in isolation and simulate staff operations.
**Architecture:** Preserve append-only evidence and existing finance authority. Share current Visa projections between overview and case detail. Separate parent-derived receivables from explicit staff creation of 590 cases.
**Tech Stack:** Python, SQLite, existing HTTP handlers and vanilla JS.
**Spec:** User-approved nine-row proposal in this chat, confirmed 2026-12-08; original Word screenshots retained in ../evidence/source.

## Global Constraints
- Work only on fix/visa-feedback-20261208 in this checkout; no production writes, deployment, restart, commits or pushes.
- Isolated database, attachment storage, config and ports. No installed dependencies or schema changes without further authorization.
- Keep original financial fees, invoices, payments and immutable evidence. New 590 drafts require explicit staff confirmation; A$900 pricing and dedup remain effective.

## Review Focus
- A cycle retained event may point to a Guardian case; never overwrite it or mistake it for a Student decision.
- Conditional materials with files must remain visible; required materials cannot disappear.
- Cross-case preview, edits and deletion must fail, including Visa-only cases.
- Replaying intake, staff creation, result confirmation or deletion cannot duplicate fees/decisions/audits.
- Sync controls can disappear visually while safe background refresh and unsaved-edit protection remain.

### Task 1: Case outcome and overview
- [x] Reproduce named-case source mismatch using task-only snapshots/fixtures.
- [x] Add failing tests for Guardian-retained cycle, equivalent replay, different student decision conflict and overview expiry projection.
- [x] Fix visa_documents_candidate.py, visa_business_state.py and visa_workspace_candidate.py narrowly; preserve canonical immutable history.
- [x] Merge overview type/Subclass; retain distinct progress/result labels in app.py, update semantic tests.
- [x] Test relevant workflow, projection and dashboard suites.

### Task 2: Guardian creation and fees
- [x] Agent adds failing fee-preservation/no-auto-case/replay tests.
- [x] Separate intake receivable from explicit case creation in revenue/parent_guardian_intake.py and bounded revenue interfaces.
- [x] Integrate staff confirmation UI/action and exact fee reuse in student case creation.
- [x] Verify A$900, no payments, no duplicate, deferred-transfer and historical intake compatibility.

### Task 3: Material controls and classification
- [x] Agent adds conditional selection visibility/count/persistence, blue upload action and Visa-only control tests.
- [x] Add backend preview/edit endpoints with ownership validation and position restoration.
- [x] Add Lease/Leasing/Salary keyword cases in existing filename classifier and tests.
- [x] Verify actual upload, confirmation and byte-identical readback with original reported files when available.

### Task 4: Case lifecycle
- [x] Agent implements tested audited soft deletion preserving finance/evidence.
- [x] Integrate authorized CSRF-protected route, confirmation form and archived-case exclusion.
- [x] Hide Visa synchronization buttons without disabling synchronization.

### Task 5: Combined acceptance
- [x] Run relevant Python/JS suites in task-owned temp storage.
- [x] Start real handlers in OS-confined task runtime on checked free ports.
- [x] Simulate login, search, confirmation/replay, material preview/edit/upload, conditional selection and draft deletion.
- [x] Review combined diff, save evidence and limitations; retain branch and worktree for user acceptance.
