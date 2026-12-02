# Sliding-window results (raw event stream)

No activity boundaries are given. Each sample is the last 100 sensor events. The
split follows LastAct (Liu et al., 2026, arXiv:2606.00260), so the numbers can be
compared with it:

- days split in time order: first 60% train, middle 20% validation, last 20% test
- training windows every 50 events (`tr10` = every 10)
- one test window per event
- macro-F1 over the activities present in the test days

All values are in %, as mean ± std over 3 seeds. Run them with `python -m har.run_windows`.

These numbers are not comparable with the segment results in `summary.md`. The
segment results get the begin and end of each activity for free.

## Three ways to grade the live stream (`--label`)

About half of the sensor events fall in time nobody labelled (Aruba 55.6 % of test
events, Milan 32.2 %). What a window ending in such time should be called decides the score:

| Rule | Unlabelled time is… | Used by |
|---|---|---|
| `annotated` | not graded: only windows ending inside a labelled activity are scored | **LastAct's test set** (Sec. 4.3.3) |
| `other` | its own class, `Other` | **the product**: a caregiver's system sees every event |
| `last` | given the previous activity's label | our first runs (E9, E17), below |

The `last` rule asks for the impossible: 97 % of Aruba's "Enter_Home" test windows are
unlabelled time after someone came home (see [`window_protocols.md`](window_protocols.md), E25).
It is kept below for the record but is no longer used for comparisons (decision D21).

## Headline results (E26, E27)

| Model, training windows | Grading | Aruba macro-F1 | Aruba acc | Milan macro-F1 | Milan acc |
|---|---|---|---|---|---|
| **BiLSTM**, stream windows (`bilstm`) | LastAct's (`annotated`) | **71.8 ± 2.6** | 93.6 | **56.5 ± 1.1** | 76.9 |
| Gradient Boosting, stream windows (`hgb`) | LastAct's (`annotated`) | 67.1 ± 1.5 | 93.6 | 51.4 ± 0.1 | 73.1 |
| BiLSTM, pure windows (`bilstm+pure`) | LastAct's (`annotated`) | 39.3 ± 1.8 | 74.5 | 37.7 ± 1.2 | 59.5 |
| Gradient Boosting, pure windows (`hgb+pure`) | LastAct's (`annotated`) | 44.7 ± 0.5 | 80.6 | 34.7 ± 0.3 | 60.4 |
| LastAct (reported) | LastAct's | 44.6 ± 1.9 | | 40.1 ± 0.5 | |
| DeepCASAS (reported by LastAct) | LastAct's | 38.6 ± 0.5 | | 36.7 ± 0.3 | |
| **BiLSTM**, stream windows (`bilstm`) | with `Other` | **55.5 ± 7.0** | 81.0 | **42.8 ± 1.5** | 55.5 |
| Gradient Boosting (single run, E9) | with `Other` | 51.3 | 81.2 | 35.3 | |

- *Stream windows*: every 50th window of the training days whose last event lies in a
  labelled activity, so a window can start in another activity or in unlabelled time, as at
  test time. *Pure windows* (`--train-windows pure`): LastAct's training set, windows that lie
  wholly inside one labelled activity (step 50; a shorter activity is one window).
- Our BiLSTM trained LastAct's way (39.3 / 37.7) lands next to their DeepCASAS LSTM
  (38.6 / 36.7), which suggests the protocol was rebuilt faithfully. Our test sets have 143,240
  (Aruba) and 73,224 (Milan) windows vs LastAct's 147,452 and 84,044; the gap is likely their
  day-boundary and annotation-cleaning choices, which the paper does not give in full.
- The Aruba `Other` seeds are 47.3, 59.2 and 59.8. Seed 1 misses the rare activities
  (Leave_Home and Respirate 0.00, Bed_to_Toilet 0.33); the frequent ones, `Other` included, score the same in all seeds.
- Runs: `<home>/window100-annotated/experiments/` and `<home>/window100-other/experiments/`.

    python -m har.run_windows --dataset all --model bilstm --label annotated --seeds 1 2 3
    python -m har.run_windows --dataset all --model bilstm --label annotated --train-windows pure --seeds 1 2 3
    python -m har.run_windows --dataset all --model bilstm --label other --seeds 1 2 3

