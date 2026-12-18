from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np


@dataclass
class Bin:
    indices: list[int]
    start: float
    end: float
    exposure: float
    flux: float
    flux_err: float
    close_reason: str = ""
    orphan_merged: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def time(self) -> float:
        return (self.start + self.end) / 2

    @property
    def time_err(self) -> float:
        return (self.end - self.start) / 2

    @property
    def snr(self) -> float:
        return self.flux / self.flux_err


def combine(measurements: list[dict], indices: list[int], weight: str = "IVAR") -> Bin:
    rows = [measurements[index] for index in indices]
    values = np.array([row["flux"] for row in rows], dtype=float)
    errors = np.array([row["flux_err"] for row in rows], dtype=float)
    exposures = np.array([row["exposure"] for row in rows], dtype=float)
    if not np.all(np.isfinite(values)) or not np.all(np.isfinite(errors)) or np.any(errors <= 0):
        raise ValueError("All measurements must have finite flux and positive flux_err")
    if weight.upper() == "IVAR":
        weights = 1 / errors**2
        flux = float(np.sum(weights * values) / np.sum(weights))
        flux_err = float(1 / math.sqrt(np.sum(weights)))
    elif weight.upper() == "EXPOSURE":
        weights = exposures
        flux = float(np.sum(weights * values) / np.sum(weights))
        flux_err = float(math.sqrt(np.sum((weights * errors) ** 2)) / np.sum(weights))
    else:
        raise ValueError("weight must be IVAR or EXPOSURE")
    normalized_weights = weights / np.sum(weights)
    extra = {
        "weights": normalized_weights,
        "zp_err": float(math.sqrt(np.sum((normalized_weights * np.array([row.get("zp_err", 0.0) for row in rows])) ** 2))),
        "zeropoint": float(np.sum(normalized_weights * np.array([row.get("zeropoint", np.nan) for row in rows]))),
        "fwhm": float(np.mean([row.get("fwhm", np.nan) for row in rows])),
    }
    return Bin(
        indices=list(indices),
        start=float(min(row["start_rel"] for row in rows)),
        end=float(max(row["end_rel"] for row in rows)),
        exposure=float(np.sum(exposures)),
        flux=flux,
        flux_err=flux_err,
        extra=extra,
    )


def manual_bins(measurements: list[dict], sizes: list[int], weight: str = "IVAR") -> list[Bin]:
    if not sizes or any(size <= 0 for size in sizes):
        raise ValueError("GROUP_SIZES must contain positive integers")
    if sum(sizes) != len(measurements):
        raise ValueError(f"GROUP_SIZES sums to {sum(sizes)}, but there are {len(measurements)} valid exposures")
    result = []
    first = 0
    for size in sizes:
        indices = list(range(first, first + size))
        item = combine(measurements, indices, weight)
        item.close_reason = "manual_group_sizes"
        item.extra["last_end"] = measurements[indices[-1]]["end_rel"]
        result.append(item)
        first += size
    return result


def _ratio(end: float, start: float) -> float:
    if start > 0 and end > 0:
        return end / start
    return math.nan


def _allowed_by_limits(current: Bin, next_row: dict, settings: dict) -> tuple[bool, str]:
    candidate_end = next_row["end_rel"]
    max_span = settings["max_time_span"]
    if candidate_end - current.start > max_span:
        return False, "max_time_span"
    if next_row["start_rel"] - max(row_end for row_end in [current.extra.get("last_end", current.end)]) > settings["max_gap"]:
        return False, "max_gap"
    max_images = settings["max_images"]
    if max_images > 0 and len(current.indices) + 1 > max_images:
        return False, "max_images"
    ratio = _ratio(candidate_end, current.start)
    if np.isfinite(ratio) and settings["max_time_ratio"] > 0 and ratio > settings["max_time_ratio"]:
        return False, "max_time_ratio"
    return True, ""


