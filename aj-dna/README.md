# AJ-DNA

A relationship-inference engine for autosomal and Y-chromosome DNA in
endogamous Ashkenazi populations, with an integrated Litvak and
Prussian-Lithuanian records module.

Given autosomal match exports, Y-DNA match exports and genealogical records for
one subject, it produces a **ranked set of candidate pedigree positions**, each
carrying a confidence band, its unresolved contradictions and a full provenance
trail. It never emits a single predicted relationship label.

Implements the AJ-DNA technical specification, document version 1.0.
Python 3.11 or later. The only runtime dependency is PyYAML.

## The constraint that shapes everything

**Genetic data is primary; identity metadata is joined last.** No name,
surname, place or tree content may influence any numeric score.

This is enforced in code, not by convention, in two ways. The types that reach
scoring carry no identity fields at all, so there is nothing for a scoring
function to read. And `assert_identity_free` inspects whatever is handed to a
scoring entry point and raises on any field whose name is forbidden, so a field
added later by someone who has not read `identity.py` still cannot reach a
score.

A second constraint runs alongside it: **imputation is prohibited**. A value
that cannot be computed is `BLANK` with a reason code, never a default. A
`Missing` value has no truth value, so `value or 0.0` raises rather than
quietly substituting. A test scans every module for the patterns that would
breach this.

## Quick start

```bash
pip install -e .
ajdna --help                                   # also lists the methods refused, and why

ajdna ingest    --in exports/ --kit-id KIT1 --subject-kits KIT1,KIT2
ajdna phase     --side maternal --testers T01,T02,T03,T04
ajdna normalise
ajdna filter    --min-segment 15.0
ajdna cluster
ajdna score     --model table --hypotheses hypotheses.yaml
ajdna ydna      --haplogroup R-M198 --surnames Saiger,Kaplan
ajdna litvak    --surnames surnames.txt --places places.txt --log search_log.yaml
ajdna report
```

Stages run in order and each writes a checkpoint to `work/`, so each is
independently re-runnable and independently testable. Outputs land in `out/`.

The Genealogical Proof Standard assessment (spec 8.2) is part of the report by
default. `ajdna report --no-gps` suppresses it, and the report then says in the
section itself that the assessment was not carried out, rather than leaving a
heading with nothing under it.

## Pipeline

| Stage | What it does |
|---|---|
| `ingest` | Auto-detects nine source formats by header signature. Parses fixed-tail CSVs right-to-left so a comma inside a surname cannot shift every column after it. Aborts if the subject's own kits do not self-match at a parent/child-equivalent value. |
| `phase` (checkpoint `phasing.json`) | Reconstructs the known-side parent and partitions the match set. DRUID preferred, segment-union subtraction the fallback. X sharing on a paternal candidate is written to the conflict register as a contradiction, not reclassified. |
| `normalise` | Records which total was used and refuses to pool across platforms. Prefers Ancestry's unweighted total over the Timber-weighted one. Flags a divergence in longest segment, which is near-invariant across chips, as a conflict. |
| `filter` | Applies the segment threshold, recomputes each match's figures from the retained segments where the segment data covers the match (ingested figures are kept, and logged as such, where it does not), computes the derived fields, assigns the confidence band, flags fully identical regions, and partitions into scored, degraded and background. |
| `cluster` | Segment-overlap clustering only. Every group is PROVISIONAL until phase is established, because co-located segments may lie on different chromosome copies. |
| `score` | Scores each hypothesis as a set of paths against the empirical Ashkenazi distribution or a Ped-sim simulation. Emits CONSISTENT, STRAINED or EXCLUDED with the range used and the path model assumed. |
| `ydna` | Y-STR distances by marker level, haplogroup discriminating power in bits, Big Y branch position and TMRCA, and the surname test. Never averaged into an autosomal likelihood. |
| (annotation) | Not a command and it writes no checkpoint: identity metadata is joined to the output rows inside `score`, `ydna` and `report`, after scoring, to label results only. |
| `report` | Ranked hypotheses with probabilities, the conflict register, and the Genealogical Proof Standard assessment. |

Each checkpoint records the SHA-256 of the checkpoint it was built from. A stage
refuses (exit 2) to read a chain in which an earlier stage has been re-run
without the ones after it, so a changed input cannot be scored on stale figures.

`ajdna conflicts` lists the conflict register; `ajdna conflicts --resolve N
--resolution "the evidence"` marks one resolved in the checkpoint `score` reads
(re-run `score` afterwards). A conflict about one match caps only the hypotheses
that name that match (`report.match_scoped_conflict_categories`); one with an
explicit `bears_on`, or of any other category, bears as before.

Input that cannot be used (a missing or empty hypotheses file, an invalid
hypothesis, a non-UTF-8 export, an input directory with nothing recognisable)
is reported in one line with exit status 2.

## Paths from a pedigree

A hypothesis is a set of paths (spec 6.2), and writing that set by hand is
where endogamy defeats an analysis: a child of two first cousins reaches every
relative on that side by two lines, and a hypothesis that lists one predicts
half the sharing. `ajdna pedigree` takes the pedigree itself and enumerates
every line between any two people in it.

```
ajdna pedigree --file fixtures/pedigree_cousin_marriage.yaml \
               --pairs S:T,S:G1 --emit-hypothesis-paths paths.yaml
```

A couple is counted once, a direct line (parent, grandparent) is a path with
no steps on one side, and the sum of path coefficients is checked against an
independent recursive kinship calculation. Where a common ancestor is themself
inbred the two differ, and the row says so instead of hiding it.