### Checked on the validation days, not just the test days

The choice of training windows was also compared on the validation days (`--eval-on val`, seed 1),
so it does not rest on the test set:

| Model | Training windows | Aruba | Milan |
|---|---|---|---|
| BiLSTM | stream | **66.7** | **55.8** |
| BiLSTM | pure | 34.4 | 37.8 |
| Gradient Boosting | stream | 59.1 | 49.4 |
| Gradient Boosting | pure | 41.5 | 34.2 |

Stream windows win by 15–32 points on both homes and for both models. Runs: `*+val+s1`.

### Why our earlier Aruba number trailed LastAct

The earlier comparison (41.9 vs 44.6 on Aruba) mixed two gradings: ours scored every event
with the `last` rule, LastAct scores only labelled time. Rescoring the stored `last`-rule runs on
LastAct's test set alone, with no retraining, already gives Aruba 59.9 ± 2.4 and Milan
48.8 ± 0.7 for the BiLSTM ([`window_protocols.md`](window_protocols.md), E25). Training on
labels without the carried-forward time (`annotated`) gives the 71.8 / 56.5 above.

## Old `last` rule (E9, E17): kept for the record

### Final comparison under the `last` rule (test window at every event)

| Model | Aruba macro-F1 | Aruba acc | Milan macro-F1 | Milan acc |
|---|---|---|---|---|
| **BiLSTM** (final model) | 41.9 ± 1.5 | 63.8 | **45.6 ± 0.6** | 58.8 |
| Gradient Boosting + routine history (`hgb+histpast+bal+tr10`) | **43.8 ± 0.4** | 69.8 | 37.9* | 54.9* |
| Gradient Boosting (`hgb+tr10`) | 39.1 ± 0.2 | 67.1 | 38.1 ± 1.0 | 54.4 |
| CNN (`cnn+te10`, test every 10th event) | 42.2 ± 0.9 | 66.6 | 43.7 ± 0.6 | 57.6 |
| Transformer (`transformer+te10`, test every 10th event) | 37.1 ± 2.4 | 62.9 | 45.1 ± 0.7 | 58.1 |
| LastAct (reported) | 44.6 ± 1.9 | | 40.1 ± 0.5 | |
| DeepCASAS (reported by LastAct) | 38.6 | | 36.7 | |

\* Single run. Validation chose no history for Milan, so it was not repeated.

### Does routine history help?

| Model | Aruba | Milan |
|---|---|---|
| Gradient Boosting, no history → with history | 39.1 → **43.8** | 38.0 → 37.9 (single runs) |
| BiLSTM, no history → with history (test every 10th event) | 42.1 → 41.1 | 45.4 → 38.0 |

History built from the model's own earlier predictions lifts the lightweight model on
Aruba to the level of LastAct. It does not help the BiLSTM, and on Milan it hurts. The
final model was chosen with a rule fixed before these runs: BiLSTM + history only if
history helped on both homes, otherwise plain BiLSTM.

### Other findings

- **Smoothing** predictions over the last k windows lowered macro-F1 for every k tried,
  because short activities get averaged away. Validation picked k = 1, i.e. no smoothing.
- Wash_Dishes, Respirate and the medicine activities stay near 0 F1 in the window setting.
- Milan's test days (25 Dec – 6 Jan) are a holiday period: validation macro-F1 was about
  46 and test about 38 for the same Gradient Boosting model.

### Per-class results and confidence (BiLSTM, `last` rule)

Full tables: [`windows_detail.md`](windows_detail.md) (`python -m har.window_report`).

- The frequent activities are recognised far better than the rare ones: Aruba Relax 0.75 and
  Meal_Preparation 0.68 F1 vs Wash_Dishes 0.06, Leave_Home 0.27, Respirate 0.30; Milan Read
  0.77 and Sleep 0.76 vs Eve_Meds 0.02, Morning_Meds 0.04, Meditate 0.25.
- The model is under-confident: answers given at 40–50 % confidence are right 66–68 % of the
  time. A 0.4 "unknown" cutoff keeps 52–59 % of predictions at 74–78 % accuracy; the 0.6
  cutoff stored in `metrics.json` keeps only about 15 %.

Per-seed outputs are in `<home>/window100-last/experiments/<model>+s<seed>/`.
