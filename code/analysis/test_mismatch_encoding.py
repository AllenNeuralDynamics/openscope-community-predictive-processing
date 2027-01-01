"""Unit and PyNWB integration tests for Project 3 mismatch-encoding analysis."""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest
from mismatch_encoding import (
    bootstrap_novelty_models,
    circular_orientation_distance,
    classify_oddball_trials,
    decode_conditions_cv,
    evaluate_population_novelty,
    extract_imaging_responses,
    extract_nwb_stimulus_table,
    extract_spike_psth,
    fit_novelty_models,
    fit_orientation_tuning_curve,
    load_nwb_responses,
    mahalanobis_distance,
    normalize_stimulus_table,
    orientation_selectivity_index,
)

# ---------------------------------------------------------------------------
# Stimulus normalization & circular orientation distance
# ---------------------------------------------------------------------------


def test_circular_orientation_distance_periodicity():
    assert np.isclose(circular_orientation_distance(0.0, 0.0, period=180.0), 0.0)
    assert np.isclose(circular_orientation_distance(45.0, 0.0, period=180.0), 45.0)
    assert np.isclose(circular_orientation_distance(90.0, 0.0, period=180.0), 90.0)
    assert np.isclose(circular_orientation_distance(135.0, 0.0, period=180.0), 45.0)
    assert np.isclose(circular_orientation_distance(180.0, 0.0, period=180.0), 0.0)
    assert np.isclose(circular_orientation_distance(170.0, 10.0, period=180.0), 20.0)
    assert np.isclose(circular_orientation_distance(270.0, 0.0, period=360.0), 90.0)


def test_normalize_stimulus_table_radians_and_degrees():
    rad_df = pd.DataFrame(
        {
            "start_time": [1.0, 2.0, 3.0, 4.0],
            "stop_time": [1.343, 2.343, 3.343, 4.343],
            "orientation": [0.0, np.pi / 4.0, np.pi / 2.0, np.pi],
            "contrast": [1.0, 1.0, 1.0, 0.0],
            "temporal_frequency": [2.0, 2.0, 0.0, 2.0],
        }
    )
    norm = normalize_stimulus_table(rad_df)
    np.testing.assert_allclose(norm["orientation_deg"].to_numpy(), [0.0, 45.0, 90.0, 0.0], atol=1e-3)

    classes = classify_oddball_trials(norm, standard_orientation=0.0)
    assert list(classes) == ["standard", "orientation_45", "halt", "omission"]

    # Mindscope capitalized degree schema with explicit Trial_Type preserved
    deg_df = pd.DataFrame(
        {
            "start_time": [1.0, 2.0, 3.0],
            "Orientation": [0.0, 45.0, 225.0],
            "Contrast": [1.0, 1.0, 1.0],
            "Temporal_Frequency": [2.0, 2.0, 2.0],
            "Trial_Type": ["standard", "orientation_45", "orientation_90"],
            "Block_Type": ["standard_oddball"] * 3,
        }
    )
    norm_deg = normalize_stimulus_table(deg_df)
    np.testing.assert_allclose(norm_deg["orientation_deg"].to_numpy(), [0.0, 45.0, 45.0], atol=1e-3)
    assert list(classify_oddball_trials(norm_deg)) == ["standard", "orientation_45", "orientation_90"]


# ---------------------------------------------------------------------------
# Cross-modality event-aligned response extraction
# ---------------------------------------------------------------------------


def test_extract_imaging_responses_jitter_and_nan_gap_handling():
    rng = np.random.default_rng(7)
    rate = 100.0
    n_samples = 1500
    # Slight timestamp jitter should NOT drop trials
    ts = np.arange(n_samples) / rate + rng.normal(0.0, 0.0005, size=n_samples)
    ts = np.maximum.accumulate(ts)
    # Construct 2 ROIs: ROI 0 has a +3 step during [0, 0.343] s after each event;
    # ROI 1 has constant baseline noise only.
    events = np.array([2.0, 5.0, 8.0, 11.0])
    traces = rng.normal(0.0, 0.1, size=(n_samples, 2))
    for t0 in events:
        in_resp = (ts >= t0) & (ts <= t0 + 0.343)
        traces[in_resp, 0] += 3.0

    # Inject a NaN dropout across the entire 3rd trial's response window
    traces[(ts >= 7.9) & (ts <= 8.5), :] = np.nan

    res = extract_imaging_responses(
        traces,
        ts,
        events,
        pre_window=0.5,
        post_window=0.6,
        response_window=(0.0, 0.343),
        baseline_mode="subtract",
    )
    assert res.modality == "imaging"
    assert res.traces.shape[0] == 4
    assert res.traces.shape[2] == 2
    assert list(res.valid_trials) == [True, True, False, True]
    # Valid trials recover the +3 evoked response on ROI 0 and ~0 on ROI 1
    assert np.allclose(res.responses[res.valid_trials, 0], 3.0, atol=0.15)
    assert np.allclose(res.responses[res.valid_trials, 1], 0.0, atol=0.15)
    assert np.all(np.isnan(res.responses[2, :]))


