---
name: stimmas
description: Draft and generate validated experimental stimuli for research, including review-first and explicitly delegated auto research. Use when the user asks for paired or multi-condition stimuli, validation, scoring, or research CSVs.
---

# StimMAS

Translate the user's research request into a StimMAS study. Populate the experimental design, fields and conditions, examples, cross-item uniqueness rules, pass/fail criteria, scoring scales and requested item count. Use user-provided examples when available. If the design calls for examples and the user supplied none, draft clearly labeled examples for review or record that they were inferred in auto research. Keep mandatory requirements in the validator, because scoring only rates materials that already passed. Choose `codex` in Codex unless the user selects another available assistant.

The version 1 study object contains `version: 1`, `design`, positive integer `items`, ordered stimulus `fields`, `validator` mapping names to criterion descriptions, and `scorer` mapping names to objects with `description`, integer `minimum` and integer `maximum`. It can include `examples` with all stimulus fields, `unique_elements` listing named fields, and `individual_validation` or `individual_scoring` as booleans.

## Review before generation

This is the default for a new study. Call `preview_study`, show the researcher the design, example items, mandatory criteria, ratings, count and substantive assumptions, and ask whether to generate. Wait for their answer. If they edit the proposal, call `preview_study` again with the updated study. After they approve the displayed version, call `start_batch` with the exact validated `study`, `run_mode="reviewed"` and its `preview_id`. Use `limit` when they ask for a pilot of the reviewed design.

## Auto research

Use this when the user explicitly asks for autonomous research or delegates stimulus design and generation without intermediate review. Fill routine gaps, record the assumptions in the study, and call `preview_study` to check the configuration. Start with `run_mode="auto_research"`. Continue checking `batch_status` until the run has finished or failed. Reuse the batch ID after a delayed status query. Keep the user's required conditions, criteria and item count across the run. If StimMAS returns a partial batch or missing ratings, report the exact counts and reason. Preserve the original constraints when addressing a recoverable failure. Ask only when essential study information or platform authorization prevents further progress.

In both modes, report how many items were requested, completed, validated and fully scored. Return the study, materials CSV and detailed CSV links. Use `cancel_batch` if asked to stop. Report borderline or missing scores and any manual inclusion decisions separately from the automated Validator results.
