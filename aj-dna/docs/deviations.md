# Deviations, approximations and interpretation calls

Everything here is a place where the implementation either approximates the
specification, interprets an ambiguity, or cannot do what the specification
asks in this environment. Each is visible in the output as well as recorded
here, so no reader of a report has to come looking for this file.

## 1. The asymmetric penalty is ambiguous in the specification

Section 6.5 item 5 contradicts itself between instruction and justification.
The mechanical instruction is implemented and both exponents are configuration.
See `asymmetry.md`.

## 2. The empirical table already contains endogamic sharing

Section 6.1 gives the analytic expectation as

```
expected_cm = sum over paths (coefficient x 6800) + endogamy_baseline
```

The Ashkenazic Shared DNA Survey is an empirical Ashkenazi table, so endogamic
sharing is already inside its figures. Adding the computed background baseline
on top of a table lookup would count it twice.

**Implemented:** the `table` backend scores against the empirical distribution
with no baseline added. The analytic expectation, baseline included, is
computed and printed on every row as `analytic_expected_cm` for comparison; it
is never the figure scored against.

Which baseline that is, is configuration: `scoring.analytic_baseline`.

| Value | Baseline | With the shipped table |
|---|---|---|
| `survey_residual` (shipped) | published mean minus `coefficient x genome`, averaged over the rows at or below `scoring.endogamy_residual_max_coefficient` | about 52.8 cM |
| `coalescent_floor` | the background model's floor at `filter.min_segment_cm` | about 0.02 cM at 15 cM |
| `none` | nothing | 0 |

The value in force is written to the audit log as an `analytic_baseline` entry.
Until this was made explicit the score command passed the coalescent floor,
so the printed analytic expectation was in effect the pedigree term alone.
First cousins show the size of the difference: the pedigree term is 850 cM,
the analytic expectation with the fitted baseline is about 903 cM, and the
survey mean is 922.24 cM.

No backend adds a baseline to a distribution:

- `table` must not, for the reason above.
- `simulate` (Ped-sim) models pedigree paths only and returns its empirical
  distribution as it is. An earlier version of this section said the baseline
  was added to its output; `SimulateBackend.distributions` has never done so.
  Its figures are therefore the pedigree component alone and sit below what a
  match list reports for an Ashkenazi pair.
- The exploratory gene drop (`pedigree --simulate`) also simulates unrelated
  founders. The pedigree command reports the fitted survey residual beside its
  figures, in the `endogamy_baseline_cm` and `*_with_background_cm` columns,
  and leaves the simulated columns as simulated.

## 3. The path coefficient is degenerate across relationships

A coefficient of `2 ** (1 - (g1 + g2))` does not identify a relationship.
A second cousin (3 + 3) and a first cousin twice removed (2 + 4) both give
0.03125, but the survey records materially different distributions for them:
272.04 cM mean against 248.93, and 48.62 cM longest against 44.96.

**Implemented:** a single-path hypothesis is looked up by its generation pair,
not by its coefficient, so each relationship reads its own row. Coefficient
interpolation is used only where the table holds no row for the pair.

## 4. Multiple paths are read at an equivalent single-path position

Where a hypothesis has several paths, their coefficients are summed and the
table is read at the equivalent single-path position. This avoids counting the
endogamic baseline once per path, but it understates the variance that several
independent paths produce.

Ped-sim handles multiple paths, pedigree collapse and removal exactly, and is
the correct instrument wherever a pedigree is available. Every affected row
carries `[equivalent single path for N paths]` in its relationship label, and
the audit log carries a `multi_path_approximation` entry.

## 5. The published distributions are summarised, not full densities

The survey publishes minimum, maximum and mean per relationship. The CDF used
is piecewise linear through `(min, 0)`, `(mean, 0.5)` and `(max, 1)`. Every row
records `approximation: piecewise_linear_min_mean_max`. A real density would
need the underlying submissions, which the survey does not publish.

