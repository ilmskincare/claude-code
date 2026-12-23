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

A tail of exactly zero means the observation lies outside the published range
for the path model. It is reported as zero and the hypothesis is excluded, with
the range it was excluded against printed on the row. It is not nudged to a
small positive number to keep a hypothesis alive.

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
