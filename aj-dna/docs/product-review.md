# AJ-DNA: self-review and route to a sellable product

Written 22 December 2026, against commit `f855de4`. Every measurement below was
taken from this tree, not estimated. Currency is GBP.

## 1. What is actually good here

Three things in this build are genuinely differentiated, and they are the
things a product should be sold on.

**The proof-standard output.** No consumer DNA tool emits a Board for
Certification of Genealogists five-element assessment. Ancestry, MyHeritage and
23andMe emit a relationship guess; GEDmatch emits numbers. Emitting a structured
assessment, with the unsearched record systems named and the conflicts listed,
is the output a professional can put in front of a client, a solicitor or a
citizenship authority. That is a paid use case.

**Defensibility by construction.** The audit log, the provenance on every
figure, the reason code on every absence and the refusal to impute mean a
result can be reconstructed and challenged. For hobby use that is overhead. For
evidence it is the product.

**The identity firewall.** Scoring types carry no name, surname or place, and a
runtime assertion enforces it. This is both a correctness property and a
privacy story, and in this community privacy is not a nice-to-have.

Clustering also performs well and needs no work: 32,000 matches with 96,000
segments cluster in 1.2 seconds, scaling roughly linearly. I had assumed this
was the bottleneck. It measurably is not.

## 2. The blockers, worst first

### 2.1 The reference data was never retrieved (critical)

`data/ashkenazi_shared_dna_diamond_2022.source.yaml` states
`retrieved: "2026-12-22"` and `data_points: 6455`, and the engine refuses every
general-population fallback on the authority of that table. Nothing was
retrieved. This session had no network access to the published survey, so the
15 rows are a reconstruction, and no file in the tree says so.

The whole epistemic claim of the engine rests on those numbers, and the
numbers are unverified. Nothing else on this list matters until this is fixed.

- Add `verification: unverified` and a plain note to every sidecar that was not
  fetched from its source, and make `ReferenceSet.load` print a banner and the
  report carry a caveat while any table is unverified.
- Then obtain the real figures and diff them against what is here. Treat any
  row that moves as a defect with a regression test.
- The same applies to `segment_distribution_paull_2014.csv` and
  `haplogroup_frequency_ashkenazi.csv`.

### 2.2 Licence position (critical, commercial)

The code sits in a fork of `anthropics/claude-code`, whose `LICENSE.md` reads
"© Anthropic PBC. All rights reserved." A commercial product cannot ship from
that tree. AJ-DNA needs its own repository and its own licence before any
commercial work starts. This review belongs in that repository, not this one.

### 2.3 Third-party data rights (critical, commercial)

Two of the three reference tables are other people's published work: Lara
Diamond's volunteer-contributed survey, and the Paull, Tannenbaum and Briskman
table from AVOTAYNU. Citing a source permits discussion; it does not permit
redistribution inside a product sold for money. Before launch, either obtain
written permission, or replace the tables with figures collected from the
product's own consenting users, or compute against an API rather than shipping
the values. The endogamy-correct tables are the moat, so this is the single
most important commercial conversation to have, and it should happen early and
in good faith with the people whose work it is.

### 2.4 No data-protection handling at all (critical for SaaS)

`grep -riE "gdpr|consent|retention|erasure|encrypt|pseudonym"` across `src/`,
`config.yaml`, `docs/` and `README.md` returns nothing. Genetic data is special
category data under Article 9 of the UK GDPR. A hosted product needs explicit
consent, a DPIA, encryption at rest, a retention policy and an erasure path.

There is a harder problem underneath. A user's match list is other people's
genetic data, and those people did not consent to this analysis. Every tool in
this space has the problem and most ignore it. Facing it openly is both the
right thing and a marketing position.

The cheapest answer to most of this is to not hold the data: ship a local-first
desktop application, process on the user's machine, and sell the software
rather than the hosting.

### 2.5 It cannot detect IBD (blocking for most buyers)

All nine external tools are absent, and `probe_all()` confirms it. The engine
consumes match lists that a user has already obtained from GEDmatch or FTDNA.
That is fine for the GEDmatch-literate minority and useless to everyone else.
Ship `ibis` and `ped-sim` inside a container or a bundled binary so the
simulate backend and segment calling work out of the box. Until then the
simulate backend silently becomes the table backend, which is at least named on
every row, but is not what a buyer thinks they are getting.

### 2.6 No interface (blocking for adoption)

Nine CLI subcommands with file-path arguments. Genealogists are not
command-line users. This is the largest single barrier to anyone paying for it.

## 3. Engineering debt worth clearing

