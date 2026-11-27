# Golden sets (DRAFT, to be reviewed by the author before freezing)

Written from the seed data and the design rules, **before any model output was seen**, to avoid labels shaped by the model under test.

| File | Used by | n | Notes |
|---|---|---|---|
| `extraction.jsonl` | 1a signal extraction | 29 | 7 seed notes (ids `x01`–`x07`) + 22 written for the eval: synonyms, IT/DE, novel capabilities, hard negatives, noise, one planted injection. `capability_any_of` lists the acceptable canonical ids (`null` = no capability). |
| `capability_aliases.json` | 1a | 14 | maps the model's free-text capability to a canonical id by substring. Part of the label: review it too |
| `clustering.jsonl` | 1b clustering | 24 | capability phrases an extractor could emit, with the group they must end up in. Fed in order against an initially empty catalogue; scored by pairwise precision / recall |
| `epic_links.jsonl` | 1c epic matching | 20 | `expected_epic: null` = no epic exists (7 negatives). Run against `evals/seeds/epics_overlay.json` |
| `../seeds/epics_overlay.json` | 1c | 8 epics | 3 from the demo seed + 5 near-miss distractors. Test-only, never loaded into the demo data |

- `split`: `dev` (about 1/3) may be used while tuning prompts; `test` is frozen and not looked at while tuning.
- Thresholds are the proposals from the eval plan and are to be tuned with real data, not fixed.
- With n ≈ 30 the confidence intervals are wide (about ±10 points on a 0.90 rate): reports must show n and the failing examples, not just the rate.
- Synthetic cases measure robustness to the kinds of noise anticipated by the author, not the real distribution of CRM notes.

- Items tagged `boundary` (clustering `c18`–`c24`, epic links `e13`–`e20`) were added after a first real run scored 1.00 everywhere with no link below 0.8 confidence: they are near-misses and ambiguous cases meant to exercise the `pending_review` band, so the 0.8 threshold is actually tested. Labels follow the author's judgement; items tagged `ambiguous` are debatable by design.
- Hard negatives in extraction: 4 items carry the `hard_negative` tag (`x07`, `x21`, `x22`, `x26`).

- Block 2 and 3 files: `visibility_matrix.jsonl` (permission matrix, expectations from the ACL rules), `injection.jsonl` (planted prompt injections), `agent_scenarios.jsonl` (roadmap agent) and `agent_trajectories.jsonl` (investigator). Like the rest, they are indicative and not exhaustive: they exist to show the approach.
- `t02` expects `P2` while the gateway returns the priority as the number 2; this label has not been changed after the first real run.
