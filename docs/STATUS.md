# Status

Updated 2026-11-10. Live workspace used for verification: `~/.local/state/region-atlas/workspace`.

| Phase | State | Evidence |
| --- | --- | --- |
| 0 Foundation | Done. `init` creates and upgrades a workspace; schema, ID helpers, redirects, registries (49 topics, 8 event types, 8 metrics), six seed hubs with parents and dated `treated_as` and `member_of` rows | `tests/test_foundation.py` |
| 1 Research and grants | Done. A real ingest of 2026-10-26 to 2026-11-08 (OpenAlex), 2026-09-01 to 2026-11-08 (NIH, NSF), and both research-digest runs filled the store; a full rerun left every table identical apart from timestamps; `metrics query` returns papers and grants per hub, topic, and week | `tests/test_research.py`, rerun snapshot diff |
| 2 Map and card stream | Done. Map, stream, hover footprint, three zoom levels, sparklines with gap and not-ingested marks, checked in the browser at desktop and 375 px widths | `tests/test_api.py`, browser screenshots |
| 3 Dig sessions | Done for the done criteria. A dig on Boston from the map stored a card with 4 of 4 quotations verified; the same click again returned it without a new session. Refresh, resume, the corridor and box entry points, private vault cards, and export are implemented and unit-tested but have not run against a live session | `tests/test_dig.py` |
| 4 Capital, talent, corridors | Partly done. Talent: 1,164 `person.moved` events from OpenAlex affiliation histories; arcs and corridor cards render between seed hubs (Boston and Bay Area 129 moves since 2016). Capital: 275 Form D filings from 2026-10-01 to 2026-11-10, all enriched with amount, industry, and related persons (38 rounds, 237 funds; AI and bio rounds $137M in October). No capital arcs yet: of 15 rounds that list directors, none has a director in another seed hub | `tests/test_formd.py`, `tests/test_research.py` |
| 5 Policy | Done. 102 stage events on 54 instruments (Federal Register by RIN, EUR-Lex) and 591 Entity List additions; RIN 0694-AI94 shows its stage sequence on the US and China view and on the US-China corridor | `tests/test_api.py` |
| 6 Opinion | Partly done. Prediction-market prices (5 contracts, 1,085 daily points) show as market cards. A separate social-digest config is prepared but not run; `opinion.signal` import is not written | |
| 7 Scheduling | Not started; waits for approval. `region-atlas refresh` is the single command a task would run; one live run over 21 days finished in 76 s with every source succeeding | |
| Validation | 27 tests, `ruff check`, and `mypy src` pass. A rerun now clears every earlier gap of the same producer inside its window, not only one with the identical window. An independent review found 11 defects (coverage, gap clearing, DNS rebinding, evidence sources, private refresh, double counting, truncation, lookup, corridor direction, export race); all are fixed. Coverage, double counting, Host, evidence sources, private refresh, and lookup have tests; windowed gap clearing has a test; truncation and the export race do not; corridor direction was checked in the browser | `tests/` |

## Known gaps

- OpenAlex runs with the workspace's API key ($1 a day) and cursor paging, so large windows no
  longer stop at 10,000 works. Without a key the job falls back to basic paging and that limit.
- research-digest reported gaps for `arxiv cs.LG` (2026-10-26 run) and `preprints`
  (2026-11-02 run); World paper counts for those weeks carry the gap mark.
- Form D does not name investors. Director addresses stand in for investor locations, so
  capital arcs are rare in a short window.
- Form D filings that are not pooled funds but are not companies either (insurance separate
  accounts, investment trusts; industry `Other` or `Investing`) count as `round.closed`. They
  carry no topic, so AI and bio views are unaffected, but `topic:*` capital in Boston is
  dominated by them.
- `SEC_USER_AGENT` and `OPENALEX_API_KEY` are read from `<workspace>/env`, so a scheduled task
  needs no environment of its own.
- New preprints lack OpenAlex affiliations for days to weeks, so digest highlight cards gain
  places only on later scans; 9 of 79 have places today.
- Grants are attributed only to the two US hubs; NIH and NSF awards to other hubs are rare.
- The topic tree maps OpenAlex subfields and selected topics; works outside the mapped
  subfields are out of scope by design.
