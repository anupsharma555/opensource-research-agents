# Web discovery choices

## Decide what to search

- Respect search restrictions and run authorization. Start with permitted saved
  sources, known URLs and exact DOI or PMID routes.
- Use `search_saved_passages` for retained text. Use `search_scholarly` for a
  publication index or an exact identifier.
- Request `search_web` when broader web evidence would help. State the information
  need without private reasoning. Choose a mode from the evidence gap and the task.

| Need | Route |
| --- | --- |
| One gap, such as finding a publication page when its identifier is unknown | `mode="quick"` sends one targeted Exa fast query and returns up to ten results. |
| Several different questions, such as trials, long-term outcomes, economic outcomes, or contradictory findings | `mode="research"` sends up to ten complementary Exa auto queries per call. The host manages concurrency. Continue with focused rounds as gaps remain. |

Quick lookup narrows scope. Choose evidence quality separately. Exa is the
primary provider. Configured Tavily can handle operational failures or empty
quick results. An explicit Tavily query or a dedicated OSRA SearXNG research
query can address a gap. Use a focused query for missing evidence instead of
repeating every provider. Most tasks need only a mode and an information need.

## Coordinate with peers and follow progress

- Before a substantial round, consider `read_research_activity` to see peers'
  questions, planned or running searches, and unresolved gaps. Choose
  complementary work. This check is optional.
- An identical request can reuse a physical provider query or public fetch.
  Each peer gets its own task-scoped result and makes its own interpretation.
  Use a distinct query for a distinct question. Request fresh provider work
  with `refresh=true` and retain older results and their timestamps.
- Read `read_search_results` with the saved operation ID and cursor. It starts
  no new search. Each finished query becomes readable while siblings run.
  Set `wait=true` to wait for progress without model polling.
- Cancel unneeded pending work with `cancel_search`. Completed results survive
  cancellation and restart. Reconcile uncertain external attempts before
  retrying. Preserve search routes and purposes even when results share a URL.

Ten queries is the limit per call. Decide whether to continue from the evidence,
remaining gaps, constraints, and authorization. Provider fallbacks address
availability. The peer judges scientific sufficiency.

## Inspect and cite a source

- `search_evidence_library` returns metadata and peer relevance notes. Select one
  `entry_id` to identify its exact checked copy. Inspect that copy with
  `read_source_window` under current source permissions before using its text.
- Web highlights and snippets are candidates. Use a returned hit ID with
  `fetch_source`, then inspect permitted passages with `read_source_window`
  before making source-backed claims. Reuse a checked copy when available.
- Original copies, rendered copies, inspected passages, and interpretations
  serve different roles. A rendered copy has its own identity. A matching title
  alone cannot establish the paper, version, study family, or claim. Preserve
  source versions, uncertainty, counterevidence, and discovery routes.

## Use browser or rendering when needed

- Explicitly request Groq `browser_search` to select a provider-managed browsing
  turn. Treat it as a separate route when it serves the evidence gap.
- Use `render_source` through optional Browserless after an ordinary
  `fetch_source` extraction leaves a specific JavaScript-dependent gap.

## Handle unavailable results

- Treat an empty result, a 404, or an inaccessible article as a local observation.
  Save the query, provider, exact source, time, and outcome. Follow the configured
  quick-search fallback for a known failure or empty result and the recovery
  rules for rate waits or uncertain attempts.
- Try a useful alternative when appropriate. Options include a saved hit, an
  existing checked copy, an exact identifier, an alternate public version, or a
  refined query. Use verified URLs and identifiers. Keep successful sibling
  results and address the remaining gap.
- Keep routine failures in diagnostics. State access or coverage limits in the
  final answer when they affect support. Stop unproductive retries and leave
  unsupported claims unresolved.