def test_extract_imaging_responses_starting_time_and_rate():
    rate = 50.0
    n_samples = 500
    traces = np.zeros((n_samples, 1))
    # Event at t = 4.0 s (starting_time = 1.0 -> sample index 150)
    traces[150:170, 0] = 2.0
    res = extract_imaging_responses(
        traces,
        timestamps=None,
        event_times=[4.0],
        starting_time=1.0,
        rate=rate,
        pre_window=0.4,
        post_window=0.5,
        response_window=(0.0, 0.3),
        baseline_mode="subtract",
    )
    assert bool(res.valid_trials[0]) is True
    assert np.isclose(res.responses[0, 0], 2.0, atol=1e-6)


def test_extract_imaging_responses_exact_sample_after_nan_or_gap():
    """Exact timestamp hits adjacent to a NaN dropout or gap must not become NaN."""
    ts = np.arange(100, dtype=float) * 0.1
    traces = np.full((100, 1), 2.0, dtype=float)
    traces[49, 0] = np.nan
    traces[50, 0] = 5.0

    # Exact hit at ts[50] = 5.0 immediately after NaN at ts[49] = 4.9
    res = extract_imaging_responses(
        traces,
        ts,
        event_times=[5.0],
        pre_window=0.2,
        post_window=0.3,
        response_window=(0.0, 0.0),
        baseline_mode="raw",
    )
    t0_idx = int(np.argmin(np.abs(res.time_axis)))
    assert np.isclose(res.traces[0, t0_idx, 0], 5.0, atol=1e-9)
    assert np.isclose(res.responses[0, 0], 5.0, atol=1e-9)
    # Sample at -0.1 s (ts[49]) remains NaN
    assert np.isnan(res.traces[0, t0_idx - 1, 0])

    # Strictly interior query between NaN (4.9) and finite (5.0) must remain NaN
    res_mid = extract_imaging_responses(
        traces,
        ts,
        event_times=[4.95],
        pre_window=0.2,
        post_window=0.3,
        response_window=(0.0, 0.0),
        baseline_mode="raw",
    )
    assert np.isnan(res_mid.responses[0, 0])

    # Exact hit immediately after a large recording gap (ts[50] - ts[49] > max_gap)
    ts_gap = np.concatenate([np.arange(50, dtype=float) * 0.1, 10.0 + np.arange(50, dtype=float) * 0.1])
    traces_gap = np.full((100, 1), 1.0, dtype=float)
    traces_gap[50, 0] = 7.0
    res_gap = extract_imaging_responses(
        traces_gap,
        ts_gap,
        event_times=[10.0],
        pre_window=0.2,
        post_window=0.3,
        response_window=(0.0, 0.0),
        baseline_mode="raw",
    )
    t0_gap = int(np.argmin(np.abs(res_gap.time_axis)))
    assert np.isclose(res_gap.traces[0, t0_gap, 0], 7.0, atol=1e-9)
    assert np.isclose(res_gap.responses[0, 0], 7.0, atol=1e-9)
    # Query strictly inside the gap (9.9 s) stays NaN
    assert np.isnan(res_gap.traces[0, t0_gap - 1, 0])


def test_extract_spike_psth_exact_firing_rate():
    # Unit 0 fires 1 spike in every 25ms bin during [0.0, 0.25) -> 40 Hz evoked
    # Unit 1 has zero spikes (must not error)
    events = [2.0, 4.0, 6.0]
    unit0_spikes = []
    for t0 in events:
        # 2 spikes per 0.05s bin in [0, 0.25) -> 40 Hz
        for offset in np.arange(0.01, 0.25, 0.025):
            unit0_spikes.append(t0 + offset)
    res = extract_spike_psth(
        [np.array(unit0_spikes), np.array([])],
        events,
        pre_window=0.5,
        post_window=0.5,
        bin_size=0.05,
        response_window=(0.0, 0.25),
        baseline_mode="raw",
    )
    assert res.modality == "spikes"
    assert np.all(res.valid_trials)
    np.testing.assert_allclose(res.responses[:, 0], 40.0, atol=1e-6)
    np.testing.assert_allclose(res.responses[:, 1], 0.0, atol=1e-6)