**Known consequence, OPEN.** The published minimum and maximum are single
most-extreme submissions, several of them plainly not the stated relationship
(a 1C1R maximum of 1,878 cM is above the 1C maximum; a full-sibling maximum of
3,866 cM is above the genome; a 2C longest segment of 423 cM is longer than any
chromosome). A CDF drawn straight through them is far too flat: at the value
that is the true 1 per cent point of a gene drop shifted to the survey mean,
this CDF gives a tail of 0.30 to 0.45 (1C1R upper 0.39 at 791 cM, 4C upper 0.45
at 111 cM, 1C lower 0.30 at 580 cM). The table backend therefore has little
power to tell a typical value from an extreme one, and with the verdict now
decided on calibrated tails (docs/asymmetry.md) it excludes on a shortfall
only close to the published minimum. Replacing the shape (the gene-drop
distribution shifted to the survey mean, or the published range clamped to
simulated percentiles) is the fix; it changes the CDF that
`test_the_published_mean_sits_at_the_median`,
`test_the_published_extremes_sit_at_the_ends` and the worked tables in
docs/asymmetry.md pin, so it needs an owner decision and is not made here.
Where a pedigree is available, `scoring.GeneDropBackend` scores from simulated
replicates and does not have this problem.

**Small rows.** A minimum that is the smallest of nine submissions is not a
bound: about one genuine great-grandparent pair in eight falls under it. For a
row with fewer than `scoring.hard_bounds_min_n` submissions a shortfall tail is
held at the resolution limit `1 / (n + 1)` and never scores the fatal 0.0; the
row carries a `SMALL_SAMPLE_BOUND` note. Larger rows, and interpolated rows
with no `n`, keep the published minimum as a hard bound.

## 6. The segment-size inversion point needs a tolerance

Section 5.2 states that the sign inverts at 15 cM. In the shipped table the
12 to 15 cM band already carries a delta of **-0.1 cM**, which is within
rounding of zero rather than a real inversion. `sign_inverts_at_cm` therefore
takes a tolerance, defaulting to 0.5 cM, which returns the 15 cM boundary the
specification names. Call it with `tolerance_cm=0` to see the 12 cM band.

## 7. The 3 to 8 cM share is 96.15 per cent, not 96.3

Section 5.2 states that the 3 to 8 cM bands account for 96.3 per cent of the
difference in mean shared DNA. The published band figures, rounded as they are
printed, give `(19.4 + 15.6) / 36.4 = 96.15 per cent`. The published figure is
recorded in the source sidecar and the test asserts agreement to within one
percentage point rather than asserting the rounded figure exactly.

## 8. The haplogroup frequency rows are not a partition

R1a1, R1b and G2 nest inside R and G, and the compilation omits minor
haplogroups, so the frequencies sum to more than 1. They are never treated as
exclusive categories, and the test asserts the sum exceeds 1 so that nobody
later "fixes" the data by normalising it.

## 9. No external dependency is installed in this environment

IBIS, Refined IBD, hap-IBD, GERMLINE, ERSA, DRUID, Ped-sim, Bonsai and
HaploScore are all wrapped and none is present here. Each wrapper probes for its
binary and returns `Missing(TOOL_ABSENT)` with the role the tool would have
played. Consequences:

- **Phasing** falls back to segment-union subtraction, which the specification
  names as the fallback. The fallback is recorded in the audit log with a note
  that it is not a reimplementation of DRUID.
- **The simulate backend** either returns BLANK with reason `TOOL_ABSENT`, or
  substitutes the table backend and records `backend_substitution` in the audit
  log and `[table backend substituted for simulate]` on the row. It never
  presents a table lookup as a simulation.
- **Segment quality** is BLANK where HaploScore would have scored it, and the
  section 5.4 bands carry the whole burden of excluding noise.
- `test_pedsim_output_matches_the_analytic_expectation` is written and skips
  with a stated reason here. It runs wherever ped-sim is on the PATH.

## 10. The Litvak module tracks search state rather than querying archives

