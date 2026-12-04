# Industry assistant acceptance

Reviewed December 4, 2026. FSI keeps Brahe Bank assistant. Public Sector uses DMV assistant. Healthcare, Manufacturing, Retail and Horizontal now have dedicated assistants. Cyber AI Foundry retains its existing catalog.

## Observed execution

`STUDIO_VERIFY_LIVE=1 npm run test:browser -- tests/industry-assistants.spec.ts --grep 'actual live'` passed against running development Studio. All five built-in scenarios ran for each of the five assistants: three cited service answers with confirmed local staff cases, an enforced AI Defense prompt-injection block, and a hosted Agent Control scope denial. All 25 runs reported Splunk Agent Observability SDK upload acknowledgements. Normal answers retained three hosted control execution IDs.

`npm run assistants:capture` explicitly exported those selected UI responses. Each package's `fixtures/emulated/capture.json` retains original run IDs, model usage, exact-source citations, inspection outcomes, control execution IDs, trace acknowledgements, confirmed receipts and source hashes. The five bundles total about 718 KiB. No container images or model weights are committed.

The same five playback flows passed in `npm run studio:preview` on a separate port with live demo APIs disabled. They cover all captured questions, both blocked outcomes, source review, confirmation, tab changes, refresh and run-ledger restoration. Five additional Settings checks verified resource disclosures without container mutations.

## Interface comparison

The shared conversation follows the documented DMV/GOV.UK Chat adaptation. The four domain briefs distinguish their NVIDIA or Red Hat workflow references from the interface reference. Built-in Codex browser review covered the rendered clinic, maintenance, shopping and employee-policy conversations, source/checklist hierarchy, response evidence and staff review.

Ten browser checks cover the cited answer, expanded source and control evidence, review, confirmation and receipt for each assistant at 1440 px and 390 px in both themes. Shared theme checks verify contrast, persistence and overflow. DMV recovery checks cover interrupted connections, cancellation, blocked turns and mode isolation. Screenshots remain in ignored `artifacts/explorer/assistant-reference-comparison/` and `artifacts/explorer/assistant-live-acceptance/` directories.

## Automated checks and packaging

The production build and 308 Node checks passed. Typecheck and lint passed. Python checks passed for the shared assistant engine (34), DMV (32) and shared model/run services (26). A broader browser regression passed 77 checks covering themes, existing FSI playback, Settings, stats, navigation and capacity planning, with four opt-in Live tests skipped in that regression run.

Final checks ran with unrelated local planner and vulnerability edits stashed. The committed implementation passed the production build, 308 Node checks, static checks and backend checks. The final assistant, DMV recovery and full theme suite passed 55 browser checks; six opt-in Live checks were skipped in that regression run. The separate configured Live acceptance above passed all 25 scenarios.

All five Compose definitions passed `docker compose config --quiet`. Each stack declares a 1 CPU / 1 GiB limit, an independent persistent data volume, scoped shared credentials and a package-owned health route. The per-demo 2 GiB disk figure is a planning allowance. Emulated requires only Studio.

Studio doctor confirmed Node 24, installed dependencies, package registration, sufficient free disk and Compose 2.30+. Docker's engine did not respond to bounded readiness checks. Image builds and container lifecycle execution remain unverified on this host. Observed Live acceptance used the source APIs through Studio's actual proxies and configured shared integrations.