**The checkpoint format will not scale.** Measured on this tree:

| Matches | Checkpoint | Save | Load |
| ---: | ---: | ---: | ---: |
| 1,000 | 1.7 MB | 0.02 s | 0.03 s |
| 20,000 | 34.3 MB | 0.40 s | 0.71 s |
| 50,000 | 85.7 MB | 1.10 s | 2.14 s |

That is one stage. Nine stages at 50,000 matches is roughly 770 MB for a single
kit. Two cheap findings fall out of it:

- **36 per cent of every match record encodes absence.** Eight absent fields at
  63 bytes each is 504 bytes, against 367 bytes for the actual segment data.
  Absence costs more than data. The design is right; the encoding is not. Use a
  single reasons map per record, or a compact code, instead of
  `{"__missing__": ..., "detail": ...}` per field.
- **`indent=1` costs 24 per cent.** `json.dumps(..., separators=(",",":"))`
  takes the 50,000-match file from 85.7 MB to 64.8 MB for free. Keep the
  indented form behind a debug flag.

Longer term, move the store to SQLite. It gives indexed segment queries,
incremental stages, and no whole-dataset rewrite per stage.

**Module shape.** `scoring.py` at 674 lines and `cli.py` at 562 are the two
places to split first: the backends want their own module, and each CLI command
wants to be a thin shell over a library call so that a UI can call the same
functions the CLI does.

**Testing.** 257 tests and 2,397 test lines against 6,382 source lines is a good
ratio, and CI now covers Python 3.11 to 3.13 plus determinism. Three gaps:
no property-based tests over the interpolator (where a monotonicity invariant
would be cheap and valuable), no performance regression test (the table above
should be a guard, not a one-off), and no fixture derived from real anonymised
data, so every parser test proves only that it parses my own fixtures.

**The unresolved asymmetry.** `docs/asymmetry.md` records that section 6.5 item
5 contradicts itself and that the mechanical reading is implemented. For a
product this is not a documentation matter: the direction of the penalty
changes which hypothesis ranks first. Get a population geneticist to rule on it
before anyone pays for the ranking.

## 4. Where the money actually is

Ranked by willingness to pay against effort, for this niche specifically.

**1. Citizenship by descent.** German Article 116(2) restoration, Austrian
§58c, and Polish and Lithuanian descent claims are deadline-driven, documentary,
and already paid for at solicitor rates. The Litvak module targets precisely
the right records, and the citizenship-application files and the counter-evidence
handling are already built. An evidence pack for a restoration claim is worth
orders of magnitude more than a hobby subscription, and the proof-standard
output is exactly the artefact such a claim needs. This is the wedge.

**2. Professional and forensic genealogists** specialising in Jewish research.
Small market, high willingness to pay, and they need defensible reports rather
than guesses. They are also the people who will find the engine's errors, which
makes them the right early users. Perhaps £40–120 a month.

**3. Probate and heir research firms** working restitution cases. Similar
needs, larger budgets, longer sales cycle.

**4. Jewish genealogical societies** (JewishGen, Gesher Galicia, LitvakSIG,
IAJGS). Not a big revenue line, but the route to credibility, and a possible
partner for the data-rights problem in 2.3 rather than an obstacle to it.

**5. Individual hobbyists.** Thousands of them, price-sensitive at perhaps
£5–12 a month. Worth having, not worth building for first.

A note on positioning. The refusal of WATO, the Leeds Method and mutual-match
autoclustering is defensible and correct for an endogamous population, and
those are the three things this audience uses daily. Printed as refusals with a
quantitative basis, it reads as a scolding. Reframe it: say what those methods
assume, show what endogamy does to the assumption, and then offer the
alternative this engine provides. Same content, and it becomes the reason to buy
rather than a reason to bounce.

## 5. What I would do in order

1. Mark the unverified tables as unverified, in code and in the report (2.1).
2. Move to its own repository with its own licence (2.2).
3. Open the data-rights conversation (2.3).
4. Split the library from the CLI so a UI can call the same functions.
5. Move the store to SQLite and fix the absence encoding (section 3).
6. Bundle `ibis` and `ped-sim` so the engine works out of the box (2.5).
7. Build a local-first desktop interface over the library (2.6, and most of 2.4).
8. Get the asymmetry ruled on by someone qualified (section 3).
9. Only then take the citizenship-evidence workflow to real users.

The honest summary: this is a well-tested, carefully constrained engine built
on numbers that have not been checked, in a repository it cannot be sold from,
with no interface and no lawful basis for holding the data it processes. The
engineering is the part that is nearly right. Everything ahead of it is
verification, rights and product.
