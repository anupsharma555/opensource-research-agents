---
name: os-model-usage
description: Track saved Groq and OpenRouter model tokens in separate provider lanes, with OpenRouter reported USD cost, private daily logs and dated quota evidence.
metadata:
  version: "0.3.0"
---

# OS Model Usage

Use this Codex development skill to account for saved model calls without making
inference requests. It reads exact linked receipts and writes private summaries;
it does not check live capacity, change credentials or resume a run. Use
`os-qualify-run` for scientific or behavioral qualification of a specific run.

## Collect by provider

Select the durable state directories and any exact standalone call ledgers for
the requested period. Run the helper separately for each provider, even when
Sage and Neat share the `openai/gpt-oss-120b` model ID:

```sh
.venv/bin/python .agents/skills/os-model-usage/scripts/usage.py \
  --provider groq --state-dir .local/path-to-saved-state \
  --model openai/gpt-oss-120b --model qwen/qwen3.8-27b \
  --timezone America/New_York
.venv/bin/python .agents/skills/os-model-usage/scripts/usage.py \
  --provider openrouter --state-dir .local/path-to-saved-state \
  --model openai/gpt-oss-120b --timezone America/New_York
```

Repeat `--state-dir` for each relevant saved workspace and `--model` for distinct
model lanes; replace the example state path with a directory containing
`state.sqlite3`. Use `--date YYYY-MM-DD` or a timezone-aware `--as-of` for a dated
observation. Each invocation refreshes its selected local day and six prior
days. Groq retains `.local/checks/groq-usage-daily-log.json`; OpenRouter writes
`.local/checks/openrouter-usage-daily-log.json`. The helper emits separate
private JSON and Markdown reports under `.local/checks/`. Read both provider
reports rather than adding their allowances or presenting a shared balance.

The report shows input, completion and total tokens, call counts, missing
usage, a calendar-day view, trailing 24 hours and seven local days. Reasoning
and cached tokens are subsets. Groq's exact linked daily-token 429 observations
remain dated historical evidence, not current capacity. OpenRouter cost is
summed only when its hash-checked saved response contains a provider-reported
USD amount. An unpriced call stays visible and makes total spend unknown.
Current upstream endpoint and price are not inferred from a model name.

An explicit `--daily-limit N` gives per-provider, per-model, per-profile
**planning arithmetic** from known local token totals. There is no default
allowance for either provider and no claim that OpenRouter has a daily-token
quota. A missing or stale observation cannot authorize dispatch. Keep
credential profiles and quota domains separate; two keys alone do not establish
independent provider quota.

## Coverage and reconciliation

Read [accounting boundaries](references/accounting.md) before interpreting
remaining tokens, reset timing, duplicate calls, or an incomplete receipt. The
helper reads SQLite state read-only, selects canonical response receipts, and
deduplicates by provider plus response identity. Prepared requests and unknown
transport effects are not added as zero-token calls. Figure calls are included
only in Groq when their exact intent and response match. Successful OpenRouter
response objects are inspected only for bounded, hash-verified cost metadata;
their content is never copied into the report.

For saved standalone checks, pass `--supplement <path>` containing exact calls
in `ora.groq.usage.calls.v1` or `ora.openrouter.usage.calls.v1` format. Never
import a previous aggregate. Groq's `one_request_backup_credential_check`
format remains supported. `--legacy-primary-before` is Groq-only and requires
independent historical evidence. No key or `.env` value is needed to run this
skill. Keep account identifiers, prompts, source bodies and raw responses out
of the report and chat.
