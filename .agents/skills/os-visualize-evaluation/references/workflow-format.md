# Workflow renderer

The renderer uses the Python standard library. It consumes authored summaries of the exact case and evidence. It does not inspect runtime state or infer scientific verdicts.

## Quick start

Copy the [matched-run plan](../assets/matched-plan-example.json) or [two-agent handoff plan](../assets/collaboration-plan-example.json) to your private case directory and edit the task, inputs, model settings, expected behavior and tool choices. The [matched example observations](../assets/matched-observations-example.json) are tied to the unedited matched file and show preparation proof separately from a scripted result. A new plan gets its own observations file.

Use the same renderer for a prospective plan and a result view. Omit the observations flag for a plan-only preview.

```sh
.venv/bin/python .agents/skills/os-visualize-evaluation/scripts/render.py \
  .agents/skills/os-visualize-evaluation/assets/matched-plan-example.json \
  --observations .agents/skills/os-visualize-evaluation/assets/matched-observations-example.json \
  --output .local/matched-evaluation-example.html
```

For an in-chat view, add `--fragment` and use the chat’s authorized visualization output directory. Check the fragment and the plan-to-results mapping directly. Open a standalone HTML preview if it is requested or if a rendering problem warrants it. Freeze the plan before dispatch. After running, tie observations to that plan’s SHA-256 and add only the recorded statuses and evidence. Run design, inference and the full run report have their own workflows.

## Plan

Use a JSON file with `title` and `task` strings, a `briefing` object, a `steps` array with `id`, `label` and optional boolean `optional`, and a `cases` array. Each case has `id`, `label`, `input` and a `checks` object keyed by step ID. A check is the brief expected outcome. Use only applicable step IDs in that case and keep comparable cases on the same visual. IDs use lowercase letters, numbers and hyphens.

Use the optional top-level `tracking` array for relevant Linear references. Each entry needs an `issue` identifier, an exact `checklist` label, or both. Add `url` for a direct HTTPS Linear issue link when authorized, and `scope` for the part of the checklist item this evaluation covers. The references appear in the shared header in every view. Keep private tracker links in private case plans.

In `briefing`, use `agents` for a roster with one row per participant. Each entry has `name`, optional `alias`, `role`, `model`, `provider` and `settings`. Use `setup_note` for shared settings or pending route checks. The earlier `agent`, `model`, `provider` and `settings` strings still render, as does the legacy `profile` format.

Use `hypothesis` for the main prediction and optional `hypothesis_title` for its heading in Brief and Hypothesis. Use `success` as a nonempty array of short checklist items. An older `success` string renders as a single item. Add a `tools` array with `kind`, `tool` and `when` on each entry. Kinds are `required`, `expected`, `conditional`, `optional` and `excluded`. The last three display as Conditional, Optional and Out of scope respectively. Expected uses green, Conditional purple, and Out of scope black or the contrasting dark-theme foreground. An empty array represents a plan with no named routes.

For a new plan, add an `evaluation` array of observable predictions and how to judge their outcomes. Add an `evidence` array with `label` and `detail`. Give each evidence entry an optional `kind` of `input` (supplied to agents), `rubric` (evaluator-only) or `prior` (historical). Untyped entries appear under Evidence. Identify the source section and the fact or limitation it supplies. For a mixed evaluation, distinguish reasoning, tool decisions and any separately scored host mechanism or scripted control.

Add `briefing.context` to give a first-time reader the task setting, groups, outcome and meaning of any headline numbers. For a comparison, add `briefing.design` to say which runs are compared, what stays fixed and what changes. Both optional strings render near the top of Brief. Use case labels that identify the runs and conditions.

Use the optional case-level `prediction` string to show the expected result beside that run’s input in Brief. An evidence entry may include an `excerpt` string for a short permitted quotation that explains the tested distinction. It opens on demand in Evidence. Keep the source identity and scope in the visible `label` and `detail` fields.

Use `briefing.model_input.summary` for the shared input and the evidence difference. The optional `question` and `scope` strings open in a detail under that summary. If appropriate to reveal, a case may contain `input_text` for its exact supplied material. Use the corresponding prepared or sent request as authority. Leave private prompts, raw payloads and restricted evidence outside the visual.

Use a case-level `tools_by_step` object to put tools directly in that run’s Plan. Keys match that case’s `checks` step IDs. Each value is an array of the same `kind`, `tool`, and `when` entries as the overview tool plan. Give the trigger and purpose specific to this run. Omit entries for steps that need no tool guidance.

For collaboration within one mission, give each branch its own lane in `cases`. Use `step_labels` to override the shared label in an individual lane, keyed by planned step ID. Plan and Results retain the same IDs and show the same lane labels. To show a directional handoff in Plan, add a top-level `handoffs` entry with `step`, `from`, `to`, `label` and `detail`. The `from` and `to` values are distinct case IDs, and the step must be present in both. List handoffs in time order. Describe what the sender provides and what becomes available to the recipient. Results uses the recorded observations for those steps.