def adaptive_bins(measurements: list[dict], settings: dict) -> list[Bin]:
    if not measurements:
        return []
    for index, row in enumerate(measurements):
        if index and row["start_rel"] < measurements[index - 1]["start_rel"]:
            raise ValueError("Measurements must be sorted by exposure start")
        if not np.isfinite(row["flux"]) or not np.isfinite(row["flux_err"]) or row["flux_err"] <= 0:
            raise ValueError(f"Invalid flux/error at measurement {index}")
    if not settings.get("enabled", True):
        result = [combine(measurements, [i], settings["weight"]) for i in range(len(measurements))]
        for item in result:
            item.close_reason = "unbinned"
        return result

    first_pass: list[Bin] = []
    current: list[int] = []
    for index in range(len(measurements)):
        current.append(index)
        combined = combine(measurements, current, settings["weight"])
        combined.extra["last_end"] = measurements[index]["end_rel"]
        if index + 1 >= len(measurements):
            combined.close_reason = "end_of_data"
            first_pass.append(combined)
            break
        next_row = measurements[index + 1]
        allowed, reason = _allowed_by_limits(combined, next_row, settings)
        candidate_end = next_row["end_rel"]
        crosses_zero = combined.start <= 0 <= candidate_end and combined.start != candidate_end
        ratio = _ratio(candidate_end, combined.start)
        min_ratio = settings["min_time_ratio"]
        reached_snr = abs(combined.snr) > settings["snr_min"]
        min_time_reached = min_ratio < 1 or not np.isfinite(ratio) or ratio > min_ratio
        difference = abs(next_row["flux"] - combined.flux) / math.sqrt(next_row["flux_err"] ** 2 + combined.flux_err ** 2)
        if not allowed:
            combined.close_reason = reason
        elif crosses_zero:
            combined.close_reason = "crosses_t0"
        elif reached_snr and min_time_reached:
            combined.close_reason = "snr_and_min_time"
        elif settings["snr_diff"] > 0 and difference > settings["snr_diff"]:
            combined.close_reason = "snr_diff"
        else:
            continue
        first_pass.append(combined)
        current = []

    if settings["snr_diff_orphan"] <= 0:
        return first_pass
    return _merge_orphans(first_pass, measurements, settings)


def _merge_orphans(bins: list[Bin], measurements: list[dict], settings: dict) -> list[Bin]:
    result: list[Bin] = []
    index = 0
    while index < len(bins):
        current = bins[index]
        if index + 1 < len(bins):
            following = bins[index + 1]
            ratio = _ratio(following.end, current.start)
            ratio_ok = not np.isfinite(ratio) or settings["max_time_ratio"] <= 0 or ratio < settings["max_time_ratio"]
            ratio_ok = ratio_ok and not (current.start <= 0 <= following.end and current.start != following.end)
            difference = abs(following.flux - current.flux) / math.sqrt(following.flux_err**2 + current.flux_err**2)
            limits_ok = following.end - current.start <= settings["max_time_span"]
            gap = measurements[following.indices[0]]["start_rel"] - measurements[current.indices[-1]]["end_rel"]
            limits_ok = limits_ok and gap <= settings["max_gap"]
            if settings["max_images"] > 0:
                limits_ok = limits_ok and len(current.indices) + len(following.indices) <= settings["max_images"]
            if abs(following.snr) < settings["snr_min"] and ratio_ok and limits_ok and difference < settings["snr_diff_orphan"]:
                merged = combine(measurements, current.indices + following.indices, settings["weight"])
                merged.close_reason = "orphan_merge"
                merged.orphan_merged = True
                merged.extra["last_end"] = following.end
                result.append(merged)
                index += 2
                continue
        result.append(current)
        index += 1
    return result


def default_settings(config) -> dict:
    return {
        "enabled": config.bool("REBIN", True),
        "snr_min": config.float("SNR_MIN", 3.0),
        "max_time_ratio": config.float("MAX_TIME_RATIO", 2.0),
        "min_time_ratio": config.float("MIN_TIME_RATIO", 1.2),
        "snr_diff": config.float("SNR_DIFF", 2.0),
        "snr_diff_orphan": config.float("SNR_DIFF_ORPHAN", 2.0),
        "max_time_span": config.float("MAX_TIME_SPAN", float("inf")),
        "max_gap": config.float("MAX_GAP", float("inf")),
        "max_images": config.int("MAX_IMAGES", 0),
        "weight": config.str("COMBINE_WEIGHT", "IVAR"),
    }
