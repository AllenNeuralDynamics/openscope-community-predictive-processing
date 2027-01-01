# Mismatch Encoding Analysis (Project 3)

Cross-modality analysis utilities implementing **Section I ("What kind of information is encoded by mismatch responses?")** of the [Analysis Plan](../../docs/analysis-plan.md) and **Project 3** of [Project Tracking](../../docs/project-tracking.md), together with the shared population decoding metrics from Figure 13 of [arXiv:2504.09614](https://arxiv.org/abs/2504.09614).

## Features

- **Cross-modality NWB event alignment (`load_nwb_responses`, `extract_imaging_responses`, `extract_spike_psth`)**:
  - Supports **Neuropixels** spike trains (`nwb.units["spike_times"]` via vectorized PSTH in Hz), **Mesoscope** multiplane ophys (`nwb.processing[plane_name]` including `dff_timeseries`, `raw_timeseries`, and direct `RoiResponseSeries` interfaces such as `event_timeseries`), and **SLAP2** (`nwb.processing["ophys"]`, both `DfOverF` and `Fluorescence_DMD<n>` containers with either `timestamps` or `starting_time`/`rate`).
  - Handles both early-2025 single-table (`intervals["stimulus_presentations"]`) and mid/late-2025 per-block `nwb.intervals` schemas, automatic radian/degree normalization, and NaN motion-correction dropouts without silently bridging gaps.
- **Competing Novelty-Encoding Models (`fit_novelty_models`, `evaluate_population_novelty`, `bootstrap_novelty_models`)**:
  Compares trial-level oddball responses $y(\theta)$ against baseline control tuning $r_{\text{ctrl}}(\theta)$ and normalized circular orientation distance $d_{\text{norm}}(\theta, \theta_{\text{std}}) \in [0, 1]$:
  - `null` ($k = 0$): $\hat{y} = r_{\text{ctrl}}(\theta)$
  - `additive` ($k = 1$): $\hat{y} = r_{\text{ctrl}}(\theta) + a$ (generalized alert / additive floor)
  - `multiplicative` ($k = 1$): $\hat{y} = g \cdot r_{\text{ctrl}}(\theta)$ (stimulus-specific gain scaling)
  - `subtractive` ($k = 1$): $\hat{y} = r_{\text{ctrl}}(\theta) + \beta \cdot d_{\text{norm}}(\theta, \theta_{\text{std}})$ (feature-distance prediction error)
  - `affine` ($k = 2$): $\hat{y} = g \cdot r_{\text{ctrl}}(\theta) + a$ (combined gain and additive floor)
  - Evaluates all models via small-sample corrected AIC (`AICc`), `BIC`, Akaike weights, stratified $K$-fold cross-validated $R^2$ / MSE, and trial-stratified bootstrap confidence intervals.
- **Shared Population Decoding Metrics (`mahalanobis_distance`, `decode_conditions_cv`)**:
  - Oracle Approximating Shrinkage (OAS) regularized Mahalanobis distance between condition response distributions (well-conditioned when $n_{\text{units}} > n_{\text{trials}}$).
  - Stratified $K$-fold linear ridge decoder with fold-isolated standardization, accuracy, macro-F1, confusion matrix, and Miller–Madow bias-corrected mutual information (bits).

## Quick Example

```python
import sys
sys.path.insert(0, "code/analysis")

from pynwb import NWBHDF5IO
from mismatch_encoding import (
    evaluate_population_novelty,
    extract_nwb_stimulus_table,
    load_nwb_responses,
)

with NWBHDF5IO("session.nwb", "r", load_namespaces=True) as io:
    nwb = io.read()
    stim = extract_nwb_stimulus_table(nwb)
    aligned = load_nwb_responses(nwb, stim["start_time"].to_numpy())

ctrl_mask = (stim["block_type"] == "standard_control").to_numpy()
odd_mask = (stim["block_type"] == "standard_oddball").to_numpy()

summary_df = evaluate_population_novelty(
    stim.loc[ctrl_mask, "orientation_deg"],
    aligned.responses[ctrl_mask],
    stim.loc[odd_mask, "orientation_deg"],
    aligned.responses[odd_mask],
    unit_ids=aligned.unit_ids,
    standard_orientation=0.0,
)
print(summary_df["best_model_aicc"].value_counts())
```

## Running Tests

Requires `numpy`, `pandas`, `pytest`, and (for PyNWB integration tests) `pynwb`:

```bash
PYTHONPATH=code/analysis pytest code/analysis/test_mismatch_encoding.py -v
```
