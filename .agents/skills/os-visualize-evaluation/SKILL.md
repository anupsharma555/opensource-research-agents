---
name: os-visualize-evaluation
description: Create a visual Plan and Results view for one or more OSRA research evaluations. Use for a run workflow, matched-condition diagram, or evidence-backed step review separate from report.md.
metadata:
  version: 0.7.0
---

# Visualize an OSRA evaluation

Publish a compact, interactive workflow with the same steps in Plan and Results. This is a read-only Codex development aid for evaluating the task. The full run narrative stays in `report.md`.

## Quick setup

Copy the [matched-run example](assets/matched-plan-example.json) or the [two-agent handoff example](assets/collaboration-plan-example.json) into the private case directory. Fill the shared request, model settings, lane inputs, hypothesis, expected calls and pass criteria. Keep the example’s step IDs when they fit. For an existing run, start from its saved plan and receipt.

Render the prospective view with one command. After the run, attach observations keyed to the same case and step IDs and render a new view. See the [quick-start commands and worked observations](references/workflow-format.md#quick-start).

Keep starter files, renderer commands and setup instructions in the skill and its reference. The visual is for understanding the evaluation and its evidence.

## Prepare the plan

Use the existing case plan or apply [os-eval-testing](../os-eval-testing/SKILL.md) for test design. Choose the shortest ordered sequence that explains what must happen for the user task to succeed. For matched runs, show the shared task and frozen model/provider settings once. Give each condition its own lane and align comparable steps. Put genuinely distinct workflows in separate visuals.

When the evaluation is tied to Linear, show the issue ID and the exact checklist label when available. Use the current issue as the source for checklist wording. When the run addresses only part of a criterion, name the behavior covered so the visual does not imply that the full checklist item or issue passed. Keep the reference visible regardless of which view is selected.

Open on a selectable Brief view with the task, the planned difference between conditions and how success will be judged. Keep Agent & model, Hypothesis, Evidence, Pass criteria, Tools, Plan and Results selectable in that same visual when they have content. Name the actual agent or roster, exact model ID, provider and relevant pinned settings. Name the test type and what it measures. For a mixed evaluation, state which behavior is primary, which tool selection or host effect is observed separately, and whether a control is scripted, replayed or live. Give the exact source or source section for any detail driving the hypothesis. State what the agent receives in each condition, what the other condition lacks and why the difference matters. Distinguish facts in supplied evidence from runtime policies, model settings or skill guidance. Include mandatory outcomes across conditions and what an optional capability contributes. A completed task or saved report alone does not establish a scientific or behavioral pass.

Give each participant its own Agent & model row with its role, model ID, provider and settings. Use OpenRouter as the current default for new OSRA tests. Label unverified bindings or settings as planned or pending and show what blocks readiness. For saved runs use the recorded provider and settings.

Write the Brief for a reader opening the test for the first time. Explain the real-world or fictional task, the groups and outcome, and what each important number measures. For a comparison, say it is a comparison, label the runs, name what is held fixed, and identify the difference being tested. Explain why that difference should change the outcome or its interpretation. Put the essential context in Brief so it is readable without visiting Hypothesis or Evidence.

Keep shared context short. For each run show what it receives and the expected behavior in one or two sentences. Put exact supporting excerpts behind an expandable Evidence detail when useful and authorized. The reader should be able to explain what changes and what counts as a pass from Brief alone.

Align corresponding headings and steps when matched runs appear side by side. Give a tool name and its trigger separate lines so the reader can scan the plan. Preserve the matched order when the runs stack on narrow screens.

For branches in one mission, name the distinct tasks and show which start together. Use lane-specific action titles at the same checkpoint when the actions differ. Show the request and reply as directional handoffs in Plan with the sender, recipient and message. Identify what happens during the wait, what the host accepts, what reaches the resumed agent and which supported action would show use.

Distinguish reader background from the model input. Identify the shared worker request, scope, source material and any other input that affects the comparison. Mark which input changes by run. Verify against the prepared or sent packet. Show exact task text and source inputs on demand when authorized for display. Keep evaluator-only criteria and host instructions summarized separately.

Group Evidence by what the agents receive, what the evaluator checks, and what earlier runs showed when those groups apply. Use a short, descriptive hypothesis title. State what should happen under the given conditions, then list observable predictions and how to judge a miss or an unexercised condition.

Show pass criteria as a short checklist. Include shared criteria once and label criteria specific to a run. Keep separately scored optional behaviors outside the overall pass requirements.

Phrase a tool-use hypothesis as a predicted action and observable effect under the supplied conditions. Put what to capture or inspect in the review procedure. When multiple tool paths can satisfy the task, mark the anticipated route as expected and score the relevant effect.

Show expected, conditional and optional calls beside the relevant step in each run’s Plan. Use Tools for shared routes and boundaries. Use exact callable tool or skill names when known and the condition that justifies each. Mark a route **Required** only when the evaluated behavior specifically requires that route. Verify attached or deferred availability in the pinned runtime before promising a route. For a natural-choice evaluation, the visual can show expected calls while the worker receives only the task and normal runtime guidance. In Results, score the actual action and its consequence against the same predeclared pass criteria.

Use green for **Expected**, purple for **Conditional**, and black or its dark-theme foreground equivalent for **Out of scope**. Keep the text labels visible in Tools and Plan. Results uses its own evidence status labels and colors.

Use stable case/step IDs. Give each step a short reader-facing label and a concrete criterion. Mark a step optional when the user task allows skipping it. Show reader, skill and publication choices as possible paths unless the task specifically requires one. Keep hypotheses, staging details, rubrics and any future evidence out of worker inputs. A visual linked in chat is evaluator material, separate from the agent task.

## Record results

Use the same frozen plan with an observations file. Follow [os-qualify-run](../os-qualify-run/SKILL.md) for source, collaboration and execution evidence. Match each observed action to the intended case and step. State what happened, what it established, and the shortest exact receipt/locator that supports it. Record actual tool or skill choices where they explain progress. Mark an alternative effective action as success if it satisfies the criterion.

Put evidence in both the grouped run view and inside each observed step’s **Evidence** arrow. Keep the full sequence of tool calls and peer exchanges in the grouped view. Within each step, surface its relevant communication, a short summary of the observed decision, and the tools and saved outcomes that explain its status. Use the same activity entries in both views. When a step had no peer exchange or tool call, leave that group out. Open representative step arrows before publishing to confirm the evidence is inside the row.

Give separately observable outcomes their own rows. A brief can save successfully while its interpretation covers only part of the evidence. Report important numbers with their groups or units. Credit a useful recommendation in the output separately from saving an optional follow-up task. A recommendation can be verified from the brief. A saved follow-up needs its own durable record in the expected state.

- **Verified (green)** needs the required proof for that step. Prepared input can verify preparation. A model-use claim needs the sent input, observed use and relevant accepted effect or answer.
- **Partial (yellow)** means the step did useful work and missed a stated detail. Name what it got right and the exact gap. **Failed (red)** means evidence establishes that the required outcome did not occur or was contradicted. Use **Waiting** or **Inconclusive** when the evidence requires it.
- **Unexercised (gray)** means a valid path did not call for the optional or untriggered behavior. **Not run (gray)** means there is no observation for the step. Show the status in text as well as color, and keep the overall case verdict separate from individual rows.
- Label each observed proof as offline, scripted, saved replay, live, or native. Put fixture or mechanical controls next to the relevant workflow as separate observations. Never apply a control's outcome to an unrun natural model step.
- Show reasoning as the observed decision and its evidence. Hypothesized decisions belong in Plan. Provider-returned material can explain a diagnostic when it is available and appropriate. Keep private reasoning, prompts, credentials and full sources out of the visual.

The [renderer instructions](references/workflow-format.md) own the plan and observation format. For an in-chat visual, render directly to the authorized inline surface and validate the source, plan and observations. Use a standalone file or open a separate browser preview when the user requests it or a concrete display or interaction problem needs investigation. Link the full run report separately when it exists. Viewing or regenerating a visual does not authorize dispatch or tracker writes.