# ---------------------------------------------------------------------------
# Project 3 novelty model recovery & bootstrap tests
# ---------------------------------------------------------------------------


def _synthetic_tuning(orientations_deg: np.ndarray, pref_deg: float = 0.0, baseline: float = 1.0, amp: float = 3.0) -> np.ndarray:
    rad = 2.0 * np.pi * (orientations_deg - pref_deg) / 180.0
    return baseline + amp * 0.5 * (1.0 + np.cos(rad))


@pytest.mark.parametrize(
    "true_mechanism,expected_param_key,expected_param_val",
    [
        ("additive", "offset", 1.8),
        ("multiplicative", "gain", 2.0),
        ("subtractive", "distance_slope", 2.5),
        ("affine", "gain", 1.8),
    ],
)
def test_fit_novelty_models_recovers_ground_truth(true_mechanism, expected_param_key, expected_param_val):
    rng = np.random.default_rng(1234)
    ctrl_oris = np.repeat(np.arange(0.0, 180.0, 22.5), 25)
    # Use a unit tuned to 22.5 deg so r_ctrl(0), r_ctrl(45), r_ctrl(90) are distinct
    # and not collinear with feature distance d(theta, 0).
    ctrl_true = _synthetic_tuning(ctrl_oris, pref_deg=22.5, baseline=0.8, amp=3.0)
    ctrl_resp = ctrl_true + rng.normal(0.0, 0.15, size=ctrl_oris.size)

    # Oddball block with standards (0 deg) and deviants (45 deg, 90 deg, 135 deg)
    odd_oris = np.concatenate([np.full(40, 0.0), np.full(25, 45.0), np.full(25, 90.0), np.full(25, 135.0)])
    base_odd = _synthetic_tuning(odd_oris, pref_deg=22.5, baseline=0.8, amp=3.0)
    d_norm = circular_orientation_distance(odd_oris, 0.0, period=180.0) / 90.0

    if true_mechanism == "additive":
        mean_odd = base_odd + 1.8
    elif true_mechanism == "multiplicative":
        mean_odd = 2.0 * base_odd
    elif true_mechanism == "subtractive":
        mean_odd = base_odd + 2.5 * d_norm
    elif true_mechanism == "affine":
        mean_odd = 1.8 * base_odd + 1.2
    else:
        raise AssertionError(true_mechanism)

    odd_resp = mean_odd + rng.normal(0.0, 0.15, size=odd_oris.size)

    comp = fit_novelty_models(
        ctrl_oris, ctrl_resp, odd_oris, odd_resp, standard_orientation=0.0, n_splits=5, seed=0
    )

    assert comp.best_model_aicc == true_mechanism
    assert comp.best_model_bic == true_mechanism
    assert comp.best_model_cv == true_mechanism
    # Note: nested superset 'affine' (k=2) naturally shares up to ~27% AICc weight
    # with true 1-parameter models, while non-nested wrong models get ~0 weight.
    assert comp.models[true_mechanism].akaike_weight > 0.50
    for other in ("null", "additive", "multiplicative", "subtractive"):
        if other != true_mechanism and true_mechanism != "affine":
            assert comp.models[other].akaike_weight < 1e-3
    assert comp.models[true_mechanism].cv_r2 > 0.90
    assert np.isclose(comp.models[true_mechanism].params[expected_param_key], expected_param_val, atol=0.15)


