# Status

Updated 2026-12-02. Live data directory: `~/.local/share/region-atlas` (`$XDG_DATA_HOME/region-atlas`); credentials: `~/.config/region-atlas/env` (`$XDG_CONFIG_HOME/region-atlas/env`).

| Phase | State | Evidence |
| --- | --- | --- |
| 0 Foundation | Done. `init` creates and upgrades the data directory; schema, ID helpers, redirects, registries (49 topics, 8 event types, 9 metrics), 12 seed hubs with parents and dated `treated_as` and `member_of` rows | `tests/test_foundation.py` | |
| 1 Research and grants | Done. A real ingest of 2026-10-26 to 2026-11-08 (OpenAlex), 2026-09-01 to 2026-11-08 (NIH, NSF), and both research-digest runs filled the store; a full rerun left every table identical apart from timestamps; `metrics query` returns papers and grants per hub, topic, and week | `tests/test_research.py`, rerun snapshot diff |
| 2 Map and card stream | Done. Map, stream, hover footprint, three zoom levels with one place level each, bloc selection by member rings, per-layer default windows with presets (4w, 12w, 1y, all) and an empty-window notice, a searchable list of cards without a place, sparklines with gap and not-ingested marks, yearly periods for year-precision metrics, labelled axis ends, and change against the previous window of equal length (hidden when that window has a gap or is not fully ingested). A clicked place or arc is the selection: a blue ring or dashed arc on the map, a narrowed stream, and for a place a profile card (top institutions, people or issuers, topics with share, each against the previous window); profile rows and sparkline points open the events behind a number. A Sessions list reopens any dig card on its places, layer, and window. The view lives in the URL hash. The viewport may cross the antimeridian. A stopped server is reported until a refresh succeeds. Checked in the browser at desktop and 375 px widths | `tests/test_api.py`, browser checks |
| 3 Dig sessions | Done for the done criteria. A dig on Boston from the map stored a card with 4 of 4 quotations verified; the same click again returned it without a new session. Refresh, resume, the corridor and box entry points, private vault cards, and export are implemented and unit-tested but have not run against a live session. Later live digs: with the vault attached, a card named the vault's project skills and verified 14 of 14 quotations (private); the step timeline streamed with a failing step at desktop and 375 px. A dig without a vault has not run live | `tests/test_dig.py` |
| 4 Capital, talent, corridors | Partly done. Talent: 1,164 `person.moved` events from OpenAlex affiliation histories; arcs and corridor cards render between seed hubs (Boston and Bay Area 129 moves since 2016). Capital: 275 Form D filings from 2026-10-01 to 2026-11-10, all enriched with amount, industry, and related persons (26 company rounds, $725M; 245 funds and financial vehicles, $114B, kept in a separate metric). No capital arcs yet: of 15 rounds that list directors, none has a director in another seed hub | `tests/test_formd.py`, `tests/test_research.py` |
| 5 Policy | Done. 102 stage events on 54 instruments (Federal Register by RIN, EUR-Lex) and 591 Entity List additions; RIN 0694-AI94 shows its stage sequence on the US and China view and on the US-China corridor | `tests/test_api.py` |
| 6 Opinion | Partly done. Prediction-market prices (5 contracts, 1,085 daily points) show as market cards. A separate social-digest config is prepared but not run; `opinion.signal` import is not written | |
| 7 Scheduling | Not started; waits for approval. `region-atlas refresh` is the single command a task would run; one live run over 21 days finished in 76 s with every source succeeding | |
| Validation | 55 tests and the browser Markdown check (`tests/web/markdown_check.js`), `ruff check`, `mypy`, and `nix build` pass. Headless `sql`, `card`, and `view` CLIs plus sandboxed `/views/<slug>` serving are covered by `tests/test_cli_cards_views.py`. `tests/test_dossier_and_views.py` covers place and corridor `brief`, `card search`, the dual-representation view lifecycle and rollback, and `/api/views` backing the Views list. The map UI orders syntheses ahead of instruments, markets, highlights, and reading cards, with filters and inline previews available from the stream. A rerun now clears every earlier gap of the same producer inside its window, not only one with the identical window. An independent review found 11 defects (coverage, gap clearing, DNS rebinding, evidence sources, private refresh, double counting, truncation, lookup, corridor direction, export race); all are fixed | `tests/` | |

## Known gaps

- When `OPENALEX_API_KEY` is configured, OpenAlex uses cursor paging so large windows no
  longer stop at 10,000 works. Without a key the job falls back to basic paging and that limit.
- research-digest reported gaps for `arxiv cs.LG` (2026-10-26 run) and `preprints`
  (2026-11-02 run); World paper counts for those weeks carry the gap mark.
- Form D does not name investors. Director addresses stand in for investor locations, so
  capital arcs are rare in a short window.
- Company rounds exclude funds and financial vehicles by entity type and industry. A limited
  partnership or company with industry `Other` still counts as a company: BRIDGER HOLDINGS, LP
  ($447M) is the largest round in the window.
- `SEC_USER_AGENT` and `OPENALEX_API_KEY` are read from `$XDG_CONFIG_HOME/region-atlas/env`, so a scheduled task
  needs no environment of its own.
- New preprints lack OpenAlex affiliations for days to weeks, so digest highlight cards gain
  places only on later scans; 9 of 79 have places today.
- Profile "prev" values show as n/a when a source behind the place was not ingested for the
  whole previous window; today that holds for research (OpenAlex starts 2026-10-20) and capital.
- Grants are attributed only to the four US hubs; NIH and NSF awards to other hubs are rare.
- The topic tree maps OpenAlex subfields and selected topics; works outside the mapped
  subfields are out of scope by design.
