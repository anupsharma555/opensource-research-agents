"""Render an OSRA evaluation as an offline interactive workflow."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

TEMPLATE = Path(__file__).resolve().parents[1] / "assets" / "workflow.html"
STATUS = {
    "verified": "Verified",
    "partial": "Partial",
    "failed": "Failed",
    "waiting": "Waiting",
    "inconclusive": "Inconclusive",
    "unexercised": "Unexercised",
}
LANE = {
    "offline": "Offline",
    "scripted": "Scripted control",
    "saved-replay": "Saved replay",
    "live": "Live provider",
    "native": "Native observation",
}
TOOL_KINDS = {
    "required": "Required",
    "expected": "Expected",
    "conditional": "Conditional",
    "optional": "Optional",
    "excluded": "Out of scope",
}
EVIDENCE_GROUPS = {
    "input": "What the agents receive",
    "rubric": "What the evaluator checks",
    "prior": "What earlier runs showed",
    "other": "Evidence",
}


def required_text(record: dict, key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a nonempty string")
    return value.strip()


def render_tracking(plan: dict) -> str:
    if "tracking" not in plan:
        return ""
    entries = plan["tracking"]
    if not isinstance(entries, list):
        raise ValueError("tracking must be a list")
    rows = []
    for entry in entries:
        parts = [required_text(entry, key) for key in ("issue", "checklist") if key in entry]
        if not parts:
            raise ValueError("A tracking reference needs an issue or checklist item")
        label = escape(" · ".join(parts))
        if "url" in entry:
            url = required_text(entry, "url")
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.netloc != "linear.app" or "/issue/" not in parsed.path:
                raise ValueError("tracking.url must point to a Linear issue")
            label = f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">{label}</a>'
        scope = f' · {escape(required_text(entry, "scope"))}' if "scope" in entry else ""
        rows.append(f'<li>Linear · {label}{scope}</li>')
    return f'<ul class="os-eval-tracking text-small" aria-label="Linear references">{"".join(rows)}</ul>' if rows else ""


def indexed(items: list) -> dict:
    result = {}
    for item in items:
        key = required_text(item, "id")
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", key) or key in result:
            raise ValueError(f"Invalid or duplicate ID: {key}")
        result[key] = item
    if not result:
        raise ValueError("A plan needs at least one case and one step")
    return result


def render_activity(entries: list[dict], reasoning: str = "") -> str:
    parts = []
    for kind, label in (("communication", "Peer communication"), ("tool", "Tool calls and outcomes")):
        if kind == "tool" and reasoning:
            parts.append(f'<section><h4>Reasoning summary</h4><p>{escape(reasoning)}</p></section>')
        items = [
            f'<li><strong>{escape(required_text(item, "label"))}</strong>'
            f'<p>{escape(required_text(item, "detail"))}</p></li>'
            for item in entries if item["kind"] == kind
        ]
        if items:
            parts.append(f'<section><h4>{label}</h4><ul>{"".join(items)}</ul></section>')
    return f'<div class="os-eval-activity">{"".join(parts)}</div>' if parts else ""


def result_text(result: dict, activity: dict) -> tuple[str, str]:
    status = required_text(result, "status")
    lane = required_text(result, "lane")
    if status not in STATUS or lane not in LANE:
        raise ValueError(f"Unknown observation status or evidence lane: {status}, {lane}")
    label = f"{STATUS[status]} · {LANE[lane]}"
    observed = escape(required_text(result, "observed"))
    evidence = escape(required_text(result, "evidence"))
    references = result.get("activity_refs", [])
    if not isinstance(references, list) or any(
        not isinstance(key, str) or key not in activity for key in references
    ):
        raise ValueError("An observation refers to unknown activity")
    reasoning = required_text(result, "reasoning_summary") if "reasoning_summary" in result else ""
    details = render_activity([activity[key] for key in references], reasoning)
    markup = (
        f'<p class="os-eval-result" data-result hidden>{observed}</p>'
        '<details class="os-eval-detail" data-result hidden><summary>Evidence</summary>'
        f'{details}<p class="text-small">{evidence}</p></details>'
    )
    return label, markup


def render_facts(brief: dict, key: str, heading: str) -> str:
    if key not in brief:
        return ""
    entries = brief[key]
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"briefing.{key} must be a nonempty list")
    facts = []
    for entry in entries:
        label = escape(required_text(entry, "label"))
        detail = escape(required_text(entry, "detail"))
        excerpt = ""
        if "excerpt" in entry:
            quote = escape(required_text(entry, "excerpt"))
            excerpt = (f'<details class="os-eval-detail"><summary>Source excerpt</summary>'
                       f'<blockquote>{quote}</blockquote></details>')
        facts.append(f'<div><dt>{label}</dt><dd>{detail}{excerpt}</dd></div>')
    return f'<section><h3>{heading}</h3><dl class="os-eval-facts">{"".join(facts)}</dl></section>'


def verbatim(record: dict, key: str) -> str:
    required_text(record, key)
    return escape(record[key])


def render_model_input(brief: dict) -> str:
    if "model_input" not in brief:
        return ""
    model_input = brief["model_input"]
    summary = escape(required_text(model_input, "summary"))
    fields = "".join(
        f'<p><strong>{label}.</strong> <span class="os-eval-input-text">'
        f'{verbatim(model_input, key)}</span></p>'
        for key, label in (("question", "Worker request"), ("scope", "Scope"))
        if key in model_input
    )
    detail = (f'<details class="os-eval-detail"><summary>Show the shared request and scope</summary>'
              f'{fields}</details>') if fields else ""
    return f'<section><h3>Model input</h3><p>{summary}</p>{detail}</section>'


def render_success(brief: dict) -> str:
    value = brief.get("success")
    criteria = [value] if isinstance(value, str) else value
    if not isinstance(criteria, list) or not criteria or any(
        not isinstance(item, str) or not item.strip() for item in criteria
    ):
        raise ValueError("briefing.success must contain at least one written criterion")
    items = "".join(
        f'<li><span aria-hidden="true">☐</span><span>{escape(item.strip())}</span></li>'
        for item in criteria
    )
    return f'<ul class="os-eval-pass-list" role="list">{items}</ul>'


def render_tools(tools: list) -> str:
    if not isinstance(tools, list):
        raise ValueError("Tool plan must be a list")
    rows = []
    for tool in tools:
        kind = required_text(tool, "kind")
        if kind not in TOOL_KINDS:
            raise ValueError("Unknown tool kind")
        name = escape(required_text(tool, "tool"))
        when = escape(required_text(tool, "when"))
        rows.append(f'<li><div class="os-eval-tool-title"><code>{name}</code>'
                    f'<span class="os-eval-tool-kind text-small" data-tool-kind="{kind}">'
                    f'{TOOL_KINDS[kind]}</span></div>'
                    f'<p class="os-eval-tool-when">{when}</p></li>')
    return f'<ul>{"".join(rows)}</ul>' if rows else "<p>No named tool route is planned.</p>"


def render_setup(brief: dict) -> str:
    if "agents" not in brief:
        identity = "".join(
            f'<div><dt class="text-small">{label}</dt>'
            f'<dd>{escape(required_text(brief, key))}</dd></div>'
            for key, label in (("agent", "Agent"), ("model", "Model"),
                               ("provider", "Provider"), ("settings", "Configuration"))
        )
        return f'<dl class="os-eval-identity">{identity}</dl>'

    agents = brief["agents"]
    if not isinstance(agents, list) or not agents:
        raise ValueError("briefing.agents must be a nonempty list")
    rows = []
    for agent in agents:
        name = escape(required_text(agent, "name"))
        alias = f'<br><code>{escape(required_text(agent, "alias"))}</code>' if "alias" in agent else ""
        role = escape(required_text(agent, "role"))
        model = escape(required_text(agent, "model"))
        provider = escape(required_text(agent, "provider"))
        settings = escape(required_text(agent, "settings"))
        rows.append(f'<tr><th scope="row">{name}{alias}</th><td><p>{role}</p>'
                    f'<p><strong>{provider}</strong> · <code>{model}</code></p><p>{settings}</p></td></tr>')
    note = f'<p>{escape(required_text(brief, "setup_note"))}</p>' if "setup_note" in brief else ""
    return ('<table class="table table-sm os-eval-roster" aria-label="Agent roles and model settings">'
            '<thead><tr><th scope="col">Agent</th><th scope="col">Role and model</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>{note}')


def render_evidence(brief: dict) -> str:
    entries = brief["evidence"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("briefing.evidence must be a nonempty list")
    grouped = {kind: [] for kind in EVIDENCE_GROUPS}
    for entry in entries:
        kind = entry.get("kind", "other")
        if kind not in grouped:
            raise ValueError(f"Unknown evidence group: {kind}")
        grouped[kind].append(entry)
    return "".join(
        render_facts({"evidence": grouped[kind]}, "evidence", heading)
        for kind, heading in EVIDENCE_GROUPS.items() if grouped[kind]
    )


def render_briefing(plan: dict, cases: dict) -> dict[str, tuple[str, str]]:
    conditions = []
    for case in cases.values():
        prediction = ""
        if "prediction" in case:
            label = escape(required_text(case, "prediction"))
            prediction = f'<p class="os-eval-brief-prediction"><strong>Expected behavior.</strong> {label}</p>'
        supplied = ""
        if "input_text" in case:
            supplied = (f'<details class="os-eval-detail"><summary>Show supplied text</summary>'
                        f'<p class="os-eval-input-text">{verbatim(case, "input_text")}</p></details>')
        conditions.append(
            f'<section><h3>{escape(required_text(case, "label"))}</h3>'
            f'<div><p>{escape(required_text(case, "input"))}</p>{supplied}</div>{prediction}</section>'
        )
    comparison = f'<div class="os-eval-brief-conditions">{"".join(conditions)}</div>'
    if "briefing" not in plan:
        return {
            "brief": ("Brief", comparison),
            "setup": ("Agent &amp; model", f'<p>{escape(required_text(plan, "profile"))}</p>'),
        }
    brief = plan["briefing"]
    hypothesis = escape(required_text(brief, "hypothesis"))
    hypothesis_title = escape(required_text(brief, "hypothesis_title")) if "hypothesis_title" in brief else "Main hypothesis"
    success = render_success(brief)
    background = "".join(
        f'<section><h3>{heading}</h3><p>{escape(required_text(brief, key))}</p></section>'
        for key, heading in (("context", "Background"), ("design", "Test design"))
        if key in brief
    )
    if background:
        background = f'<div class="os-eval-brief-background">{background}</div>'
    views = {
        "brief": ("Brief", f'{background}<section><h3>{hypothesis_title}</h3><p>{hypothesis}</p></section>'
                  f'{render_model_input(brief)}{comparison}'
                  f'<section><h3>How we judge success</h3>{success}</section>'),
        "setup": ("Agent &amp; model", render_setup(brief)),
        "hypothesis": ("Hypothesis", f'<section><h3>{hypothesis_title}</h3><p>{hypothesis}</p></section>'
                       f'{render_facts(brief, "evaluation", "Predictions and how to judge them")}'),
    }
    if "evidence" in brief:
        views["evidence"] = ("Evidence", render_evidence(brief))
    views["pass"] = ("Pass criteria", success)
    views["tools"] = ("Tools", f'<div class="os-eval-tools">{render_tools(brief["tools"])}</div>')
    return views


def render_navigation(root_id: str, views: dict, workflow: str) -> tuple[str, str]:
    buttons = []
    for mode, label in [(key, value[0]) for key, value in views.items()] + [
        ("plan", "Plan"), ("results", "Results")
    ]:
        target = "workflow" if mode in {"plan", "results"} else mode
        pressed = "true" if mode == "brief" else "false"
        buttons.append(
            f'<button class="btn" type="button" data-mode="{mode}" '
            f'aria-pressed="{pressed}" aria-controls="{root_id}-{target}">{label}</button>'
        )
    panels = []
    for mode, (label, content) in views.items():
        hidden = "" if mode == "brief" else " hidden"
        panels.append(
            f'<section id="{root_id}-{mode}" data-eval-panel="{mode}" '
            f'aria-label="{label}"{hidden}>{content}</section>'
        )
    panels.append(
        f'<section id="{root_id}-workflow" data-eval-panel="workflow" '
        f'aria-label="Case workflow" hidden>{workflow}</section>'
    )
    return "\n".join(buttons), "\n".join(panels)


def render_case(case: dict, steps: dict, observations: dict, activity: dict) -> str:
    rows = []
    tools_by_step = case.get("tools_by_step", {})
    if not isinstance(tools_by_step, dict) or set(tools_by_step) - set(case["checks"]):
        raise ValueError(f'Tool plan includes an unplanned step for case {case["id"]}')
    step_labels = case.get("step_labels", {})
    if not isinstance(step_labels, dict) or set(step_labels) - set(case["checks"]):
        raise ValueError(f'Step labels include an unplanned step for case {case["id"]}')
    for step_id, step in steps.items():
        if step_id not in case["checks"]:
            continue
        expected = escape(required_text(case["checks"], step_id))
        label = escape(required_text(step_labels, step_id) if step_id in step_labels else required_text(step, "label"))
        optional = ' <span class="text-small">Optional</span>' if step.get("optional") else ""
        planned_tools = ""
        if step_id in tools_by_step:
            planned_tools = (f'<div class="os-eval-tools os-eval-step-tools" data-plan>'
                             f'{render_tools(tools_by_step[step_id])}</div>')
        if step_id in observations:
            result = observations[step_id]
            status_label, detail = result_text(result, activity)
            status = result["status"].strip()
        else:
            status_label, detail, status = "Not run", "", "not-run"
        rows.append(
            f'<li class="os-eval-step" data-status="{status}" data-step="{step_id}">'
            f'<div class="os-eval-title"><strong>{label}</strong>{optional}'
            f'<span class="os-eval-step-status text-small" data-result hidden>{status_label}</span></div>'
            f'<p class="os-eval-detail" data-plan>{expected}</p>{planned_tools}{detail}</li>'
        )
    return (
        f'<article class="os-eval-case" data-case="{case["id"]}">'
        f'<h3>{escape(required_text(case, "label"))}</h3>'
        f'<p class="text-small">{escape(required_text(case, "input"))}</p>'
        f'<ol class="os-eval-steps">{"".join(rows)}</ol></article>'
    )


def render_handoffs(handoffs: list, cases: dict, steps: dict) -> str:
    if not isinstance(handoffs, list):
        raise ValueError("handoffs must be a list")
    if not handoffs:
        return ""
    positions = {step_id: index for index, step_id in enumerate(steps, start=1)}
    items = []
    for handoff in handoffs:
        step_id = required_text(handoff, "step")
        sender = required_text(handoff, "from")
        recipient = required_text(handoff, "to")
        if (sender == recipient or sender not in cases or recipient not in cases
                or step_id not in cases[sender]["checks"] or step_id not in cases[recipient]["checks"]):
            raise ValueError("Each handoff must link distinct lanes with the same planned step")
        label = escape(required_text(handoff, "label"))
        detail = escape(required_text(handoff, "detail"))
        route = f'{escape(required_text(cases[sender], "label"))} → {escape(required_text(cases[recipient], "label"))}'
        items.append(f'<li><strong>{positions[step_id]} · {label}</strong><p>{route}</p><p>{detail}</p></li>')
    return ('<section class="os-eval-handoffs" data-plan><h3>How the lanes exchange work</h3>'
            f'<ul>{"".join(items)}</ul></section>')


def render_status_key(statuses: set[str]) -> str:
    labels = {**STATUS, "not-run": "Not run"}
    items = "".join(
        f'<span role="listitem" data-status="{status}">{label}</span>'
        for status, label in labels.items() if status in statuses
    )
    return (f'<div class="os-eval-status-key text-small" role="list" aria-label="Step status key" '
            f'data-result hidden>{items}</div>')


def render(plan_bytes: bytes, observations: dict | None, *, fragment: bool) -> str:
    plan = json.loads(plan_bytes)
    digest = hashlib.sha256(plan_bytes).hexdigest()
    steps = indexed(plan["steps"])
    cases = indexed(plan["cases"])
    results = {}
    activity = {}
    grouped_evidence = ""
    control = ""
    summary = "No observations saved. All steps are shown as Not run."
    if observations is not None:
        if observations.get("plan_sha256") != digest:
            raise ValueError("Observations refer to a different plan revision")
        results = observations["cases"]
        if set(results) - set(cases):
            raise ValueError("Observations include an unknown case")
        summary = required_text(observations, "summary")
        if "activity" in observations:
            entries = observations["activity"]
            if not isinstance(entries, list) or not entries or not all(isinstance(item, dict) for item in entries):
                raise ValueError("Activity must be a nonempty list of evidence entries")
            activity = indexed(entries)
            if any(item.get("kind") not in {"communication", "tool"} for item in activity.values()):
                raise ValueError("Activity kind must be communication or tool")
        reasoning = (required_text(observations, "reasoning_summary")
                     if "reasoning_summary" in observations else "")
        grouped_evidence = render_activity(list(activity.values()), reasoning)
        if "control" in observations:
            label, detail = result_text(observations["control"], activity)
            control = (
                '<aside class="os-eval-control" data-result hidden>'
                f'<h3>Separate control · {label}</h3>{detail}</aside>'
            )
    rendered_cases = []
    case_step_orders = set()
    step_statuses: set[str] = set()
    for case_id, case in cases.items():
        checks = case["checks"]
        if not isinstance(checks, dict) or not checks or set(checks) - set(steps):
            raise ValueError(f"Invalid plan checks for case {case_id}")
        observed = results.get(case_id, {})
        if not isinstance(observed, dict) or set(observed) - set(checks):
            raise ValueError(f"Observations include an unplanned step for case {case_id}")
        case_step_orders.add(tuple(step for step in steps if step in checks))
        rendered_cases.append(render_case(case, steps, observed, activity))
        step_statuses.update(
            observed[step]["status"].strip() if step in observed else "not-run"
            for step in checks
        )

    title = escape(required_text(plan, "title"))
    root_id = "os-eval-sections-" + digest[:16]
    alignment = ""
    if len(cases) > 1 and len(case_step_orders) == 1:
        step_count = len(case_step_orders.pop())
        alignment = f' data-aligned style="--os-eval-step-count:{step_count}"'
    workflow = (f'{render_status_key(step_statuses)}{render_handoffs(plan.get("handoffs", []), cases, steps)}'
                f'<div class="os-eval-cases"{alignment}>{"".join(rendered_cases)}</div>{control}')
    views = render_briefing(plan, cases)
    if grouped_evidence:
        group = ('<details class="os-eval-detail"><summary>Evidence across this run</summary>'
                 f'{grouped_evidence}</details>')
        workflow = f'<div data-result hidden>{group}</div>{workflow}'
        label, planned = views.get("evidence", ("Evidence", ""))
        views["evidence"] = label, grouped_evidence + planned
    buttons, panels = render_navigation(root_id, views, workflow)
    values = {
        "ROOT": root_id,
        "TITLE": title,
        "TASK": escape(required_text(plan, "task")),
        "TRACKING": render_tracking(plan),
        "SUMMARY": escape(summary),
        "BUTTONS": buttons,
        "PANELS": panels,
    }
    markup = re.sub(r"@@([A-Z]+)@@", lambda match: values[match[1]], TEMPLATE.read_text(encoding="utf-8"))
    if fragment:
        return markup
    wrapper = Path(__file__).resolve().parents[1] / "assets" / "standalone.html"
    return re.sub(r"@@(TITLE|WORKFLOW)@@", lambda match: {"TITLE": title, "WORKFLOW": markup}[match[1]],
                  wrapper.read_text(encoding="utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--observations", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fragment", action="store_true")
    args = parser.parse_args()
    try:
        observations = json.loads(args.observations.read_text(encoding="utf-8")) if args.observations else None
        output = render(args.plan.read_bytes(), observations, fragment=args.fragment)
        with args.output.open("x", encoding="utf-8") as handle:
            handle.write(output)
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as error:
        parser.exit(1, f"Cannot render workflow: {error}\n")


if __name__ == "__main__":
    main()
