# Accounting boundaries and inputs

The helper uses SQLite read-only connections including the live WAL and a read
transaction for each database. Databases read sequentially are not one atomic
cross-workspace snapshot. It reads current receipt metadata with the **first saved
receipt timestamp** so record revisions do not move usage into another day.
Calls crossing midnight are attributed when their response was first saved; this
is local accounting, not a claim about either provider's internal time attribution.

The helper also keeps ignored private, provider-separated daily logs under
`.local/checks/`. The existing Groq log path and schema remain unchanged;
OpenRouter uses its own path and schema.
Each entry is one local date for an exact source-path set, selected model, timezone,
legacy-attribution cutoff and planning allowance. A repeat or older observation
does not replace a newer entry; a narrower source selection is a separate entry.
Each invocation refreshes the selected date and six preceding dates from the
selected saved inputs. The seven-day view reads those matching entries and marks
unobserved days missing; after a complete invocation, no matching date in that
range should be missing. A zero captured-call count means none in those selected
inputs, not zero account-wide consumption.
Its sums cover only observed days and known token fields; it is neither a complete
account statement nor current quota. The log retains older dates without pruning
research receipts or other history. It updates only when this helper is invoked;
there is no background refresh. A report's daily-log status states whether that
invocation added, updated or left an entry unchanged. Each entry also retains the
latest exact provider daily-token observation made within that local calendar day.
This is historical headroom at its timestamp, not current remaining capacity. A
newer scan that loses previously reported token fields leaves the more complete
daily entry intact; the status reports that decision.

Exact configuration references supply provider, requested model and profile when
the receipt omits them. Figure response receipts require an exact matching figure
intent; its saved model and credential profile determine a separate vision-model
usage lane. Reported model takes precedence. Excluded models are
counted in coverage. Missing profile remains unknown unless an explicitly supplied
historical cutoff establishes inferred primary. Profile labels track configuration,
not physical key identity across rotations. Key rotations need a dated local record.

Repeated database inputs and copied receipts are deduplicated by response ID,
provider request ID, or receipt identity. Conflicting duplicates are excluded and
reported for investigation. Repeated prompts are separate calls, not duplicates.
For a repeated `--model` invocation, source receipts are read and deduplicated
once, then filtered into independent model reports. Each model has its own
seven-day daily-log scope and latest quota/reset observations. The combined
summary displays profile-by-model rows without adding model totals, allowances,
headroom, or reset times. Qwen text and figure calls using
`qwen/qwen3.8-27b` occupy the same model lane.
An explicitly labelled nominal sum of model allowances can support planning
when the organization, model-limit scope and assumptions are established; it
does not represent a shared, per-call or current available balance. Profile
headroom sums additionally require verified independent organization scopes.
Prepared requests, dispatch markers and captured responses are different facts;
only captured provider usage is added to token totals. A failed response with no
usage is unknown consumption, not a zero-token call. Uncaptured dispatches need
investigation through `os-qualify-run` and are not added as estimated tokens.
The collector counts uncaptured figure dispatch attempts in source coverage so
they remain visible without assigning invented usage.

For Groq, the helper reads only small, hash-verified objects attached to HTTP 429 receipts
to extract daily quota numbers. It returns neither raw error text nor organization
IDs. Missing, oversized or invalid error objects leave daily observations unknown.
For OpenRouter only, it reads a bounded, hash-verified private successful-response
object to extract `provider_metadata.reported_cost_usd`. It never exports the
content, tool calls, reasoning, source or snapshot text. Missing or invalid cost
metadata stays unknown; the reported-cost subtotal is not a complete bill when
any call is unpriced.

## OpenRouter cost and daily token observations

Select `--provider openrouter` to keep Neat separate from Groq's Sage despite
their shared GPT-OSS model ID. Saved response usage supplies input, completion
and total tokens. The adapter retains a numeric provider-reported `usage.cost`
in private response metadata when available; the helper sums those USD values
with decimal arithmetic. It does not reconstruct provider cost from headline
model pricing, infer the upstream endpoint, or issue a generation lookup.

The calendar-day, trailing-24-hour and seven-day token views are local usage
observations. `--daily-limit` is an optional, user-supplied planning allowance,
never an OpenRouter limit inferred by the helper. A quota refusal with no saved
usage is unknown consumption, and saved cost for other applications or provider
accounts is outside coverage. OpenRouter does not inherit Groq's 24-hour
near-limit reset assumption.

