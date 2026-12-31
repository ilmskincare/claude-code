# The asymmetric penalty: which reading is implemented

Specification section 6.5, item 5 reads:

> **Asymmetric penalty:** a hypothesis requiring a tester to share *more* than
> observed is penalised substantially more heavily than one requiring less.
> Under-sharing is common and stochastic; over-sharing is not.

The mechanical instruction and the justification pull in opposite directions,
so this is written down rather than resolved silently.

## The ambiguity

**The mechanical instruction** is unambiguous: where a hypothesis predicts more
sharing than was observed, penalise it hard. Call this *predicted above
observed*.

**The justification** then says under-sharing is common and stochastic. If
"under-sharing" means a tester sharing less than the hypothesis predicts, that
is the same case the sentence has just told us to punish, and the two halves
contradict each other.

## What is implemented

The mechanical instruction, because it is the operative rule and because it is
consistent with section 6.2:

| Case | Meaning | Penalty exponent |
|---|---|---|
| `PREDICTED_ABOVE_OBSERVED` | the hypothesis needs more sharing than was seen | 3.0 |
| `PREDICTED_BELOW_OBSERVED` | the hypothesis needs less sharing than was seen | 1.0 |

Section 6.2 says a hypothesis is never rejected merely because observed sharing
exceeds a single-path expectation, since in an endogamous population with
multiple relationships that is the modal case. Light-penalising
`PREDICTED_BELOW_OBSERVED` is exactly that instruction. Over-sharing has a ready
explanation in this population: another path nobody has found yet. Failing to
reach a predicted level has no such explanation, because endogamy inflates
sharing rather than suppressing it, so a shortfall is the harder observation to
explain away.

## How the penalty is applied

Each statistic yields a one-sided tail probability: below the distribution mean,
the probability of sharing that little or less; at or above it, the probability
of sharing that much or more. The tail is raised to the configured exponent.
A tail lies in [0, 1], so an exponent above 1 shrinks it and an exponent of 1
leaves it alone. The asymmetry is therefore a single pair of configured numbers,
not a branch in the code.

## The verdict thresholds are tail probabilities

`scoring.verdict_excluded_max_likelihood`, `scoring.verdict_consistent_min_likelihood`
and `scoring.component_veto` are compared with the tail BEFORE the exponent (and
with `tail_likelihood`, the likelihood rebuilt from those tails), never with the
penalised component. The exponent ranks; it does not decide the verdict.

They used to be compared with the penalised figure, and the numbers did not
survive that. With exponent 3 and a threshold of 0.02, every shortfall in the
lowest 27.1 per cent of its own distribution fell under the veto
(0.271 ** 3 = 0.02) and the hypothesis was EXCLUDED; the best any below-mean
observation could score was 0.5 ** 3 = 0.125, under the 0.20 needed for
CONSISTENT. Drawing observations from the reference distribution of the TRUE
relationship, 27 to 48 per cent were EXCLUDED on the table backend and 21 to 41
per cent on the gene drop. On the tail scale a true hypothesis is excluded on a
shortfall about `verdict_excluded_max_likelihood` of the time per statistic
scored (`tests/test_validation_fixes.py` draws from the distribution and
asserts it).

What this does not change: the component, the likelihood, the rank and the
probability column are the penalised figures they always were. An observation
just under a mean still scores a quarter of one just over it, so the RANKING
still leans toward the more distant of two neighbouring relationships (270 cM
with a 48 cM longest segment sits on the second-cousin mean and ranks 2C1R
first). That is the asymmetry as specified, pinned by
`test_the_asymmetry_holds_all_the_way_out_to_the_published_bounds`, and it is
OPEN for an owner decision: ranking on a symmetric or density-based figure and
keeping the asymmetry for the verdict alone is the alternative. Both figures
are written to `hypotheses.csv` (`likelihood`, `tail_likelihood`, `tail_total`,
`tail_longest`) so either reading can be made from the output.

On the excess side the exponent is 1, the two scales are the same number, and
nothing below is affected.

## At and beyond the published bounds

A tail of exactly zero means the observation lies at or beyond a published
bound for the path model. The two bounds are not treated alike, because the two
observations do not mean the same thing.