Section 12.4 forbids network access at run time, so the module cannot query the
All Lithuania Database or any archive catalogue. It holds the record-system
inventory as reference data and reconciles a search log the researcher
maintains. Everything not in that log stands at NOT DONE, which is reported as
distinct from NO RESULT and from NOT AVAILABLE.

## 11. numpy, pandas and scipy are declared but unused

Section 12.4 names them as runtime constraints. The engine imports none of
them: every computation is exact arithmetic over small tables, and scipy is not
installed in this environment at all. They are declared as the optional
`analysis` extra rather than as dependencies, because declaring a dependency the
code does not import would be a false statement about the package.

## 12. Doubled-consonant folding is off by default

Section 9.2 lists the folds to apply. Doubled consonants vary freely in
transliteration (Hoffmann against Hofman) but the specification does not name
that fold, so `annotate.collapse_doubled_consonants` exists and defaults to
false. Turning it on is a deliberate act, not a silent change to specified
behaviour.

## 13. The X filter as specified applies to a male subject

Section 4.2 derives the contradiction from a male subject's X inheritance. For a
female subject the inference does not hold, so `--subject-female` disables the
filter and the audit log records `x_filter: NOT_APPLICABLE` with the reason,
rather than applying a rule outside its domain.

## 14. The report emits the GPS assessment by default

Section 8.2 requires the five-element Genealogical Proof Standard assessment, so
`ajdna report` emits it without being asked. `--no-gps` suppresses it, and the
section then states that the assessment was not carried out rather than standing
empty: an empty heading reads as "assessed, nothing to report", which is a
different claim from "not assessed", and section 10's vocabulary distinguishes
the two everywhere else.

## 15. The filter rebuilds a match's figures only where its segments are the whole match

The segment threshold is applied to segment rows. A match's total, longest
segment, segment count, mean segment and FIR figures then have to describe the
segments that were kept, or the threshold is logged as applied while the total
it was applied to is unchanged. But a one-to-one comparison or a partial
browser export lists some of a match's segments, and their sum is a sum of the
file, not a total (spec 3.3).

**Implemented:** the figures are recomputed from the retained autosomal
segments where the segment data covers the match, which means either
`ingest.segment_files_are_complete` is true or the number of autosomal
segments supplied equals the segment count the platform reported. Otherwise
the ingested figures are kept, unscreened. The second test is an
interpretation; the first is the operator's statement. Each match gets a
`filter_derivation` audit entry naming the basis (`retained_segments` or
`ingested`), the reason code where the ingested figures stand, and the figures
before and after. A recomputed match carries
`total_cm_used = retained_segments_min_<threshold>cM`.

A recomputed total stands at the filter threshold. The survey table it is then
scored against was collected at vendor thresholds, so the two sides of that
comparison are not on the same footing, and the observed side is now the lower
of the two. Such a row is scored and carries a `RETAINED_SEGMENT_TOTAL` note
saying so; it is not refused.

The count-agreement test is not allowed to overwrite a total it contradicts.
Where the counts agree but the stated total and the sum of the supplied
segments differ by more than `ingest.total_segment_sum_tolerance_fraction` of
the larger (a row stating 250 cM in one segment beside one 45 cM segment), a
`TOTAL_DISAGREES_WITH_SEGMENT_SUM` conflict is registered against that match and
the stated figures are kept. The tolerance ships loose (0.35): with the counts
agreeing the two ought to agree to rounding, and it should be tightened where
the exports allow.

A match with segments, none of them autosomal, whose stated total is no more
than its X sharing has no measured autosomal sharing. It is set aside
(`X_ONLY_MATCH` conflict, audit rejection, `total_cm_used =
x_only_no_autosomal_sharing`), not banded on its X figures and not scored.

## 16. The cross-platform guard is applied to what a hypothesis combines

Spec 4.3: platform totals are never pooled. `score_hypothesis` raises
`CrossPlatformPooling` when the testers one hypothesis names, and which are
present and scored, come from more than one platform, unless
`normalise.allow_cross_platform_pooling` is set. The score command reports it
and exits non-zero without writing a checkpoint.

