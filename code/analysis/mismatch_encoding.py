"""
Cross-modality mismatch-encoding analysis for OpenScope Predictive Processing.

Implements the parametric hypothesis-testing framework described in
``docs/analysis-plan.md`` (Section I: "What kind of information is encoded by
mismatch responses?") and ``docs/project-tracking.md`` (Project 3), together
with the shared population decoding metrics from Figure 13 of the OpenScope
community paper (arXiv:2504.09614):

1. Cross-modality event-aligned response extraction:
   - Event-triggered averaging for continuous calcium / glutamate imaging
     (Mesoscope multiplane ophys and SLAP2 synaptic/dendritic recordings)
   - Vectorized peri-stimulus time histograms (PSTHs) for Neuropixels spike
     trains
   - PyNWB adapters handling both early-2025 single-table and mid/late-2025
     per-block NWB layouts

2. Competing single-unit novelty models comparing oddball-block trial responses
   ``y`` at orientation ``theta`` against the control tuning curve ``r_ctrl(theta)``
   and expected standard orientation ``theta_std``:
   - ``null`` (k=0):           y_hat = r_ctrl(theta)
   - ``additive`` (k=1):       y_hat = r_ctrl(theta) + a
   - ``multiplicative`` (k=1): y_hat = g * r_ctrl(theta)
   - ``subtractive`` (k=1):    y_hat = r_ctrl(theta) + beta * d_norm(theta, theta_std)
   - ``affine`` (k=2):         y_hat = g * r_ctrl(theta) + a

   Models are compared via small-sample corrected AIC (AICc), BIC, Akaike
   weights, stratified K-fold cross-validated R^2 / MSE, and trial-stratified
   bootstrap confidence intervals.

3. Shared population decoding metrics:
   - Shrinkage-regularized Mahalanobis distance between response distributions
   - Stratified K-fold linear ridge decoding with accuracy, macro-F1, confusion
     matrix, and Miller-Madow bias-corrected mutual information (bits)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

MODEL_NAMES: Tuple[str, ...] = (
    "null",
    "additive",
    "multiplicative",
    "subtractive",
    "affine",
)

_MODEL_PARAM_COUNTS: Dict[str, int] = {
    "null": 0,
    "additive": 1,
    "multiplicative": 1,
    "subtractive": 1,
    "affine": 2,
}

_NON_STIMULUS_INTERVALS = frozenset({"trials", "epochs", "invalid_times"})


@dataclass
class AlignedResponses:
    """Trial-aligned neural responses across imaging or spiking modalities."""

    traces: np.ndarray  # (n_trials, n_timepoints, n_units)
    responses: np.ndarray  # (n_trials, n_units) mean over response_window
    time_axis: np.ndarray  # (n_timepoints,) seconds relative to event onset
    valid_trials: np.ndarray  # (n_trials,) bool mask
    unit_ids: np.ndarray  # (n_units,) identifiers
    modality: str  # "imaging" or "spikes"


@dataclass
class ModelFit:
    """Summary statistics for a single fitted novelty-encoding model."""

    name: str
    params: Dict[str, float]
    n_params: int
    n_obs: int
    rss: float
    mse: float
    r2: float
    log_likelihood: float
    aicc: float
    bic: float
    delta_aicc: float = 0.0
    akaike_weight: float = 0.0
    cv_mse: float = float("nan")
    cv_r2: float = float("nan")


@dataclass
class NoveltyModelComparison:
    """Full per-unit comparison across competing novelty hypotheses."""

    models: Dict[str, ModelFit]
    best_model_aicc: str
    best_model_bic: str
    best_model_cv: str
    osi: float
    mismatch_index: float
    standard_orientation: float
    n_control_trials: int
    n_oddball_trials: int


@dataclass
class BootstrapSummary:
    """Trial-stratified bootstrap confidence intervals and selection stability."""

    n_bootstrap: int
    ci_level: float
    parameter_ci: Dict[str, Tuple[float, float, float]]  # (median, low, high)
    delta_aicc_ci: Dict[str, Tuple[float, float, float]]
    model_selection_freq_aicc: Dict[str, float]


@dataclass
class DecodingResult:
    """Cross-validated population decoding summary (Analysis Plan Figure 13)."""

    accuracy: float
    macro_f1: float
    per_class_f1: Dict[object, float]
    confusion_matrix: np.ndarray
    classes: np.ndarray
    mutual_information_bits: float
    n_trials: int
    n_splits: int


# ---------------------------------------------------------------------------
# Stimulus table utilities
# ---------------------------------------------------------------------------


def circular_orientation_distance(
    theta: Union[float, np.ndarray],
    theta_ref: float,
    period: float = 180.0,
) -> np.ndarray:
    """Return shortest circular angular distance in ``[0, period / 2]`` degrees.

    Drifting gratings have orientation periodicity 180 deg (or direction
    periodicity 360 deg).
    """
    if period <= 0:
        raise ValueError("period must be positive")
    diff = np.mod(np.asarray(theta, dtype=float) - float(theta_ref), period)
    return np.minimum(diff, period - diff)


def _find_column(df: pd.DataFrame, candidates: Sequence[str]) -> Optional[str]:
    lower_map = {str(col).lower(): col for col in df.columns}
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    return None


def _looks_like_radians(values: np.ndarray) -> bool:
    finite = values[np.isfinite(values)]
    if finite.size == 0:
        return False
    nonzero = np.abs(finite[np.abs(finite) > 1e-6])
    if nonzero.size == 0:
        return False
    max_abs = float(np.max(nonzero))
    if max_abs > 2.0 * np.pi + 1e-3:
        return False
    # Typical degree orientations are multiples of 22.5 or 45; radians include
    # non-integer values <= 2*pi such as pi/4 (0.7854) or pi/2 (1.5708).
    has_non_integer = bool(np.any(np.abs(nonzero - np.round(nonzero)) > 1e-3))
    return has_non_integer or max_abs <= 6.3


def normalize_stimulus_table(
    stim_df: pd.DataFrame,
    *,
    orientation_unit: str = "auto",
    period: float = 180.0,
) -> pd.DataFrame:
    """Normalize stimulus table column names and orientation units.

    Supports both early-2025 SLAP2 lowercase schemas (``orientation``,
    ``contrast``, ``temporal_frequency``) and Mindscope / Neuropixels /
    Mesoscope schemas (``Orientation``, ``Contrast``, ``Temporal_Frequency``,
    ``Trial_Type`` / ``TrialType``, ``Block_Type`` / ``stimulus_block``).
    """
    if orientation_unit not in ("auto", "deg", "rad"):
        raise ValueError("orientation_unit must be 'auto', 'deg', or 'rad'")

    df = stim_df.copy()

    ori_col = _find_column(df, ("orientation_deg", "orientation"))
    if ori_col is not None:
        raw_ori = pd.to_numeric(df[ori_col], errors="coerce").to_numpy(dtype=float)
        is_rad = (
            orientation_unit == "rad"
            or (orientation_unit == "auto" and ori_col.lower() != "orientation_deg" and _looks_like_radians(raw_ori))
        )
        ori_deg = np.degrees(raw_ori) if is_rad else raw_ori
        wrapped = np.where(np.isfinite(ori_deg), np.mod(ori_deg, period), np.nan)
        # Snap values within 1e-6 of period back to 0.0
        wrapped = np.where(np.isclose(wrapped, period, atol=1e-6), 0.0, wrapped)
        df["orientation_deg"] = np.round(wrapped, decimals=4)

    for canonical, aliases in (
        ("contrast", ("contrast",)),
        ("temporal_frequency", ("temporal_frequency", "tf")),
        ("trial_type", ("trial_type", "trialtype")),
        ("block_type", ("block_type", "blocktype", "stimulus_block")),
    ):
        col = _find_column(df, aliases)
        if col is not None and canonical not in df.columns:
            df[canonical] = df[col]

    return df


def classify_oddball_trials(
    stim_df: pd.DataFrame,
    *,
    standard_orientation: float = 0.0,
    period: float = 180.0,
    orientation_tol: float = 1.0,
) -> pd.Series:
    """Return canonical trial class labels for oddball / control stimuli.

    Preserves explicit ``trial_type`` annotations when present and non-null;
    otherwise infers labels (``omission``, ``halt``, ``standard``, or
    ``orientation_<deg>``) from contrast, temporal frequency, and orientation.
    """
    df = normalize_stimulus_table(stim_df, period=period)
    has_explicit = "trial_type" in df.columns
    has_contrast = "contrast" in df.columns
    has_tf = "temporal_frequency" in df.columns
    has_ori = "orientation_deg" in df.columns

    labels: List[str] = []
    for idx in range(len(df)):
        if has_explicit:
            val = df["trial_type"].iloc[idx]
            if pd.notna(val) and str(val).strip() != "":
                labels.append(str(val).strip().lower())
                continue

        contrast = float(df["contrast"].iloc[idx]) if has_contrast and pd.notna(df["contrast"].iloc[idx]) else 1.0
        tf = float(df["temporal_frequency"].iloc[idx]) if has_tf and pd.notna(df["temporal_frequency"].iloc[idx]) else 2.0

        if np.isclose(contrast, 0.0, atol=1e-6):
            labels.append("omission")
        elif np.isclose(tf, 0.0, atol=1e-6):
            labels.append("halt")
        elif has_ori and pd.notna(df["orientation_deg"].iloc[idx]):
            ori = float(df["orientation_deg"].iloc[idx])
            dist = float(circular_orientation_distance(ori, standard_orientation, period=period))
            if dist <= orientation_tol:
                labels.append("standard")
            else:
                labels.append(f"orientation_{int(round(ori))}")
        else:
            labels.append("unknown")

    return pd.Series(labels, index=stim_df.index, name="trial_class")


def extract_nwb_stimulus_table(
    nwbfile,
    *,
    orientation_unit: str = "auto",
    period: float = 180.0,
) -> pd.DataFrame:
    """Extract and normalize all stimulus presentation intervals from an NWBFile.

    Handles both single-table files (``intervals['stimulus_presentations']``)
    and per-block interval tables (concatenated with ``stimulus_block``).
    """
    intervals = getattr(nwbfile, "intervals", None)
    if not intervals:
        raise ValueError("NWBFile contains no intervals tables")

    if "stimulus_presentations" in intervals:
        raw_df = intervals["stimulus_presentations"].to_dataframe()
    else:
        tables = []
        for name, table in intervals.items():
            if name in _NON_STIMULUS_INTERVALS:
                continue
            df = table.to_dataframe()
            if "stimulus_block" not in df.columns:
                df["stimulus_block"] = name
            tables.append(df)
        if not tables:
            raise ValueError("NWBFile contains no stimulus presentation interval tables")
        raw_df = pd.concat(tables, ignore_index=True)

    if "start_time" in raw_df.columns:
        raw_df = raw_df.sort_values("start_time").reset_index(drop=True)

    return normalize_stimulus_table(raw_df, orientation_unit=orientation_unit, period=period)


# ---------------------------------------------------------------------------
# Cross-modality event-aligned response extraction
# ---------------------------------------------------------------------------


def _apply_baseline(
    traces: np.ndarray,
    time_axis: np.ndarray,
    baseline_window: Tuple[float, float],
    baseline_mode: str,
    std_floor: float = 1e-6,
) -> np.ndarray:
    if baseline_mode == "raw":
        return traces
    if baseline_mode not in ("subtract", "zscore"):
        raise ValueError("baseline_mode must be 'raw', 'subtract', or 'zscore'")

    b_mask = (time_axis >= baseline_window[0]) & (time_axis < baseline_window[1])
    if not np.any(b_mask):
        raise ValueError(
            f"baseline_window {baseline_window} contains no samples on time_axis "
            f"[{time_axis[0]:.3f}, {time_axis[-1]:.3f}]"
        )

    base = traces[:, b_mask, :]
    valid_base = np.isfinite(base)
    has_base = np.any(valid_base, axis=1, keepdims=True)
    # Avoid RuntimeWarning on all-NaN slices
    safe_base = np.where(valid_base, base, 0.0)
    counts = np.maximum(np.sum(valid_base, axis=1, keepdims=True), 1)
    mean_base = np.where(has_base, np.sum(safe_base, axis=1, keepdims=True) / counts, np.nan)

    if baseline_mode == "subtract":
        return traces - mean_base

    centered = np.where(valid_base, base - mean_base, 0.0)
    var_base = np.where(has_base, np.sum(centered * centered, axis=1, keepdims=True) / counts, np.nan)
    std_base = np.sqrt(var_base)
    denom = np.where(np.isfinite(std_base), np.maximum(std_base, std_floor), np.nan)
    return (traces - mean_base) / denom


def _window_nanmean(traces: np.ndarray, mask: np.ndarray) -> np.ndarray:
    sub = traces[:, mask, :]
    valid = np.isfinite(sub)
    counts = np.sum(valid, axis=1)
    sums = np.sum(np.where(valid, sub, 0.0), axis=1)
    out = np.full(counts.shape, np.nan, dtype=float)
    nz = counts > 0
    out[nz] = sums[nz] / counts[nz]
    return out


def extract_imaging_responses(
    traces: np.ndarray,
    timestamps: Optional[np.ndarray],
    event_times: Sequence[float],
    *,
    starting_time: float = 0.0,
    rate: Optional[float] = None,
    pre_window: float = 0.5,
    post_window: float = 0.6,
    response_window: Tuple[float, float] = (0.0, 0.343),
    baseline_window: Optional[Tuple[float, float]] = None,
    baseline_mode: str = "zscore",
    min_valid_fraction: float = 0.5,
    max_gap_factor: float = 2.5,
    unit_ids: Optional[Sequence] = None,
) -> AlignedResponses:
    """Extract event-aligned imaging traces onto a uniform relative-time grid.

    Uses linear interpolation between bracketing timestamps that lie within
    ``max_gap_factor * dt`` of each other. Sampling dropouts (NaN values) and
    inter-trial recording gaps remain NaN rather than being bridged.
    """
    data = np.asarray(traces, dtype=float)
    if data.ndim == 1:
        data = data[:, None]
    if data.ndim != 2:
        raise ValueError(f"traces must be 1D or 2D (time, units), got shape {data.shape}")
    n_samples, n_units = data.shape
    if n_samples < 2:
        raise ValueError("traces must contain at least 2 time samples")

    if timestamps is None:
        if rate is None or rate <= 0:
            raise ValueError("Either timestamps or positive rate must be provided")
        ts = float(starting_time) + np.arange(n_samples, dtype=float) / float(rate)
        dt = 1.0 / float(rate)
    else:
        ts = np.asarray(timestamps, dtype=float)
        if ts.ndim != 1 or ts.shape[0] != n_samples:
            raise ValueError("timestamps must be 1D with same length as traces")
        valid_ts = np.isfinite(ts)
        if np.sum(valid_ts) < 2:
            raise ValueError("timestamps must contain at least 2 finite values")
        # Keep only finite, strictly increasing timestamps for interpolation
        ts = ts[valid_ts]
        data = data[valid_ts]
        diffs = np.diff(ts)
        pos_diffs = diffs[diffs > 0]
        if pos_diffs.size == 0:
            raise ValueError("timestamps must be increasing")
        dt = float(np.median(pos_diffs))
        if np.any(diffs <= 0):
            # Drop non-monotonic samples while preserving chronological order
            keep = np.ones(len(ts), dtype=bool)
            running_max = ts[0]
            for i in range(1, len(ts)):
                if ts[i] <= running_max:
                    keep[i] = False
                else:
                    running_max = ts[i]
            ts = ts[keep]
            data = data[keep]

    if pre_window < 0 or post_window <= 0:
        raise ValueError("pre_window must be >= 0 and post_window must be > 0")
    if baseline_window is None:
        baseline_window = (-pre_window, 0.0)

    n_pre = int(round(pre_window / dt))
    n_post = int(round(post_window / dt))
    time_axis = np.arange(-n_pre, n_post + 1, dtype=float) * dt
    events = np.asarray(event_times, dtype=float)
    n_trials = events.shape[0]
    n_t = time_axis.shape[0]
    max_gap = max_gap_factor * dt
    exact_tol = min(1e-9, 1e-3 * dt)

    aligned = np.full((n_trials, n_t, n_units), np.nan, dtype=float)

    for trial_idx, t_ev in enumerate(events):
        if not np.isfinite(t_ev):
            continue
        query = t_ev + time_axis
        right = np.searchsorted(ts, query, side="left")

        # Assign exact timestamp hits directly so IEEE-754 0.0 * NaN cannot
        # corrupt valid samples adjacent to dropouts and exact samples bordering
        # recording gaps are preserved.
        right_clipped = np.minimum(right, len(ts) - 1)
        exact_right = (right < len(ts)) & (np.abs(query - ts[right_clipped]) <= exact_tol)
        if np.any(exact_right):
            aligned[trial_idx, exact_right, :] = data[right[exact_right]]

        left_clipped = np.maximum(right - 1, 0)
        exact_left = (~exact_right) & (right > 0) & (np.abs(query - ts[left_clipped]) <= exact_tol)
        if np.any(exact_left):
            aligned[trial_idx, exact_left, :] = data[left_clipped[exact_left]]

        in_range = (right > 0) & (right < len(ts)) & (~exact_right) & (~exact_left)
        if not np.any(in_range):
            continue

        r_idx = right[in_range]
        l_idx = r_idx - 1
        t_l = ts[l_idx]
        t_r = ts[r_idx]
        span = t_r - t_l
        ok_gap = (span > 0) & (span <= max_gap)
        if not np.any(ok_gap):
            continue

        q_valid = query[in_range][ok_gap]
        l_ok = l_idx[ok_gap]
        r_ok = r_idx[ok_gap]
        alpha = ((q_valid - t_l[ok_gap]) / span[ok_gap])[:, None]
        d_l = data[l_ok]
        d_r = data[r_ok]
        interp_vals = np.where(
            alpha <= 0.0,
            d_l,
            np.where(alpha >= 1.0, d_r, (1.0 - alpha) * d_l + alpha * d_r),
        )

        target_pos = np.flatnonzero(in_range)[ok_gap]
        aligned[trial_idx, target_pos, :] = interp_vals

    aligned = _apply_baseline(aligned, time_axis, baseline_window, baseline_mode)

    resp_mask = (time_axis >= response_window[0]) & (time_axis <= response_window[1])
    if not np.any(resp_mask):
        raise ValueError(f"response_window {response_window} contains no samples")

    responses = _window_nanmean(aligned, resp_mask)

    finite_frac = np.mean(np.isfinite(aligned[:, resp_mask, :]), axis=(1, 2))
    valid_trials = finite_frac >= min_valid_fraction

    ids = np.arange(n_units) if unit_ids is None else np.asarray(unit_ids)
    return AlignedResponses(
        traces=aligned,
        responses=responses,
        time_axis=time_axis,
        valid_trials=valid_trials,
        unit_ids=ids,
        modality="imaging",
    )


def extract_spike_psth(
    spike_times_by_unit: Sequence[Sequence[float]],
    event_times: Sequence[float],
    *,
    pre_window: float = 0.5,
    post_window: float = 0.6,
    bin_size: float = 0.025,
    response_window: Tuple[float, float] = (0.0, 0.343),
    baseline_window: Optional[Tuple[float, float]] = None,
    baseline_mode: str = "subtract",
    unit_ids: Optional[Sequence] = None,
) -> AlignedResponses:
    """Compute vectorized peri-stimulus time histograms (firing rate in Hz).

    Parameters
    ----------
    spike_times_by_unit : sequence of 1D arrays
        Spike timestamps (seconds) for each unit, e.g. from ``nwb.units['spike_times']``.
    event_times : sequence of float
        Stimulus onset times (seconds).
    """
    if bin_size <= 0:
        raise ValueError("bin_size must be positive")
    if pre_window < 0 or post_window <= 0:
        raise ValueError("pre_window must be >= 0 and post_window must be > 0")
    if baseline_window is None:
        baseline_window = (-pre_window, 0.0)

    n_pre = int(round(pre_window / bin_size))
    n_post = int(round(post_window / bin_size))
    edges = np.arange(-n_pre, n_post + 1, dtype=float) * bin_size
    time_axis = 0.5 * (edges[:-1] + edges[1:])

    events = np.asarray(event_times, dtype=float)
    n_trials = events.shape[0]
    n_bins = time_axis.shape[0]
    n_units = len(spike_times_by_unit)
    valid_events = np.isfinite(events)

    psth = np.full((n_trials, n_bins, n_units), np.nan, dtype=float)
    if np.any(valid_events) and n_units > 0:
        valid_event_times = events[valid_events]
        # Shape: (n_valid_trials, n_bins + 1)
        query_edges = valid_event_times[:, None] + edges[None, :]
        for u_idx, raw_spikes in enumerate(spike_times_by_unit):
            spikes = np.asarray(raw_spikes, dtype=float)
            spikes = spikes[np.isfinite(spikes)]
            if spikes.size == 0:
                psth[valid_events, :, u_idx] = 0.0
                continue
            if spikes.size > 1 and np.any(np.diff(spikes) < 0):
                spikes = np.sort(spikes)
            edge_indices = np.searchsorted(spikes, query_edges, side="left")
            counts = np.diff(edge_indices, axis=1)
            psth[valid_events, :, u_idx] = counts / bin_size

    psth = _apply_baseline(psth, time_axis, baseline_window, baseline_mode)

    resp_mask = (time_axis >= response_window[0]) & (time_axis <= response_window[1])
    if not np.any(resp_mask):
        raise ValueError(f"response_window {response_window} contains no PSTH bins")

    responses = _window_nanmean(psth, resp_mask)
    ids = np.arange(n_units) if unit_ids is None else np.asarray(unit_ids)
    return AlignedResponses(
        traces=psth,
        responses=responses,
        time_axis=time_axis,
        valid_trials=valid_events,
        unit_ids=ids,
        modality="spikes",
    )


def _is_roi_response_series(obj) -> bool:
    """Return True for a PyNWB RoiResponseSeries (or duck-typed equivalent)."""
    if type(obj).__name__ == "RoiResponseSeries":
        return True
    return (
        hasattr(obj, "data")
        and hasattr(obj, "rois")
        and (hasattr(obj, "timestamps") or hasattr(obj, "rate"))
    )


def _is_dff_name(name: str) -> bool:
    low = name.lower()
    return "dff" in low or "dfoverf" in low


def _find_nwb_imaging_series(
    nwbfile,
    plane_name: Optional[str] = None,
    series_name: Optional[str] = None,
):
    """Locate an imaging RoiResponseSeries in Mesoscope or SLAP2 NWB layouts.

    Supports both container interfaces (``DfOverF``, ``Fluorescence``) and
    direct ``RoiResponseSeries`` interfaces (e.g. Mesoscope ``event_timeseries``
    or ``neuropil_corrected_timeseries``). When ``series_name`` is ``None``,
    ``DfOverF`` / dF/F series are preferred; when ``series_name`` is provided,
    all discovered series are searched by inner series name, qualified
    ``"<interface>/<series>"`` name, or unambiguous single-series container name.
    """
    processing = getattr(nwbfile, "processing", {}) or {}
    candidate_modules = []
    if plane_name is not None:
        if plane_name not in processing:
            raise KeyError(f"Processing module '{plane_name}' not found in NWBFile")
        candidate_modules.append(processing[plane_name])
    else:
        if "ophys" in processing:
            candidate_modules.append(processing["ophys"])
        for name, mod in processing.items():
            if name != "ophys":
                candidate_modules.append(mod)

    dff_candidates: Dict[str, object] = {}
    other_candidates: Dict[str, object] = {}
    qualified_aliases: Dict[str, object] = {}
    container_aliases: Dict[str, object] = {}

    for mod in candidate_modules:
        interfaces = getattr(mod, "data_interfaces", {}) or {}
        for iface_name, iface in interfaces.items():
            rrs = getattr(iface, "roi_response_series", None)
            if rrs is not None:
                is_dff_container = type(iface).__name__ == "DfOverF" or _is_dff_name(iface_name)
                items = list(rrs.items())
                if len(items) == 1:
                    container_aliases.setdefault(iface_name, items[0][1])
                for r_name, series in items:
                    qualified_aliases.setdefault(f"{iface_name}/{r_name}", series)
                    if is_dff_container or _is_dff_name(r_name):
                        dff_candidates.setdefault(r_name, series)
                    else:
                        other_candidates.setdefault(r_name, series)
            elif _is_roi_response_series(iface):
                if _is_dff_name(iface_name):
                    dff_candidates.setdefault(iface_name, iface)
                else:
                    other_candidates.setdefault(iface_name, iface)

    all_candidates: Dict[str, object] = {}
    all_candidates.update(other_candidates)
    all_candidates.update(dff_candidates)

    if not all_candidates:
        raise ValueError("No imaging RoiResponseSeries (DfOverF or Fluorescence) found in NWBFile")

    if series_name is not None:
        if series_name in all_candidates:
            return series_name, all_candidates[series_name]
        if series_name in qualified_aliases:
            return series_name, qualified_aliases[series_name]
        if series_name in container_aliases:
            return series_name, container_aliases[series_name]
        available = sorted(set(all_candidates) | set(container_aliases) | set(qualified_aliases))
        raise KeyError(f"Series '{series_name}' not found; available: {available}")

    default_pool = dff_candidates if dff_candidates else other_candidates
    chosen = sorted(default_pool.keys())[0]
    return chosen, default_pool[chosen]


def load_nwb_responses(
    nwbfile,
    event_times: Sequence[float],
    *,
    modality: str = "auto",
    plane_name: Optional[str] = None,
    series_name: Optional[str] = None,
    unit_indices: Optional[Sequence[int]] = None,
    **kwargs,
) -> AlignedResponses:
    """Extract event-aligned responses directly from a PyNWB ``NWBFile``.

    Supports Neuropixels (``nwbfile.units``), Mesoscope multiplane ophys
    (``nwbfile.processing[plane_name]``), and SLAP2 (``nwbfile.processing['ophys']``).
    """
    if modality not in ("auto", "spikes", "imaging"):
        raise ValueError("modality must be 'auto', 'spikes', or 'imaging'")

    has_units = getattr(nwbfile, "units", None) is not None and len(nwbfile.units) > 0
    if modality == "spikes" or (modality == "auto" and has_units and plane_name is None and series_name is None):
        if not has_units:
            raise ValueError("NWBFile has no units table for spike PSTH extraction")
        units = nwbfile.units
        indices = list(range(len(units))) if unit_indices is None else list(unit_indices)
        spike_trains = [np.asarray(units["spike_times"][i], dtype=float) for i in indices]
        ids = np.asarray(units.id.data[:])[indices] if hasattr(units, "id") else np.asarray(indices)
        return extract_spike_psth(spike_trains, event_times, unit_ids=ids, **kwargs)

    _, series = _find_nwb_imaging_series(nwbfile, plane_name=plane_name, series_name=series_name)
    data = np.asarray(series.data[:], dtype=float)
    if data.ndim == 1:
        data = data[:, None]
    if data.ndim != 2:
        raise ValueError(f"RoiResponseSeries data must be 1D or 2D (time, units), got shape {data.shape}")
    timestamps = np.asarray(series.timestamps[:], dtype=float) if series.timestamps is not None else None
    starting_time = float(series.starting_time) if series.starting_time is not None else 0.0
    rate = float(series.rate) if series.rate is not None else None
    if unit_indices is not None:
        idx_arr = np.asarray(list(unit_indices), dtype=int)
        data = data[:, idx_arr]
        ids = idx_arr
    else:
        ids = np.arange(data.shape[1])

    return extract_imaging_responses(
        data,
        timestamps,
        event_times,
        starting_time=starting_time,
        rate=rate,
        unit_ids=ids,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Orientation tuning & Project 3 novelty-encoding models
# ---------------------------------------------------------------------------


def orientation_selectivity_index(
    orientations_deg: Sequence[float],
    mean_responses: Sequence[float],
    *,
    period: float = 180.0,
) -> float:
    """Compute vector-averaged Orientation Selectivity Index (OSI in [0, 1]).

    Uses half-wave rectified responses ``max(r, 0)`` so negative baseline-
    subtracted responses do not distort the resultant length.
    """
    theta = np.asarray(orientations_deg, dtype=float)
    resp = np.asarray(mean_responses, dtype=float)
    valid = np.isfinite(theta) & np.isfinite(resp)
    if np.sum(valid) < 2:
        return float("nan")
    weights = np.maximum(resp[valid], 0.0)
    total = float(np.sum(weights))
    if total <= 1e-12:
        return 0.0
    angles = 2.0 * np.pi * theta[valid] / period
    resultant = np.abs(np.sum(weights * np.exp(1j * angles)))
    return float(np.clip(resultant / total, 0.0, 1.0))


def fit_orientation_tuning_curve(
    orientations_deg: Sequence[float],
    responses: Sequence[float],
    *,
    period: float = 180.0,
    n_harmonics: int = 2,
) -> Tuple[np.ndarray, float]:
    """Fit a smooth circular Fourier tuning curve to control responses.

    Returns ``(coefficients, r2)`` for the basis
    ``[1, cos(2*pi*k*theta/period), sin(2*pi*k*theta/period)]`` for
    ``k = 1..n_harmonics``.
    """
    theta = np.asarray(orientations_deg, dtype=float)
    y = np.asarray(responses, dtype=float)
    valid = np.isfinite(theta) & np.isfinite(y)
    theta = theta[valid]
    y = y[valid]
    if y.size < 2:
        raise ValueError("At least 2 finite control trials are required")

    n_unique = np.unique(np.round(np.mod(theta, period), 4)).size
    eff_harmonics = max(0, min(n_harmonics, (n_unique - 1) // 2))
    X = _fourier_design(theta, period=period, n_harmonics=eff_harmonics)
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    pred = X @ coef
    ss_res = float(np.sum((y - pred) ** 2))
    ss_tot = float(np.sum((y - np.mean(y)) ** 2))
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 1e-12 else 0.0
    return coef, r2


def _fourier_design(theta_deg: np.ndarray, period: float, n_harmonics: int) -> np.ndarray:
    cols = [np.ones_like(theta_deg, dtype=float)]
    base = 2.0 * np.pi * theta_deg / period
    for k in range(1, n_harmonics + 1):
        cols.append(np.cos(k * base))
        cols.append(np.sin(k * base))
    return np.column_stack(cols)


def _predict_control_responses(
    control_orientations: np.ndarray,
    control_responses: np.ndarray,
    query_orientations: np.ndarray,
    *,
    period: float = 180.0,
    use_parametric_tuning: bool = False,
) -> Tuple[np.ndarray, Dict[float, float]]:
    """Estimate baseline control response ``r_ctrl(theta)`` at each query orientation."""
    ctrl_ori = np.round(np.mod(control_orientations, period), 4)
    ctrl_ori = np.where(np.isclose(ctrl_ori, period, atol=1e-6), 0.0, ctrl_ori)
    q_ori = np.round(np.mod(query_orientations, period), 4)
    q_ori = np.where(np.isclose(q_ori, period, atol=1e-6), 0.0, q_ori)

    unique_ctrl = np.unique(ctrl_ori)
    ctrl_means = {float(o): float(np.mean(control_responses[ctrl_ori == o])) for o in unique_ctrl}

    all_matched = all(float(o) in ctrl_means for o in np.unique(q_ori))
    if not use_parametric_tuning and all_matched:
        return np.array([ctrl_means[float(o)] for o in q_ori], dtype=float), ctrl_means

    coef, _ = fit_orientation_tuning_curve(ctrl_ori, control_responses, period=period)
    n_harmonics = (coef.size - 1) // 2
    pred = _fourier_design(q_ori, period=period, n_harmonics=n_harmonics) @ coef
    return pred, ctrl_means


def _fit_single_model(
    model_name: str,
    x: np.ndarray,
    d: np.ndarray,
    y: np.ndarray,
) -> Tuple[Dict[str, float], np.ndarray]:
    if model_name == "null":
        return {}, x.copy()
    if model_name == "additive":
        a = float(np.mean(y - x))
        return {"offset": a}, x + a
    if model_name == "multiplicative":
        denom = float(np.dot(x, x))
        g = float(np.dot(x, y) / denom) if denom > 1e-12 else 1.0
        return {"gain": g}, g * x
    if model_name == "subtractive":
        denom = float(np.dot(d, d))
        beta = float(np.dot(d, y - x) / denom) if denom > 1e-12 else 0.0
        return {"distance_slope": beta}, x + beta * d
    if model_name == "affine":
        X = np.column_stack([x, np.ones_like(x)])
        coef, *_ = np.linalg.lstsq(X, y, rcond=None)
        g, a = float(coef[0]), float(coef[1])
        return {"gain": g, "offset": a}, g * x + a
    raise ValueError(f"Unknown model: {model_name}")


def _predict_single_model(
    model_name: str,
    params: Dict[str, float],
    x: np.ndarray,
    d: np.ndarray,
) -> np.ndarray:
    if model_name == "null":
        return x.copy()
    if model_name == "additive":
        return x + params["offset"]
    if model_name == "multiplicative":
        return params["gain"] * x
    if model_name == "subtractive":
        return x + params["distance_slope"] * d
    if model_name == "affine":
        return params["gain"] * x + params["offset"]
    raise ValueError(f"Unknown model: {model_name}")


def _stratified_folds(labels: np.ndarray, n_splits: int, rng: np.random.Generator) -> List[np.ndarray]:
    """Build deterministic stratified K-fold index arrays."""
    n = labels.shape[0]
    if n_splits < 2 or n_splits > n:
        return [np.array([i]) for i in range(n)]

    fold_lists: List[List[int]] = [[] for _ in range(n_splits)]
    for cls in np.unique(labels):
        idx = np.flatnonzero(labels == cls)
        idx = rng.permutation(idx)
        for pos, item in enumerate(idx):
            fold_lists[pos % n_splits].append(int(item))

    return [np.array(sorted(f), dtype=int) for f in fold_lists if f]


def _gaussian_criteria(y: np.ndarray, y_hat: np.ndarray, k_mean_params: int) -> Tuple[float, float, float, float, float, float]:
    """Compute (rss, mse, r2, log_likelihood, aicc, bic) for Gaussian residuals."""
    n = y.shape[0]
    resid = y - y_hat
    rss = float(np.sum(resid * resid))
    mse = rss / n
    ss_tot = float(np.sum((y - np.mean(y)) ** 2))
    r2 = 1.0 - rss / ss_tot if ss_tot > 1e-12 else 0.0

    sigma2 = max(mse, 1e-12)
    log_lik = -0.5 * n * (np.log(2.0 * np.pi) + np.log(sigma2) + 1.0)
    # Count variance parameter sigma^2 in addition to mean parameters
    p = k_mean_params + 1
    aic = 2.0 * p - 2.0 * log_lik
    aicc = aic + (2.0 * p * (p + 1.0)) / (n - p - 1.0) if n > p + 1 else float("inf")
    bic = p * np.log(n) - 2.0 * log_lik
    return rss, mse, r2, float(log_lik), float(aicc), float(bic)


def fit_novelty_models(
    control_orientations: Sequence[float],
    control_responses: Sequence[float],
    oddball_orientations: Sequence[float],
    oddball_responses: Sequence[float],
    *,
    standard_orientation: float = 0.0,
    period: float = 180.0,
    n_splits: int = 5,
    seed: int = 0,
    use_parametric_tuning: bool = False,
) -> NoveltyModelComparison:
    """Compare null, additive, multiplicative, subtractive, and affine novelty models.

    Parameters
    ----------
    control_orientations, control_responses : 1D sequences
        Trial-level orientations (degrees) and evoked responses from the control
        (equiprobable / shuffled) block.
    oddball_orientations, oddball_responses : 1D sequences
        Trial-level orientations (degrees) and evoked responses from the oddball
        block (including standards and orientation deviants).
    standard_orientation : float
        Expected standard orientation (degrees, default 0.0).
    """
    c_ori = np.asarray(control_orientations, dtype=float)
    c_resp = np.asarray(control_responses, dtype=float)
    c_valid = np.isfinite(c_ori) & np.isfinite(c_resp)
    c_ori, c_resp = c_ori[c_valid], c_resp[c_valid]

    o_ori = np.asarray(oddball_orientations, dtype=float)
    o_resp = np.asarray(oddball_responses, dtype=float)
    o_valid = np.isfinite(o_ori) & np.isfinite(o_resp)
    o_ori, o_resp = o_ori[o_valid], o_resp[o_valid]

    if c_resp.size < 2:
        raise ValueError("Need at least 2 finite control trials")
    if o_resp.size < 4:
        raise ValueError("Need at least 4 finite oddball trials")

    x_ctrl, ctrl_means = _predict_control_responses(
        c_ori, c_resp, o_ori, period=period, use_parametric_tuning=use_parametric_tuning
    )
    d_norm = circular_orientation_distance(o_ori, standard_orientation, period=period) / (period / 2.0)

    osi = orientation_selectivity_index(list(ctrl_means.keys()), list(ctrl_means.values()), period=period)

    is_std = d_norm <= 1e-6
    if np.any(is_std) and np.any(~is_std):
        mu_std = float(np.mean(o_resp[is_std]))
        mu_dev = float(np.mean(o_resp[~is_std]))
        denom = abs(mu_dev) + abs(mu_std)
        mismatch_idx = float((mu_dev - mu_std) / denom) if denom > 1e-12 else 0.0
    else:
        mismatch_idx = float("nan")

    # Fit all 5 competing hypotheses on full data
    fits: Dict[str, ModelFit] = {}
    for name in MODEL_NAMES:
        params, y_hat = _fit_single_model(name, x_ctrl, d_norm, o_resp)
        rss, mse, r2, ll, aicc, bic = _gaussian_criteria(o_resp, y_hat, _MODEL_PARAM_COUNTS[name])
        fits[name] = ModelFit(
            name=name,
            params=params,
            n_params=_MODEL_PARAM_COUNTS[name],
            n_obs=int(o_resp.size),
            rss=rss,
            mse=mse,
            r2=r2,
            log_likelihood=ll,
            aicc=aicc,
            bic=bic,
        )

    # Akaike weights from AICc
    aicc_vals = np.array([fits[m].aicc for m in MODEL_NAMES], dtype=float)
    min_aicc = float(np.min(aicc_vals))
    if np.isfinite(min_aicc):
        deltas = aicc_vals - min_aicc
        raw_w = np.exp(-0.5 * np.clip(deltas, 0.0, 500.0))
        weights = raw_w / np.sum(raw_w)
    else:
        deltas = np.zeros_like(aicc_vals)
        weights = np.full_like(aicc_vals, 1.0 / len(MODEL_NAMES))

    for m, d_val, w_val in zip(MODEL_NAMES, deltas, weights):
        fits[m].delta_aicc = float(d_val)
        fits[m].akaike_weight = float(w_val)

    # Stratified K-fold cross-validation across oddball trials
    ori_labels = np.round(np.mod(o_ori, period), 4)
    eff_splits = min(n_splits, int(o_resp.size))
    folds = _stratified_folds(ori_labels, eff_splits, np.random.default_rng(seed))
    ss_tot = float(np.sum((o_resp - np.mean(o_resp)) ** 2))

    for name in MODEL_NAMES:
        preds = np.empty_like(o_resp)
        for test_idx in folds:
            train_mask = np.ones(o_resp.size, dtype=bool)
            train_mask[test_idx] = False
            params_fold, _ = _fit_single_model(
                name, x_ctrl[train_mask], d_norm[train_mask], o_resp[train_mask]
            )
            preds[test_idx] = _predict_single_model(name, params_fold, x_ctrl[test_idx], d_norm[test_idx])
        cv_rss = float(np.sum((o_resp - preds) ** 2))
        fits[name].cv_mse = cv_rss / o_resp.size
        fits[name].cv_r2 = 1.0 - cv_rss / ss_tot if ss_tot > 1e-12 else 0.0

    best_aicc = min(MODEL_NAMES, key=lambda m: fits[m].aicc)
    best_bic = min(MODEL_NAMES, key=lambda m: fits[m].bic)
    best_cv = min(MODEL_NAMES, key=lambda m: fits[m].cv_mse)

    return NoveltyModelComparison(
        models=fits,
        best_model_aicc=best_aicc,
        best_model_bic=best_bic,
        best_model_cv=best_cv,
        osi=osi,
        mismatch_index=mismatch_idx,
        standard_orientation=float(standard_orientation),
        n_control_trials=int(c_resp.size),
        n_oddball_trials=int(o_resp.size),
    )


def bootstrap_novelty_models(
    control_orientations: Sequence[float],
    control_responses: Sequence[float],
    oddball_orientations: Sequence[float],
    oddball_responses: Sequence[float],
    *,
    standard_orientation: float = 0.0,
    period: float = 180.0,
    n_bootstrap: int = 200,
    ci_level: float = 0.95,
    seed: int = 0,
    use_parametric_tuning: bool = False,
) -> BootstrapSummary:
    """Estimate parameter CIs and model-selection stability via stratified bootstrap.

    Resamples both control trials and oddball trials with replacement within
    each stimulus orientation, propagating uncertainty from both blocks.
    """
    if n_bootstrap < 10:
        raise ValueError("n_bootstrap must be >= 10")
    if not (0.0 < ci_level < 1.0):
        raise ValueError("ci_level must be strictly between 0 and 1")

    c_ori = np.asarray(control_orientations, dtype=float)
    c_resp = np.asarray(control_responses, dtype=float)
    c_valid = np.isfinite(c_ori) & np.isfinite(c_resp)
    c_ori, c_resp = c_ori[c_valid], c_resp[c_valid]

    o_ori = np.asarray(oddball_orientations, dtype=float)
    o_resp = np.asarray(oddball_responses, dtype=float)
    o_valid = np.isfinite(o_ori) & np.isfinite(o_resp)
    o_ori, o_resp = o_ori[o_valid], o_resp[o_valid]

    c_groups = [np.flatnonzero(np.round(np.mod(c_ori, period), 4) == o) for o in np.unique(np.round(np.mod(c_ori, period), 4))]
    o_groups = [np.flatnonzero(np.round(np.mod(o_ori, period), 4) == o) for o in np.unique(np.round(np.mod(o_ori, period), 4))]

    rng = np.random.default_rng(seed)
    param_samples: Dict[str, List[float]] = {
        "additive.offset": [],
        "multiplicative.gain": [],
        "subtractive.distance_slope": [],
        "affine.gain": [],
        "affine.offset": [],
    }
    delta_samples: Dict[str, List[float]] = {m: [] for m in MODEL_NAMES}
    win_counts: Dict[str, int] = dict.fromkeys(MODEL_NAMES, 0)

    for _ in range(n_bootstrap):
        c_idx = np.concatenate([rng.choice(g, size=g.size, replace=True) for g in c_groups])
        o_idx = np.concatenate([rng.choice(g, size=g.size, replace=True) for g in o_groups])

        x_b, _ = _predict_control_responses(
            c_ori[c_idx], c_resp[c_idx], o_ori[o_idx], period=period, use_parametric_tuning=use_parametric_tuning
        )
        d_b = circular_orientation_distance(o_ori[o_idx], standard_orientation, period=period) / (period / 2.0)
        y_b = o_resp[o_idx]

        aiccs: Dict[str, float] = {}
        for name in MODEL_NAMES:
            params, y_hat = _fit_single_model(name, x_b, d_b, y_b)
            _, _, _, _, aicc, _ = _gaussian_criteria(y_b, y_hat, _MODEL_PARAM_COUNTS[name])
            aiccs[name] = aicc
            for p_key, p_val in params.items():
                param_samples[f"{name}.{p_key}"].append(p_val)

        min_aicc = min(aiccs.values())
        winner = min(MODEL_NAMES, key=lambda m: aiccs[m])
        win_counts[winner] += 1
        for name in MODEL_NAMES:
            delta_samples[name].append(aiccs[name] - min_aicc)

    alpha = 0.5 * (1.0 - ci_level)
    q_lo, q_hi = 100.0 * alpha, 100.0 * (1.0 - alpha)

    def _summarize(vals: List[float]) -> Tuple[float, float, float]:
        arr = np.asarray(vals, dtype=float)
        return (
            float(np.nanmedian(arr)),
            float(np.nanpercentile(arr, q_lo)),
            float(np.nanpercentile(arr, q_hi)),
        )

    return BootstrapSummary(
        n_bootstrap=n_bootstrap,
        ci_level=ci_level,
        parameter_ci={k: _summarize(v) for k, v in param_samples.items()},
        delta_aicc_ci={k: _summarize(v) for k, v in delta_samples.items()},
        model_selection_freq_aicc={m: win_counts[m] / n_bootstrap for m in MODEL_NAMES},
    )


def evaluate_population_novelty(
    control_orientations: Sequence[float],
    control_responses: np.ndarray,
    oddball_orientations: Sequence[float],
    oddball_responses: np.ndarray,
    *,
    unit_ids: Optional[Sequence] = None,
    standard_orientation: float = 0.0,
    period: float = 180.0,
    n_splits: int = 5,
    seed: int = 0,
    use_parametric_tuning: bool = False,
) -> pd.DataFrame:
    """Run Project 3 novelty model comparison across all units in a population.

    Parameters
    ----------
    control_responses : ndarray, shape (n_control_trials, n_units)
    oddball_responses : ndarray, shape (n_oddball_trials, n_units)
    """
    c_mat = np.asarray(control_responses, dtype=float)
    o_mat = np.asarray(oddball_responses, dtype=float)
    if c_mat.ndim == 1:
        c_mat = c_mat[:, None]
    if o_mat.ndim == 1:
        o_mat = o_mat[:, None]
    if c_mat.shape[1] != o_mat.shape[1]:
        raise ValueError("control_responses and oddball_responses must have the same number of units")

    n_units = c_mat.shape[1]
    ids = np.arange(n_units) if unit_ids is None else np.asarray(unit_ids)

    rows = []
    for idx in range(n_units):
        res = fit_novelty_models(
            control_orientations,
            c_mat[:, idx],
            oddball_orientations,
            o_mat[:, idx],
            standard_orientation=standard_orientation,
            period=period,
            n_splits=n_splits,
            seed=seed + idx,
            use_parametric_tuning=use_parametric_tuning,
        )
        row = {
            "unit_id": ids[idx],
            "best_model_aicc": res.best_model_aicc,
            "best_model_bic": res.best_model_bic,
            "best_model_cv": res.best_model_cv,
            "osi": res.osi,
            "mismatch_index": res.mismatch_index,
            "additive_offset": res.models["additive"].params["offset"],
            "multiplicative_gain": res.models["multiplicative"].params["gain"],
            "subtractive_slope": res.models["subtractive"].params["distance_slope"],
            "affine_gain": res.models["affine"].params["gain"],
            "affine_offset": res.models["affine"].params["offset"],
        }
        for name in MODEL_NAMES:
            row[f"aicc_{name}"] = res.models[name].aicc
            row[f"weight_{name}"] = res.models[name].akaike_weight
            row[f"cv_r2_{name}"] = res.models[name].cv_r2
        rows.append(row)

    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Shared population decoding metrics (Analysis Plan Figure 13)
# ---------------------------------------------------------------------------


def _oas_shrinkage(residuals: np.ndarray, sample_cov: np.ndarray) -> float:
    """Oracle Approximating Shrinkage (Chen et al., 2010) toward scaled identity."""
    n, d = residuals.shape
    if d <= 1 or n <= 1:
        return 1.0
    trace_s = float(np.trace(sample_cov))
    if trace_s <= 1e-12:
        return 1.0
    trace_s2 = float(np.sum(sample_cov * sample_cov))
    num = (1.0 - 2.0 / d) * trace_s2 + trace_s * trace_s
    den = (n + 1.0 - 2.0 / d) * (trace_s2 - (trace_s * trace_s) / d)
    if den <= 1e-12:
        return 1.0
    return float(np.clip(num / den, 0.0, 1.0))


def mahalanobis_distance(
    responses_a: np.ndarray,
    responses_b: np.ndarray,
    *,
    shrinkage: Optional[float] = None,
) -> float:
    """Shrinkage-regularized Mahalanobis distance between two response conditions.

    Uses the pooled within-class covariance regularized toward ``(tr(S)/d) I``
    (via Oracle Approximating Shrinkage when ``shrinkage is None``), ensuring
    well-conditioned distances even when ``n_units > n_trials``.
    """
    A = np.asarray(responses_a, dtype=float)
    B = np.asarray(responses_b, dtype=float)
    if A.ndim == 1:
        A = A[:, None]
    if B.ndim == 1:
        B = B[:, None]
    if A.shape[1] != B.shape[1]:
        raise ValueError("responses_a and responses_b must have the same number of units")

    A = A[np.all(np.isfinite(A), axis=1)]
    B = B[np.all(np.isfinite(B), axis=1)]
    if A.shape[0] < 2 or B.shape[0] < 2:
        raise ValueError("Each condition requires at least 2 finite trials")

    mu_a = np.mean(A, axis=0)
    mu_b = np.mean(B, axis=0)
    diff = mu_a - mu_b

    res_a = A - mu_a
    res_b = B - mu_b
    dof = A.shape[0] + B.shape[0] - 2
    cov = (res_a.T @ res_a + res_b.T @ res_b) / dof

    d = cov.shape[0]
    lam = _oas_shrinkage(np.vstack([res_a, res_b]), cov) if shrinkage is None else float(shrinkage)
    if not (0.0 <= lam <= 1.0):
        raise ValueError("shrinkage must lie in [0, 1]")

    mu_var = max(float(np.trace(cov)) / d, 1e-12)
    cov_reg = (1.0 - lam) * cov + lam * mu_var * np.eye(d)
    # Solve cov_reg @ v = diff without explicit matrix inversion
    solved = np.linalg.solve(cov_reg, diff)
    dist_sq = max(float(np.dot(diff, solved)), 0.0)
    return float(np.sqrt(dist_sq))


def _mutual_information_from_confusion(cm: np.ndarray) -> float:
    """Compute Miller-Madow bias-corrected mutual information (bits) from confusion matrix."""
    n = float(np.sum(cm))
    if n <= 0:
        return 0.0
    p_xy = cm / n
    p_x = np.sum(p_xy, axis=1, keepdims=True)
    p_y = np.sum(p_xy, axis=0, keepdims=True)
    nz = p_xy > 0
    mi_raw = float(np.sum(p_xy[nz] * np.log2(p_xy[nz] / (p_x @ p_y)[nz])))
    # Miller-Madow bias correction: ((|X_obs|-1)(|Y_obs|-1)) / (2 * N * ln 2)
    nx = int(np.sum(p_x > 0))
    ny = int(np.sum(p_y > 0))
    bias = ((nx - 1) * (ny - 1)) / (2.0 * n * np.log(2.0))
    return float(max(mi_raw - bias, 0.0))


def decode_conditions_cv(
    responses: np.ndarray,
    labels: Sequence,
    *,
    n_splits: int = 5,
    alpha: float = 1.0,
    seed: int = 0,
) -> DecodingResult:
    """Stratified K-fold cross-validated linear ridge decoder for condition labels.

    Standardizes unit features strictly inside each training fold to prevent
    data leakage. Returns accuracy, macro-F1, confusion matrix, and
    Miller-Madow bias-corrected mutual information (bits).
    """
    X = np.asarray(responses, dtype=float)
    y = np.asarray(labels)
    if X.ndim == 1:
        X = X[:, None]
    if X.shape[0] != y.shape[0]:
        raise ValueError("responses and labels must have the same number of trials")
    if alpha <= 0:
        raise ValueError("alpha must be positive")

    valid = np.all(np.isfinite(X), axis=1)
    X = X[valid]
    y = y[valid]

    classes, y_int = np.unique(y, return_inverse=True)
    n_classes = classes.shape[0]
    if n_classes < 2:
        raise ValueError("Decoding requires at least 2 distinct classes")
    min_class_count = int(np.min(np.bincount(y_int)))
    eff_splits = min(n_splits, min_class_count)
    if eff_splits < 2:
        raise ValueError("Each class must have at least 2 trials for cross-validation")

    folds = _stratified_folds(y_int, eff_splits, np.random.default_rng(seed))
    y_pred = np.empty_like(y_int)
    n_trials, n_units = X.shape

    for test_idx in folds:
        train_mask = np.ones(n_trials, dtype=bool)
        train_mask[test_idx] = False
        X_tr, y_tr = X[train_mask], y_int[train_mask]
        X_te = X[test_idx]

        mean = np.mean(X_tr, axis=0)
        std = np.std(X_tr, axis=0)
        std = np.where(std > 1e-12, std, 1.0)
        Z_tr = (X_tr - mean) / std
        Z_te = (X_te - mean) / std

        Y_oh = np.eye(n_classes, dtype=float)[y_tr]
        # Intercept is unpenalized by centering Y and Z_tr (already zero-mean)
        y_mean = np.mean(Y_oh, axis=0)
        Y_centered = Y_oh - y_mean

        if n_units <= Z_tr.shape[0]:
            gram = Z_tr.T @ Z_tr + alpha * np.eye(n_units)
            weights = np.linalg.solve(gram, Z_tr.T @ Y_centered)
            scores = Z_te @ weights + y_mean
        else:
            # Dual ridge form for high-dimensional populations (n_units > n_train)
            kernel = Z_tr @ Z_tr.T + alpha * np.eye(Z_tr.shape[0])
            dual = np.linalg.solve(kernel, Y_centered)
            scores = (Z_te @ Z_tr.T) @ dual + y_mean

        y_pred[test_idx] = np.argmax(scores, axis=1)

    cm = np.zeros((n_classes, n_classes), dtype=int)
    for t_cls, p_cls in zip(y_int, y_pred):
        cm[t_cls, p_cls] += 1

    accuracy = float(np.trace(cm) / np.sum(cm))
    per_class_f1: Dict[object, float] = {}
    for c_idx, cls in enumerate(classes):
        tp = float(cm[c_idx, c_idx])
        fp = float(np.sum(cm[:, c_idx]) - tp)
        fn = float(np.sum(cm[c_idx, :]) - tp)
        denom = 2.0 * tp + fp + fn
        per_class_f1[cls.item() if hasattr(cls, "item") else cls] = (2.0 * tp / denom) if denom > 0 else 0.0

    macro_f1 = float(np.mean(list(per_class_f1.values())))
    mi_bits = _mutual_information_from_confusion(cm)

    return DecodingResult(
        accuracy=accuracy,
        macro_f1=macro_f1,
        per_class_f1=per_class_f1,
        confusion_matrix=cm,
        classes=classes,
        mutual_information_bits=mi_bits,
        n_trials=int(n_trials),
        n_splits=int(eff_splits),
    )