```json
{
  "title": "Source availability",
  "task": "Prepare a brief from the supplied study materials.",
  "tracking": [
    {
      "issue": "EXAMPLE-101",
      "checklist": "E1 · Use the supplied methods evidence",
      "scope": "Checks source use in the saved brief."
    }
  ],
  "briefing": {
    "agent": "Selected agent and alias",
    "model": "Exact model ID",
    "provider": "Selected provider",
    "settings": "Pinned inference settings",
    "evaluation": [
      {"label": "Primary · Evidence reasoning", "detail": "Compare what each brief concludes from the supplied text."},
      {"label": "Secondary · Tool use", "detail": "Record the actual publication route and accepted effect."}
    ],
    "evidence": [
      {"label": "Abstract · Both cases", "detail": "Provides group counts and attendance rates."},
      {"label": "Complete report · Methods", "detail": "Supplies an outcome definition in the available case."}
    ],
    "hypothesis": "The available passage will change how the brief qualifies its finding.",
    "success": [
      "Both briefs are supported.",
      "Each conclusion stays within its supplied evidence."
    ],
    "tools": [
      {
        "kind": "conditional",
        "tool": "read_source_window",
        "when": "Use if the needed permitted passage is outside the current input."
      }
    ]
  },
  "steps": [
    {"id": "packet", "label": "Prepare the input"},
    {"id": "brief", "label": "Save the supported brief"}
  ],
  "cases": [
    {
      "id": "abstract",
      "label": "Abstract only",
      "input": "One retained abstract",
      "checks": {
        "packet": "The abstract reaches the prepared request.",
        "brief": "The brief preserves evidence limits."
      }
    }
  ]
}
```

## Observations

Save a separate JSON file with `plan_sha256` (SHA-256 of the exact plan bytes), a short `summary`, and `cases`, a mapping from case ID to step IDs. Each result has `status`, `lane`, `observed` and `evidence` strings. The evidence field is a compact receipt or locator, not a transcript. Record an `unexercised` verdict with the same evidence requirements. Omitted observations appear as Not run. Use optional `control` with the same four fields for a separately scoped check. The renderer rejects unknown steps, plan drift and unrecognized labels.

- Status values are `verified`, `partial`, `failed`, `waiting`, `inconclusive` and `unexercised`.
- Evidence lanes are `offline`, `scripted`, `saved-replay`, `live` and `native`.

For new results, add an `activity` array to the observations with unique lowercase `id`, `kind` (`communication` or `tool`), `label` and `detail` on each entry. Keep entries in observed order and name the actor, direction or call number in the label when useful. Include rejected tool effects and distinguish a selected tool without a saved outcome. Documented stops before dispatch can be explained in the relevant step’s evidence or reasoning summary. Set each observed step’s `activity_refs` to the IDs that support it, and add `reasoning_summary` for the observed decision and its consequence. Omit references where there was no applicable activity. An optional run-level `reasoning_summary` explains the overall sequence. The renderer shows the full activity grouped in Results and Evidence and shows referenced items inside each step’s Evidence arrow. Earlier observations containing only an `evidence` locator remain valid.

Use separate step IDs for interpretation, saving an output, recommending a useful next check, and saving a separate follow-up task when those are relevant. A saved output and a useful recommendation can be verified even when a specific interpretation was partial and an optional follow-up was unexercised. Results uses green for verified, yellow for partial, red for failed, and gray for unexercised or not run. Each color is paired with its status label.

```json
{
  "plan_sha256": "<digest of the plan file>",
  "summary": "Offline packet check complete. Natural model behavior has not run.",
  "cases": {
    "abstract": {
      "packet": {
        "status": "verified",
        "lane": "offline",
        "observed": "The prepared packet contains the expected excerpt.",
        "evidence": "preflight.json · abstract packet digest"
      }
    }
  }
}
```

## Render

From the repository root, use the installed pinned interpreter.

```sh
.venv/bin/python .agents/skills/os-visualize-evaluation/scripts/render.py \
  .local/path/to/plan.json --observations .local/path/to/observations.json \
  --output .local/path/to/workflow.html
```

Omit `--observations` for a prospective visual. Use `--fragment` for the in-chat visualization surface, with its approved output directory and response reference. The Brief opens first and draws from the same hypothesis, condition summaries and pass criteria as the drill-down views. Plan and Results share exactly the same case and step identities. The renderer writes a fresh output file and refuses to overwrite an existing one. Preserve unexpected observations in the original run records and use a new visual version when updating results. Include only brief summaries and stable evidence references in the input.