**Shortfall: at or below the published minimum.** The component is reported as
zero and the hypothesis is EXCLUDED, with the range it was excluded against
printed on the row. (A row built on fewer than `scoring.hard_bounds_min_n`
submissions is the exception: its minimum is the smallest of a handful, so the
tail is held at `1 / (n + 1)`; see docs/deviations.md section 5.) It is not nudged to a small positive number to keep a
hypothesis alive. Endogamy and undiscovered paths add sharing; nothing in this
population takes it away, so too little sharing has no explanation other than
the path model being wrong.

**Excess: at or beyond the published maximum.** The component is not zero. It
is floored at `scoring.oversharing_component_floor` (shipped as 0.05). Two
parts of the specification require this:

* section 6.2: a hypothesis is never rejected merely because observed sharing
  exceeds expectation, since in an endogamous population with multiple
  relationships that is the modal case;
* section 6.5 item 5: a shortfall is penalised far more heavily than an excess,
  because background relatedness only ever adds.

Before this rule, the min/mean/max CDF returned exactly 1.0 at the published
maximum, the upper tail was exactly 0.0, and an excess was scored 0.0 and
EXCLUDED exactly as a shortfall is. The asymmetry held everywhere inside the
range and vanished at the bounds, which is where verdicts are decided.

A floored row is marked, and three rules follow from the mark:

1. **It is recorded.** The row carries `excess_floored_total` /
   `excess_floored_longest`, a note coded `OVERSHARING_FLOORED` naming the
   published maximum that was reached or exceeded, and the `excess_floored`
   and `tester_note` columns of `hypotheses.csv`. The audit log carries the
   same flags.
2. **The component veto does not fire on it.** The veto exists so that one
   statistic the path model cannot produce is not outvoted by another it can.
   An excess is not such a statistic. A floored component is never the one
   that vetoes, whatever the floor and `scoring.component_veto` are set to.
   The veto still applies to the other statistic on the same row: an excess on
   the total does not shelter a near-impossible longest segment.
3. **The verdict is capped.** The floor is a configured number, not a measured
   tail probability, so it cannot be evidence FOR the hypothesis. A hypothesis
   with any floored excess component can never read CONSISTENT on that
   evidence: its verdict is capped at `scoring.oversharing_verdict_cap`
   (shipped as `STRAINED`, the only verdict that is neither CONSISTENT nor
   EXCLUDED; any other value is refused).

The floor needs no sample size. A blended multi-path row, whose `n` is BLANK,
is floored the same way.

The floor may not exceed `0.5 ** penalty_predicted_below_observed`, the
component of an observation exactly at the mean; a larger value is refused,
because an excess would then score better than a perfect fit.

## No exclusion on an excess, anywhere on the excess side

Section 6.2 is enforced at the verdict for every excess, not only one at or
beyond the published maximum. Each row carries `score_excluding_excess`: the
same score with every component on the excess side (`PREDICTED_BELOW_OBSERVED`,
floored or a measured tail) replaced by the component that statistic earns
exactly AT THE MEAN, and exempt from the veto. The likelihood is computed a
second time from those. Where the hypothesis is under the exclusion threshold
as scored but not with the excess set aside, the verdict is
`scoring.oversharing_verdict_cap`, not EXCLUDED, and the reason names the
testers whose excess made the difference.

"Set aside" means "taken at the mean", not "counted as certain". An earlier
version substituted 1.0, which no in-range observation can earn (the best is
the at-mean component, 0.5 with the shipped exponent). A tester sharing three
times the published maximum then counted as stronger support than one sitting
exactly on the mean, could lift a hypothesis out of EXCLUDED that the perfect
tester left there, and was named as the cause of an exclusion that was really
another tester's shortfall. Now an excess never yields a better verdict than
the same tester at the mean, and where the exclusion stands with the excess
set aside the reason says the excess is not the cause.

A real shortfall or a vetoed shortfall component elsewhere on the same
hypothesis still excludes it: an excess on the total does not shelter a
near-impossible longest segment.

### What still differs just inside the published maximum

