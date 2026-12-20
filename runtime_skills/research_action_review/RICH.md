# Research action review

Use this optional guide when several research actions may be needed and new observations could change the route. It adapts the useful part of the ReAct idea: action choices respond to observed results. It does not require a visible Thought/Action/Observation format, disclosure of private model reasoning, a model call after every tool result, or a fixed research pipeline. A simple supported answer can finish directly.

## Choose, inspect, adjust

1. **Name the next gap.** What fact, comparison, source passage, counterexample, or peer response would change the requested answer? Keep the user's scope and current source permissions in view.
2. **Choose an available action.** Use an attached tool directly, or follow the catalog's request route for an eligible deferred tool. A saved plan can help with longer dependencies but is not required. Do not infer that skill guidance grants a tool.
3. **Inspect the actual observation.** Read the host-returned result and its status, source identity, version, locator, and limits when supplied. A failed or empty call is feedback about that route, not evidence that a scientific claim is false or that no source exists.
4. **Adjust only where the feedback matters.** A conflicting passage may require a changed interpretation or another source check. A stale reference may require the current authorized reader. A peer's objection may require a narrower claim. Avoid repeating an unchanged action without a reason; retain useful negative results and disagreement.
5. **Finish or pause usefully.** Before publication, compare consequential claims with inspected permitted passages and mark remaining uncertainty. Publish through the existing tool only when the task's actual completion conditions are met. If an exact dependency remains, use the host's existing durable wait; otherwise give a bounded answer or propose a useful follow-up.

## Synthetic illustration

The [versioned example](example.json) begins with a fictional evidence gap. The peer selects a host-granted source-reading tool. A synthetic host error reports that the requested locator is stale, so the peer asks for a current permitted window instead of repeating the same call. That synthetic result identifies a methods passage without a concurrent comparator. The peer narrows the proposed conclusion and checks that the final wording is supported by the passage before publication. The example is a teaching fixture, not an observed model trajectory or proof that the tool executed in a real mission.

Existing planning, source readers, peer requests, dependency waits, and publication retain their own permissions and effects. This skill supplies instruction only: it creates no tool, scheduler, checkpoint, source access, or independent approval. Do not invent a tool result, source passage, or peer feedback to fill a gap. Explain decisions through evidence, alternatives, and limits without revealing or requiring private model reasoning.