[OpenRouter's usage accounting documentation](https://github.com/openrouterteam/docs/blob/main/cookbook/administration/usage-accounting.mdx)
describes `usage.cost` as the amount charged to the account. Its
[generation endpoint reference](https://github.com/openrouterteam/docs/blob/main/api_reference/overview.mdx)
provides a later audit route when an exact generation ID exists; this offline
helper makes no such request.

A normalized standalone OpenRouter call uses `ora.openrouter.usage.calls.v1`
with the same fields as the Groq example below and an optional
`reported_cost_usd` taken from exact provider evidence. Do not add an estimate
to that field. The daily log preserves reported cost coverage when refreshing
a day, so a later narrower scan cannot erase previously reported cost.

## Retry versus full allowance availability

The latest-quota table shows each profile's observed daily limit and usage,
the timestamp of that evidence, its earliest suggested retry, and a separate
**Full daily allowance available at** date/time in the selected report timezone.
The current 429 collector does not receive a full-reset timestamp, so it keeps
`full_reset_at: null`. The user-requested planning rule adds 24 hours to the latest
provider observation only when usage is at least 95% of its observed daily limit.
This means 190K for a 200K limit; it does not use local usage sums or Retry-After.
The table labels that date **assumed**, while `assumed_full_reset_estimates`
records its basis, exact observation, threshold, limit, time and unverified status.
No observation, unknown profile or usage below the threshold yields no estimate.
Passing the assumed time does not promote it to confirmed capacity, and later
usage can invalidate it. A future provider-confirmed reset takes display precedence.

Rechecked 22 October 2026: [Groq's rate-limit documentation](https://console.groq.com/docs/rate-limits)
confirms GPT-OSS-120B's base 200K tokens/day allowance and describes retry headers,
but does not establish midnight versus a full reset 24 hours after approaching
the limit. The 24-hour rule here is an explicit planning assumption, not a claim
that the online review verified it. Updating reports does not schedule a retry.

## Standalone calls

`--supplement` accepts the repository's existing
`kind: one_request_backup_credential_check` receipt, selecting only its timestamp,
credential-variable name, model, response ID and usage. It also accepts a private
normalized ledger with schema `ora.groq.usage.calls.v1` and a `calls` list:

```json
{
  "schema": "ora.groq.usage.calls.v1",
  "calls": [{
    "observed_at": "2026-01-15T15:00:00+00:00",
    "credential_profile": "backup",
    "model": "openai/gpt-oss-120b",
    "response_id": "example-response-id",
    "http_status": 200,
    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
  }]
}
```

Normalize from exact provider receipts, retain the original private path as evidence,
and preserve the provider response ID. Do not invent usage, reconstruct token counts
from character lengths, or import an aggregate as a call. The helper rejects unknown
formats. Other standalone experiments or projects are outside coverage unless added.

## Daily limits and official sources

Checked 2026-10-10:

- [Groq rate limits](https://console.groq.com/docs/rate-limits) lists a base free-tier
  allowance of 200,000 tokens/day for GPT-OSS 120B. Organization settings can differ.
  Token headers describe TPM; request headers describe RPD. The page does not
  establish a midnight timezone or a precise rolling-window/refill algorithm.
- [Prompt caching](https://console.groq.com/docs/prompt-caching) exempts cached tokens
  from rate limits, with deductions after processing. A positive remaining header
  does not reserve capacity for concurrent work.
- [Prometheus metrics](https://console.groq.com/docs/prometheus-metrics) is an
  Enterprise feature. Do not assume its API is available on these free accounts.

The report therefore shows calendar-day and trailing-24-hour **usage** independently
of provider window semantics. `--daily-limit` arithmetic is not a certified balance,
upper/lower bound, reset prediction, or permission to dispatch. Even a known token
balance does not establish request/minute capacity. Current account-wide usage may
require the user's Groq Console usage/limits view or a supported provider export;
record its organization/model, period, observation time and coverage privately.
Do not issue deliberate inference probes or provoke 429 errors to refresh a balance.

## Model, credential, and cache boundaries

An agent keeps its selected model for its lifetime. If its model reaches a quota,
wait or explicitly hand off at a saved checkpoint to a new, differently bound
agent after qualification. Do not switch models inside the same agent or enable
automatic model fallback. A same-model credential route is valid only with
explicit authorization and a recorded, verified organization scope. Another key
or profile alone does not prove independent capacity or reset the budget.

Local reuse of saved context or source material is distinct from a provider
prompt-cache hit. Count provider cached input only when an exact response reports
it; omitted cache usage is unknown, not zero. [Groq's current prompt-caching
documentation](https://console.groq.com/docs/prompt-caching) lists GPT-OSS
models, but does not list `qwen/qwen3.8-27b` as supported (checked 31 October
2026). Do not project GPT-OSS cache savings onto Qwen.