def test_fit_novelty_models_null_population_specificity():
    """Under no novelty modulation, BIC selects 'null' for the vast majority of units."""
    rng = np.random.default_rng(2026)
    # 70 control repeats per orientation matches sequential_control_block in generate_experiment_csv.py
    ctrl_oris = np.repeat(np.arange(0.0, 180.0, 22.5), 70)
    odd_oris = np.concatenate([np.full(40, 0.0), np.full(25, 45.0), np.full(25, 90.0), np.full(25, 135.0)])
    base_c = _synthetic_tuning(ctrl_oris, pref_deg=22.5, baseline=0.8, amp=3.0)
    base_o = _synthetic_tuning(odd_oris, pref_deg=22.5, baseline=0.8, amp=3.0)

    n_units = 20
    ctrl_mat = base_c[:, None] + rng.normal(0.0, 0.15, size=(ctrl_oris.size, n_units))
    odd_mat = base_o[:, None] + rng.normal(0.0, 0.15, size=(odd_oris.size, n_units))
    summary = evaluate_population_novelty(ctrl_oris, ctrl_mat, odd_oris, odd_mat, seed=0)

    assert (summary["best_model_bic"] == "null").mean() >= 0.85
    assert np.all(np.abs(summary["additive_offset"]) < 0.1)
    assert np.all(np.abs(summary["multiplicative_gain"] - 1.0) < 0.05)
    assert np.all(np.abs(summary["subtractive_slope"]) < 0.15)


def test_population_evaluation_and_bootstrap_reproducibility():
    rng = np.random.default_rng(42)
    ctrl_oris = np.repeat([0.0, 45.0, 90.0, 135.0], 20)
    odd_oris = np.concatenate([np.full(30, 0.0), np.full(20, 45.0), np.full(20, 90.0), np.full(20, 135.0)])
    d_norm = circular_orientation_distance(odd_oris, 0.0) / 90.0

    base_c = _synthetic_tuning(ctrl_oris, pref_deg=22.5, baseline=0.5, amp=2.5)
    base_o = _synthetic_tuning(odd_oris, pref_deg=22.5, baseline=0.5, amp=2.5)

    ctrl_mat = np.column_stack([base_c + rng.normal(0, 0.15, size=base_c.size) for _ in range(3)])
    odd_mat = np.column_stack(
        [
            base_o + 1.5 + rng.normal(0, 0.15, size=base_o.size),  # additive
            1.9 * base_o + rng.normal(0, 0.15, size=base_o.size),  # multiplicative
            base_o + 2.2 * d_norm + rng.normal(0, 0.15, size=base_o.size),  # subtractive
        ]
    )

    summary = evaluate_population_novelty(
        ctrl_oris, ctrl_mat, odd_oris, odd_mat, unit_ids=["u_add", "u_mul", "u_sub"], seed=0
    )
    assert list(summary["unit_id"]) == ["u_add", "u_mul", "u_sub"]
    assert list(summary["best_model_aicc"]) == ["additive", "multiplicative", "subtractive"]

    # Bootstrap reproducibility and CI coverage for the subtractive unit
    boot_a = bootstrap_novelty_models(
        ctrl_oris, ctrl_mat[:, 2], odd_oris, odd_mat[:, 2], n_bootstrap=80, seed=99
    )
    boot_b = bootstrap_novelty_models(
        ctrl_oris, ctrl_mat[:, 2], odd_oris, odd_mat[:, 2], n_bootstrap=80, seed=99
    )
    assert boot_a.parameter_ci == boot_b.parameter_ci
    med, lo, hi = boot_a.parameter_ci["subtractive.distance_slope"]
    assert lo <= 2.2 <= hi
    assert np.isclose(med, 2.2, atol=0.25)
    assert boot_a.model_selection_freq_aicc["subtractive"] > 0.90


def test_orientation_tuning_curve_and_osi():
    oris = np.arange(0.0, 180.0, 22.5)
    sharp = np.where(oris == 45.0, 5.0, 0.0)
    flat = np.full_like(oris, 2.0)
    assert np.isclose(orientation_selectivity_index(oris, sharp), 1.0, atol=1e-6)
    assert np.isclose(orientation_selectivity_index(oris, flat), 0.0, atol=1e-6)

    y = _synthetic_tuning(oris, pref_deg=45.0, baseline=1.0, amp=4.0)
    _, r2 = fit_orientation_tuning_curve(oris, y)
    assert r2 > 0.999


# ---------------------------------------------------------------------------
# Shared population decoding metrics (Figure 13)
# ---------------------------------------------------------------------------


def test_mahalanobis_distance_high_dim_and_monotonicity():
    rng = np.random.default_rng(11)
    # High-dimensional regime: n_units (80) > n_trials (20 per condition)
    X_std = rng.normal(0.0, 1.0, size=(20, 80))
    X_near = rng.normal(0.3, 1.0, size=(20, 80))
    X_far = rng.normal(1.2, 1.0, size=(20, 80))

    d_near = mahalanobis_distance(X_std, X_near)
    d_far = mahalanobis_distance(X_std, X_far)
    assert np.isfinite(d_near) and np.isfinite(d_far)
    assert d_far > d_near > 0.0

    # Unit-permutation invariance
    perm = rng.permutation(80)
    assert np.isclose(mahalanobis_distance(X_std[:, perm], X_far[:, perm]), d_far, rtol=1e-6)