The SCORE is not changed by the rule above. The floor applies only at or beyond
the published maximum. Just inside it the component is still the measured
tail, which can be far smaller than the floor, falls under
`scoring.component_veto`, and stands alone as the row's score. With the shipped
table and configuration, a second-cousin tester (total 6.8 / 272.04 / 698 cM)
with an ordinary longest segment scores:

| observed total | component | row score | verdict |
|---|---|---|---|
| 655.40 cM | 0.0500 (tail) | 0.2506 | CONSISTENT |
| 685.22 cM | 0.0150 (tail, vetoed) | 0.0150 | STRAINED (was EXCLUDED) |
| 697.50 cM | 0.0006 (tail, vetoed) | 0.0006 | STRAINED (was EXCLUDED) |
| 698.00 cM | 0.0500 (floor) | 0.2506 | STRAINED |
| 898.00 cM | 0.0500 (floor) | 0.2506 | STRAINED |

The verdict no longer improves as sharing rises and is never EXCLUDED on the
excess alone. The likelihood, and so the rank and the probability among the
hypotheses supplied, still drops towards the maximum and jumps back up at it.
That discontinuity is OPEN and needs an owner decision: the consistent
alternatives are to floor the whole excess side at
`max(tail ** penalty, floor)`, or to exempt every excess-side component from
the veto. The first changes the component values that
`test_the_asymmetry_holds_all_the_way_out_to_the_published_bounds` asserts
(0.02 and 0.001 just inside the maximum); both raise the likelihood of a
hypothesis whose tester shares far more than it predicts, which the veto was
introduced to prevent (600 cM against a fourth-cousin mean of 52.76 cM came out
0.2444 CONSISTENT without it).

## Simulated distributions have no bounds

Everything above about "the published minimum" and "the published maximum"
applies to distributions a source published (the table backend). A simulated
distribution (the exploratory gene drop, `EmpiricalDistribution`) has a
smallest and a largest replicate, and those depend on how many replicates were
run and on the seed: with one seed, first cousins simulated 50 times ranged
585-1,092 cM and simulated 2,000 times ranged 413-1,353 cM. Treating them as
bounds made the same observation fatal, floored or ordinary depending on the
replicate count, and let a larger simulation turn a STRAINED excess into
EXCLUDED. On a simulated row therefore:

* both tails are the empirical `(k + 1) / (n + 1)`, `k` being the replicates at
  least as extreme as the observation. It is never zero: `n` replicates cannot
  show a probability below `1 / (n + 1)`;
* a **shortfall** is never the fatal 0.0. Below every replicate its component
  is `(1 / (n + 1)) ** penalty`, the least the replicates can show, which with
  the shipped exponent is still far under the exclusion threshold;
* an **excess** component is `max(tail ** penalty, floor)` over the whole
  excess side. Where the floor applies the row is flagged and noted
  `OVERSHARING_FLOORED` exactly as above, the veto does not fire on it and the
  verdict is capped. The note gives the empirical tail and "the simulated
  maximum of N replicates", and says it is a sample extreme and not a bound;
  it never says "published";
* a lower tail that lies inside the point mass at zero is BLANK
  (`ZERO_INFLATED`), not a probability: see docs/deviations.md.

The gene drop simulates unrelated founders, so its distributions are the
pedigree component alone. Sharing above them is what endogamy is expected to
produce, which is a further reason an excess on that backend is floored
everywhere and never excludes.

The Ped-sim wrapper (`SimulateBackend`), when Ped-sim is installed, still
summarises its totals as min/mean/max and is scored as if those were bounds.
It cannot be exercised here (Ped-sim is absent) and was left as it was.

```yaml
scoring:
  oversharing_component_floor: 0.05
  oversharing_verdict_cap: STRAINED
```

## Reversing it

Both exponents are configuration:

```yaml
scoring:
  penalty_predicted_above_observed: 3.0
  penalty_predicted_below_observed: 1.0
```

Swap them to implement the other reading. No code changes, and
`test_reversing_the_asymmetry_needs_no_code_change` asserts that the swap takes
effect. Every scored row records `direction_total`, `direction_longest` and
`penalty_exponent`, so which rule produced a given verdict is readable from the
output rather than inferred from the configuration.