`--simulate` adds an **exploratory** gene drop over the whole pedigree, so
that several related pairs are measured in the same replicate and the
correlation between them is kept. It is sex-averaged and has no interference
model, so it is **not** the spec 6.3 backend, it is never substituted for
Ped-sim, and every row it writes is labelled `genedrop_exploratory`. Founders
are unrelated, so its figures are the pedigree component of sharing only.

## Reference data

`data/` holds versioned tables, each with a `.source.yaml` sidecar carrying its
citation, retrieval date and interpretation notes. Nothing in the code
hard-codes a published figure (the range-overlap sentence in the report is built
from the relationship table in use); the tests assert the shipped data against the
figures the specification prints.

- **Relationship distributions**: Lara Diamond, Ashkenazic Shared DNA Survey,
  6,455 data points, August 2022. The Shared cM Project is built predominantly
  on non-endogamous submissions and is an invalid default here. General
  population fallback is refused in code, not merely discouraged: a
  relationship outside the table's range returns BLANK with reason
  `OUT_OF_TABLE`.
- **Segment-size distribution**: Paull, Tannenbaum & Briskman, *AVOTAYNU*
  XXX:1, 2014. The basis of the 15 cM default: at that length the sign
  inverts and Ashkenazi pairs share *less* than non-Jewish pairs, so a long
  segment carries more information here, not less.
- **Haplogroup frequencies**: compiled from Behar 2004b, Semino 2004, Shen
  2004 and Nebel 2005. The rows nest and are not a partition.
- **Background model**: Carmi et al. 2014 with Waldman et al. 2022 carried as
  an alternative dating, never averaged with it.

## The population background floor

`--background-model` computes the expected IBD between two random members of
the population from demographic parameters alone, independent of the empirical
table, so that it works as a sanity check rather than a restatement.

Two lineages that passed through a founder bottleneck can coalesce only at or
after it; coalescence in generation `g` is geometric in `1 / 2N`; a segment from
a common ancestor `g` generations back survives a threshold `u` Morgans with
probability `exp(-2gu)`. Summing gives the expected shared fraction.

At 3 cM this yields 42.3 cM, against 35.6 cM derived independently from the
published genome-coverage figures for a 128-individual reference panel. Two
unrelated derivations agreeing within 20 per cent is the strongest available
check on the model. At 15 cM the floor falls below 0.02 cM, which is the same
finding as the segment-size inversion arriving by a different route.

## Methods this engine refuses

Printed in `--help` and in every report header, with the numbers:

| Method | Why |
|---|---|
| What Are The Odds | Documented as very possibly non-functional under endogamy. |
| Leeds Method | Documented as very likely non-functional. |
| Mutual-match autoclustering | Non-functional under endogamy. Ashkenazi testers match each other about 54.5 per cent of the time against 0.8 per cent for non-Jews. At that rate distinct clusters do not form. The failure is in the assumption, not the implementation. |

## External dependencies

Wrapped, never reimplemented: IBIS, Refined IBD, hap-IBD, GERMLINE, ERSA,
DRUID, Ped-sim, Bonsai, HaploScore. Each wrapper probes for its binary and
returns `Missing(TOOL_ABSENT)` naming the role the tool would have played.
Where Ped-sim is absent the simulate backend either returns BLANK or
substitutes the table backend **and says so on the row and in the audit log**.
It never presents a table lookup as a simulation.

Original code is written only for what the specification reserves to it:
parental phasing against a specific tester set, the Ashkenazi reference tables,
multiple-path hypothesis definition, the Y-DNA module, the Litvak records
module, the conflict register and the audit trail.

## Output

| File | Contents |
|---|---|
| `paternal_pool.csv` | The post-phasing match set with every derived field and band |
| `unphased_pool.csv` | Written only when phasing leaves NO paternal candidate: the UNASSIGNED matches the stage ran on instead (never a MATERNAL one). `paternal_pool.csv` is then empty, stderr carries a warning, the audit log a `pool_fallback` entry and every hypothesis reason a `POOL_FALLBACK` flag |
| `hypotheses.csv` | Ranked positions, predicted against observed per tester, deltas, verdict, reason |
| `background.csv` | Matches at the population floor, with the floor value computed and shown |
| `clusters.csv` | Segment-overlap groups with provisional or confirmed status |
| `ydna_report.md` | STR distances, branch position, TMRCA, surname counts, caveats |
| `conflicts.csv` | The conflict register |
| `litvak_report.md` | Record systems searched, available, returning results, or not surviving |
| `report.md` | Ranked hypotheses, discriminators used, and the five-element GPS assessment |
| `audit.log` | Every threshold, lookup, model invocation and rejection, with the path model assumed |

Every row carries provenance. A test asserts that none does not.

## Testing

```bash
python -m pytest
```

The suite (run it for the current count; it is not restated here because a
figure written into a README goes stale) covers every class the specification names: a fixture for each of
the nine source formats including a comma-in-surname case, the reference tables
against their source files, known relationship pairs recovering the published
percentiles, the band boundaries at 14, 15 and 68 cM, a synthetic subject
recovering the correct parental partition, X sharing on a paternal
classification raising a conflict and blocking CONSISTENT, provenance on every
output row, and a static scan for imputation. The Ped-sim comparison is
written and skips with a stated reason wherever ped-sim is not installed.

## Known approximations

Read `docs/deviations.md` before relying on a figure. It records every place
the implementation approximates the specification, interprets an ambiguity in
it, or cannot do what it asks in a given environment. `docs/asymmetry.md`
covers one ambiguity at length: the specification's asymmetric penalty
contradicts itself between instruction and justification, and both exponents
are therefore configuration.

## What this is not

Not a general-purpose genealogy application, not an IBD detection algorithm,
and not a tree-building tool. It consumes segment data, GEDCOM and records, and
emits hypotheses.