def test_decode_conditions_cv_separable_and_null():
    rng = np.random.default_rng(21)
    n_per = 25
    n_units = 30
    c0 = rng.normal(0.0, 0.5, size=(n_per, n_units))
    c1 = rng.normal(0.0, 0.5, size=(n_per, n_units))
    c2 = rng.normal(0.0, 0.5, size=(n_per, n_units))
    c0[:, :5] += 2.5
    c1[:, 5:10] += 2.5
    c2[:, 10:15] += 2.5

    X = np.vstack([c0, c1, c2])
    y = np.array(["standard"] * n_per + ["orientation_45"] * n_per + ["orientation_90"] * n_per)

    res = decode_conditions_cv(X, y, n_splits=5, alpha=1.0, seed=0)
    assert res.accuracy > 0.95
    assert res.macro_f1 > 0.95
    assert res.confusion_matrix.shape == (3, 3)
    assert res.mutual_information_bits > 1.2

    # Shuffled labels should yield chance accuracy (~1/3) and near-zero MI
    y_shuf = rng.permutation(y)
    res_null = decode_conditions_cv(X, y_shuf, n_splits=5, alpha=1.0, seed=0)
    assert res_null.accuracy < 0.55
    assert res_null.mutual_information_bits < 0.25


# ---------------------------------------------------------------------------
# End-to-end PyNWB integration tests (Neuropixels, Mesoscope, SLAP2 layouts)
# ---------------------------------------------------------------------------