It is deliberately not applied to the whole pool, nor to segment-overlap
clustering. A dataset routinely holds several platforms' match lists, and the
shipped example forms a co-location group from segments of two platforms;
guarding either would abort every multi-platform run at the default setting.
Whether a cross-platform segment group counts as pooling is an open
interpretation: a group's `total_cm` is a sum of member segment lengths, which
the spec treats as near-invariant across chips, not a sum of match totals.
A cross-pair figure (two people other than the subject) carries no platform of
its own and is not checked.

## An exploratory gene drop sits beside, not in place of, Ped-sim

Spec 6.3 makes Ped-sim with sex-specific maps and an interference model
mandatory for simulation, and spec 11 says external tools are wrapped, not
reimplemented. `src/ajdna/genedrop.py` is a plain gene drop on a sex-averaged
map without interference. It is a deviation and is kept separate for that
reason:

* from the command line it is reached only through `ajdna pedigree --simulate`,
  never through `score --model simulate`. Where Ped-sim is absent that command
  substitutes the TABLE backend, never this one: every affected row reads
  `simulate->table`, the audit log carries a `backend_substitution` entry, and
  the console line says "table (requested simulate; substituted)". Only a
  `SimulateBackend` built with no fallback returns BLANK (`TOOL_ABSENT`);
* in code it can score a tester through `scoring.GeneDropBackend`, a separately
  named backend that `make_backend` does not construct and that the simulate
  backend never falls back to. It exists because the gene drop keeps the
  longest segment of every replicate, so the primary statistic of spec 4.3 gets
  an empirical distribution; the Ped-sim wrapper returns totals only and its
  longest-segment distribution is still BLANK. Rows it scores carry the
  backend name, the segment threshold the simulation counted above
  (`genedrop.min_segment_cm`) beside the observed platform's
  (`normalise.platform_min_segment_cm`), and a `SEGMENT_THRESHOLD_MISMATCH`
  note where the two differ;
* a row is scored only where the declared descent paths ARE the simulated
  pair. `GeneDropBackend` is handed the pedigree and compares the declared
  paths with the pedigree's own descent paths for that pair (generation counts
  and number of lines, in either orientation, merged into couples or not).
  Where they differ, or where no pedigree was handed over, the row is BLANK
  (`NOT_COMPUTABLE`) with both path sets named, and the hypothesis reason lists
  it under "Not scored". The result object does not carry its pedigree, so that
  the pedigree supplied is the one simulated is the caller's statement;
* its rows are scored from the replicates themselves
  (`reference.EmpiricalDistribution`), not from a min/mean/max summary of them.
  Tails are the Monte Carlo estimate `(k + 1) / (n + 1)`. The smallest and
  largest replicate are printed as the row's range but are sample extremes that
  move with the replicate count and the seed; they are never bounds (see
  docs/asymmetry.md, "Simulated distributions");
* replicates sharing nothing above the segment threshold are a point mass at
  zero. Where a statistic has one the row carries a `ZERO_INFLATED` note with
  its size, and the audit log `share_zero_total` / `share_zero_longest`. The
  lower tail is taken over all replicates, the zero mass included, and is not
  conditioned on the pair being a match. Where the only replicates at or below
  the observation are the zeros, the tail lies inside the point mass and is
  `Missing(ZERO_INFLATED)`: for the longest segment the primary statistic is
  BLANK and the total is scaled by `bands.degraded_weight`; for the total the
  row is not scored. This is the convention of `genedrop._quantile`;
* every result carries the backend name `genedrop_exploratory`, and the audit
  log records `spec_6_3_compliant: false` beside the seed and replicate count;
* its map and segment threshold are in `config.yaml` under `genedrop`.

What it is for is the joint distribution. Relatives who descend through one
of the subject's grandparents rise and fall together with the share of that
grandparent the subject happened to inherit (correlation about 0.5 between two
siblings of the grandparent in the tests). Scoring them as independent
observations counts that one draw several times and yields confident
probabilities the data do not support.
