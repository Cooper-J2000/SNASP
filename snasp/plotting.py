from __future__ import annotations

from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from .rebin import Bin


def _colors(count: int):
    cmap = plt.get_cmap("tab20")
    return [cmap(index % 20) for index in range(count)]


def plot_timeline(path: Path, bins: list[Bin], measurements: list[dict], t0) -> None:
    colors = _colors(len(bins))
    group_for_measurement = {}
    for group_index, item in enumerate(bins):
        for index in item.indices:
            group_for_measurement[index] = group_index
    height = min(18, max(6, 3.5 + 0.24 * len(bins)))
    fig, (raw_ax, group_ax) = plt.subplots(2, 1, figsize=(15, height), gridspec_kw={"height_ratios": [1, max(2, len(bins) / 4)]}, constrained_layout=True)
    for index, row in enumerate(measurements):
        group_index = group_for_measurement[index]
        raw_ax.barh(0, row["end_rel"] - row["start_rel"], left=row["start_rel"], height=0.65, color=colors[group_index], edgecolor="black", linewidth=0.25)
        raw_ax.text((row["start_rel"] + row["end_rel"]) / 2, 0.48, str(row["index"]), ha="center", va="bottom", fontsize=5, rotation=90)
    raw_ax.set_yticks([0], ["Raw exposures"])
    raw_ax.set_ylim(-0.7, 1.1)
    raw_ax.set_title(f"SNASP exposure coverage and adaptive groups\nT0 = {t0.isot} UTC")
    raw_ax.grid(axis="x", alpha=0.25)
    for group_index, item in enumerate(bins):
        group_ax.barh(group_index, item.end - item.start, left=item.start, height=0.72, color=colors[group_index], edgecolor="black", linewidth=0.5)
        label = f"G{group_index + 1:03d}  N={len(item.indices)}  SNR={item.snr:.2f}"
        group_ax.text(item.end, group_index, "  " + label, va="center", ha="left", fontsize=7)
    group_ax.set_yticks(range(len(bins)), [f"G{index + 1:03d}" for index in range(len(bins))], fontsize=6)
    group_ax.invert_yaxis()
    group_ax.set_xlabel("Time since T0 (s)")
    group_ax.set_ylabel("Adaptive group")
    group_ax.grid(axis="x", alpha=0.25)
    xmax = max(item.end for item in bins)
    xmin = min(item.start for item in bins)
    group_ax.set_xlim(xmin, xmax + max(0.18 * (xmax - xmin), 1))
    raw_ax.set_xlim(group_ax.get_xlim())
    fig.savefig(path, dpi=180)
    plt.close(fig)


def _plot_lightcurve_rows(ax, rows: list[dict], color: str, marker: str, label: str) -> None:
    detections = [row for row in rows if row["upperlimit"] == "n"]
    limits = [row for row in rows if row["upperlimit"] == "y"]
    if detections:
        ax.errorbar(
            [row["time"] for row in detections], [row["flux_density"] for row in detections],
            yerr=[row["flux_density_err"] for row in detections], xerr=[row["time_err"] for row in detections],
            fmt=marker, ms=4, capsize=2, color=color, alpha=0.8, label=label,
        )
    if limits:
        ax.errorbar(
            [row["time"] for row in limits], [row["flux_density"] for row in limits],
            xerr=[row["time_err"] for row in limits], fmt="v", ms=5, color=color, alpha=0.65, label=f"{label} upper limit",
        )
        for row in limits:
            ax.annotate("", xy=(row["time"], row["flux_density"] + 0.35), xytext=(row["time"], row["flux_density"]), arrowprops={"arrowstyle": "-|>", "color": color, "alpha": 0.65})


def plot_lightcurve(path: Path, rows: list[dict], stacked_rows: list[dict] | None = None) -> None:
    fig, ax = plt.subplots(figsize=(11, 7), constrained_layout=True)
    _plot_lightcurve_rows(ax, rows, "tab:blue", "o", "Per-exposure statistical")
    if stacked_rows:
        _plot_lightcurve_rows(ax, stacked_rows, "tab:green", "s", "Stacked-image photometry")
    ax.invert_yaxis()
    ax.set_xlabel("Time since T0 (s)")
    ax.set_ylabel(f"{rows[0]['band']}-band magnitude ({rows[0]['mag_system']})")
    ax.set_title("SNASP adaptive light curves")
    ax.grid(alpha=0.25)
    ax.legend()
    fig.savefig(path, dpi=180)
    plt.close(fig)