def _make_base_nwb():
    pynwb = pytest.importorskip("pynwb")
    return pynwb.NWBFile(
        session_description="Synthetic OpenScope predictive processing session",
        identifier="test-session-001",
        session_start_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


def test_pynwb_neuropixels_end_to_end():
    nwb = _make_base_nwb()
    from pynwb.epoch import TimeIntervals

    # Two per-block interval tables matching Mindscope / Neuropixels NWBs
    ctrl_table = TimeIntervals(name="standard_control", description="Control orientations")
    ctrl_table.add_column(name="Orientation", description="Grating orientation (deg)")
    ctrl_table.add_column(name="Trial_Type", description="Trial type")
    odd_table = TimeIntervals(name="Sequence mismatch block_presentations", description="Oddball block")
    odd_table.add_column(name="Orientation", description="Grating orientation (deg)")
    odd_table.add_column(name="Trial_Type", description="Trial type")

    t = 2.0
    spike_times = []
    # 24 control trials (0, 45, 90 deg)
    for ori in [0.0, 45.0, 90.0] * 8:
        ctrl_table.add_row(start_time=t, stop_time=t + 0.343, Orientation=ori, Trial_Type="single")
        # Baseline tuning: 20 Hz at 0 deg, 12 Hz at 45 deg, 8 Hz at 90 deg
        n_sp = {0.0: 7, 45.0: 4, 90.0: 3}[ori]
        spike_times.extend(np.linspace(t + 0.02, t + 0.30, n_sp))
        t += 1.5

    # 24 oddball trials with pure multiplicative gain = 2.0
    for ori, ttype in ([0.0, "standard"], [45.0, "orientation_45"], [90.0, "orientation_90"]) * 8:
        odd_table.add_row(start_time=t, stop_time=t + 0.343, Orientation=ori, Trial_Type=ttype)
        n_sp = {0.0: 14, 45.0: 8, 90.0: 6}[ori]
        spike_times.extend(np.linspace(t + 0.02, t + 0.30, n_sp))
        t += 1.5

    nwb.add_time_intervals(ctrl_table)
    nwb.add_time_intervals(odd_table)
    nwb.add_unit(spike_times=np.sort(spike_times))

    stim_df = extract_nwb_stimulus_table(nwb)
    assert set(stim_df["stimulus_block"]) == {"standard_control", "Sequence mismatch block_presentations"}

    aligned = load_nwb_responses(
        nwb,
        stim_df["start_time"].to_numpy(),
        pre_window=0.5,
        post_window=0.5,
        bin_size=0.05,
        response_window=(0.0, 0.343),
        baseline_mode="raw",
    )
    assert aligned.modality == "spikes"

    ctrl_mask = (stim_df["stimulus_block"] == "standard_control").to_numpy()
    odd_mask = ~ctrl_mask
    comp = fit_novelty_models(
        stim_df.loc[ctrl_mask, "orientation_deg"],
        aligned.responses[ctrl_mask, 0],
        stim_df.loc[odd_mask, "orientation_deg"],
        aligned.responses[odd_mask, 0],
        standard_orientation=0.0,
    )
    assert comp.best_model_aicc == "multiplicative"
    assert np.isclose(comp.models["multiplicative"].params["gain"], 2.0, atol=0.1)


def test_pynwb_slap2_and_mesoscope_imaging_layouts():
    nwb = _make_base_nwb()
    from pynwb.epoch import TimeIntervals
    from pynwb.ophys import (
        Fluorescence,
        ImageSegmentation,
        OpticalChannel,
    )

    device = nwb.create_device(name="SLAP2")
    opt_chan = OpticalChannel(name="green", description="iGluSnFR3", emission_lambda=515.0)
    plane = nwb.create_imaging_plane(
        name="DMD1_plane",
        optical_channel=opt_chan,
        description="Dendritic plane",
        device=device,
        excitation_lambda=920.0,
        indicator="iGluSnFR3",
        location="VISp",
    )
    ophys = nwb.create_processing_module(name="ophys", description="SLAP2 ophys")
    img_seg = ImageSegmentation()
    ophys.add(img_seg)
    ps = img_seg.create_plane_segmentation(name="DMD1_seg", description="ROIs", imaging_plane=plane)
    ps.add_roi(pixel_mask=[(0, 0, 1.0)])
    ps.add_roi(pixel_mask=[(1, 1, 1.0)])
    rt_region = ps.create_roi_table_region(region=[0, 1], description="All ROIs")

    # SLAP2 mid/late-2025 layout: dF/F inside Fluorescence_DMD1 with starting_time + rate
    rate = 50.0
    n_samples = 1500
    ts = np.arange(n_samples) / rate
    data = np.zeros((n_samples, 2), dtype=float)

    stim = TimeIntervals(name="stimulus_presentations", description="SLAP2 stimuli")
    stim.add_column(name="orientation", description="Orientation in radians")
    for idx, ori_rad in enumerate([0.0, np.pi / 4.0, np.pi / 2.0]):
        t0 = 2.0 + idx * 3.0
        stim.add_row(start_time=t0, stop_time=t0 + 0.343, orientation=ori_rad)
        data[(ts >= t0) & (ts <= t0 + 0.343), 0] = 1.0 + idx
        data[(ts >= t0) & (ts <= t0 + 0.343), 1] = 0.5
    nwb.add_time_intervals(stim)

    fluo = Fluorescence(name="Fluorescence_DMD1")
    ophys.add(fluo)
    fluo.create_roi_response_series(
        name="DMD1_dFF_green",
        data=data,
        rois=rt_region,
        unit="dF/F",
        starting_time=0.0,
        rate=rate,
    )

    stim_df = extract_nwb_stimulus_table(nwb)
    np.testing.assert_allclose(stim_df["orientation_deg"].to_numpy(), [0.0, 45.0, 90.0], atol=1e-3)

    aligned = load_nwb_responses(
        nwb,
        stim_df["start_time"].to_numpy(),
        modality="imaging",
        baseline_mode="subtract",
    )
    assert aligned.modality == "imaging"
    assert aligned.responses.shape == (3, 2)
    np.testing.assert_allclose(aligned.responses[:, 0], [1.0, 2.0, 3.0], atol=0.1)
    np.testing.assert_allclose(aligned.responses[:, 1], [0.5, 0.5, 0.5], atol=0.1)


def test_pynwb_series_selection_when_dff_and_fluorescence_coexist():
    """Explicit series_name must reach Fluorescence containers even when DfOverF exists."""
    nwb = _make_base_nwb()
    from pynwb.ophys import (
        DfOverF,
        Fluorescence,
        ImageSegmentation,
        OpticalChannel,
    )

    device = nwb.create_device(name="SLAP2")
    opt_chan = OpticalChannel(name="green", description="iGluSnFR3", emission_lambda=515.0)
    plane = nwb.create_imaging_plane(
        name="DMD1_plane",
        optical_channel=opt_chan,
        description="Dendritic plane",
        device=device,
        excitation_lambda=920.0,
        indicator="iGluSnFR3",
        location="VISp",
    )
    ophys = nwb.create_processing_module(name="ophys", description="SLAP2 ophys")
    img_seg = ImageSegmentation()
    ophys.add(img_seg)
    ps = img_seg.create_plane_segmentation(name="DMD1_seg", description="ROIs", imaging_plane=plane)
    ps.add_roi(pixel_mask=[(0, 0, 1.0)])
    rt_region = ps.create_roi_table_region(region=[0], description="ROI 0")

    rate = 50.0
    n_samples = 600
    ts = np.arange(n_samples) / rate
    events = np.array([3.0, 7.0])
    dff_data = np.zeros((n_samples, 1), dtype=float)
    raw_data = np.zeros((n_samples, 1), dtype=float)
    for t0 in events:
        mask = (ts >= t0) & (ts <= t0 + 0.343)
        dff_data[mask, 0] = 2.0
        raw_data[mask, 0] = 9.0

    dff_container = DfOverF(name="DfOverF")
    ophys.add(dff_container)
    dff_container.create_roi_response_series(
        name="DMD1_DfOverF",
        data=dff_data,
        rois=rt_region,
        unit="dF/F",
        starting_time=0.0,
        rate=rate,
    )
    fluo_container = Fluorescence(name="Fluorescence_DMD1")
    ophys.add(fluo_container)
    fluo_container.create_roi_response_series(
        name="raw_DMD1",
        data=raw_data,
        rois=rt_region,
        unit="a.u.",
        starting_time=0.0,
        rate=rate,
    )

    # Default (series_name=None) prefers DfOverF
    res_default = load_nwb_responses(nwb, events, modality="imaging", baseline_mode="subtract")
    np.testing.assert_allclose(res_default.responses[:, 0], 2.0, atol=0.1)

    # Explicit lookup by inner series name, container name, or qualified path reaches Fluorescence
    for selector in ("raw_DMD1", "Fluorescence_DMD1", "Fluorescence_DMD1/raw_DMD1"):
        res_fluo = load_nwb_responses(
            nwb, events, modality="imaging", series_name=selector, baseline_mode="subtract"
        )
        np.testing.assert_allclose(res_fluo.responses[:, 0], 9.0, atol=0.1)

    with pytest.raises(KeyError, match="not found"):
        load_nwb_responses(nwb, events, modality="imaging", series_name="nonexistent")


def test_pynwb_1d_single_roi_series_with_unit_indices():
    """1D single-ROI RoiResponseSeries must support explicit unit_indices=[0]."""
    nwb = _make_base_nwb()
    from pynwb.ophys import (
        DfOverF,
        ImageSegmentation,
        OpticalChannel,
    )

    device = nwb.create_device(name="Mesoscope")
    opt_chan = OpticalChannel(name="green", description="GCaMP8m", emission_lambda=520.0)
    plane = nwb.create_imaging_plane(
        name="VISp_0",
        optical_channel=opt_chan,
        description="VISp depth 0",
        device=device,
        excitation_lambda=920.0,
        indicator="GCaMP8m",
        location="VISp",
    )
    visp = nwb.create_processing_module(name="VISp_0", description="Plane VISp_0")
    img_seg = ImageSegmentation(name="image_segmentation")
    visp.add(img_seg)
    ps = img_seg.create_plane_segmentation(name="roi_table", description="ROIs", imaging_plane=plane)
    ps.add_roi(image_mask=np.ones((4, 4), dtype=float))
    rt_region = ps.create_roi_table_region(region=[0], description="ROI 0")

    ts = np.linspace(0.0, 12.0, 361)
    data_1d = np.zeros(ts.size, dtype=float)
    events = np.array([3.0, 8.0])
    for t0 in events:
        data_1d[(ts >= t0) & (ts <= t0 + 0.343)] = 4.0

    dff = DfOverF(name="dff_timeseries")
    visp.add(dff)
    dff.create_roi_response_series(
        name="dff_timeseries",
        data=data_1d,
        rois=rt_region,
        unit="dF/F",
        timestamps=ts,
    )

    aligned = load_nwb_responses(
        nwb, events, plane_name="VISp_0", unit_indices=[0], baseline_mode="subtract"
    )
    assert aligned.responses.shape == (2, 1)
    assert list(aligned.unit_ids) == [0]
    np.testing.assert_allclose(aligned.responses[:, 0], 4.0, atol=0.1)


def test_pynwb_mesoscope_multiplane_layout():
    """Verify real Mesoscope layout (dff_timeseries, raw_timeseries, direct event_timeseries)."""
    nwb = _make_base_nwb()
    from pynwb.ophys import (
        DfOverF,
        Fluorescence,
        ImageSegmentation,
        OpticalChannel,
        RoiResponseSeries,
    )

    device = nwb.create_device(name="Mesoscope")
    opt_chan = OpticalChannel(name="green", description="GCaMP8m", emission_lambda=520.0)
    plane = nwb.create_imaging_plane(
        name="VISp_0",
        optical_channel=opt_chan,
        description="VISp depth 0",
        device=device,
        excitation_lambda=920.0,
        indicator="GCaMP8m",
        location="VISp",
    )
    visp = nwb.create_processing_module(name="VISp_0", description="Plane VISp_0")
    img_seg = ImageSegmentation(name="image_segmentation")
    visp.add(img_seg)
    ps = img_seg.create_plane_segmentation(name="roi_table", description="ROIs", imaging_plane=plane)
    ps.add_roi(image_mask=np.ones((4, 4), dtype=float))
    rt_region = ps.create_roi_table_region(region=[0], description="ROI 0")

    ts = np.linspace(0.0, 20.0, 601)
    dff_data = np.zeros((ts.size, 1), dtype=float)
    raw_data = np.zeros((ts.size, 1), dtype=float)
    evt_data = np.zeros((ts.size, 1), dtype=float)
    events = np.array([4.0, 10.0, 16.0])
    for t0 in events:
        mask = (ts >= t0) & (ts <= t0 + 0.343)
        dff_data[mask, 0] = 1.5
        raw_data[mask, 0] = 6.0
        evt_data[mask, 0] = 3.2

    # Matches docs/notebooks/examine_ophys_nwb.ipynb cell 26
    dff = DfOverF(name="dff_timeseries")
    visp.add(dff)
    dff.create_roi_response_series(
        name="dff_timeseries",
        data=dff_data,
        rois=rt_region,
        unit="dF/F",
        timestamps=ts,
    )
    raw = Fluorescence(name="raw_timeseries")
    visp.add(raw)
    raw.create_roi_response_series(
        name="ROI_fluorescence_timeseries",
        data=raw_data,
        rois=rt_region,
        unit="a.u.",
        timestamps=ts,
    )
    visp.add(
        RoiResponseSeries(
            name="event_timeseries",
            data=evt_data,
            rois=rt_region,
            unit="a.u.",
            timestamps=ts,
        )
    )

    aligned_dff = load_nwb_responses(nwb, events, plane_name="VISp_0", baseline_mode="subtract")
    assert aligned_dff.modality == "imaging"
    assert aligned_dff.responses.shape == (3, 1)
    np.testing.assert_allclose(aligned_dff.responses[:, 0], 1.5, atol=0.1)

    aligned_raw = load_nwb_responses(
        nwb, events, plane_name="VISp_0", series_name="ROI_fluorescence_timeseries", baseline_mode="subtract"
    )
    np.testing.assert_allclose(aligned_raw.responses[:, 0], 6.0, atol=0.1)

    aligned_evt = load_nwb_responses(
        nwb, events, plane_name="VISp_0", series_name="event_timeseries", baseline_mode="subtract"
    )
    np.testing.assert_allclose(aligned_evt.responses[:, 0], 3.2, atol=0.1)


def test_parametric_tuning_fallback_for_unseen_oddball_orientation():
    """Verify circular Fourier tuning fallback when oddball presents an orientation absent from control."""
    rng = np.random.default_rng(77)
    # Control only has 0, 45, 90, 135 deg; oddball includes 22.5 deg
    ctrl_oris = np.repeat([0.0, 45.0, 90.0, 135.0], 20)
    ctrl_resp = _synthetic_tuning(ctrl_oris, pref_deg=22.5, baseline=1.0, amp=3.0) + rng.normal(0, 0.1, ctrl_oris.size)
    odd_oris = np.concatenate([np.full(30, 0.0), np.full(25, 22.5), np.full(25, 90.0)])
    odd_resp = 2.0 * _synthetic_tuning(odd_oris, pref_deg=22.5, baseline=1.0, amp=3.0) + rng.normal(0, 0.1, odd_oris.size)

    comp = fit_novelty_models(ctrl_oris, ctrl_resp, odd_oris, odd_resp, standard_orientation=0.0)
    assert comp.best_model_aicc == "multiplicative"
    assert np.isclose(comp.models["multiplicative"].params["gain"], 2.0, atol=0.15)
