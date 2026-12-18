from __future__ import annotations

import csv
import math
import warnings
from contextlib import ExitStack
from pathlib import Path

import numpy as np
from astropy.io import fits
from scipy.ndimage import map_coordinates

from .config import Config
from .metadata import ImageRecord
from .rebin import Bin


REQUIRED_COLUMNS = [
    "time", "time_err", "time_unit", "mjd", "band", "flux_density", "flux_density_err",
    "flux_density_unit", "mag_system", "gext_corr", "upperlimit", "host_subtracted", "discard",
    "telescope", "instrument", "reference", "comment",
]


def _format(value):
    if value is None:
        return ""
    if isinstance(value, (float, np.floating)):
        return "" if not np.isfinite(value) else f"{float(value):.15g}"
    if isinstance(value, (bool, np.bool_)):
        return "Y" if value else "N"
    return str(value)


def write_csv(path: Path, rows: list[dict], columns: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: _format(row.get(key)) for key in columns})


def magnitude(flux: float) -> float:
    return -2.5 * math.log10(flux) if np.isfinite(flux) and flux > 0 else math.nan


def lightcurve_rows(bins: list[Bin], measurements: list[dict], records: list[ImageRecord], config: Config, t0) -> list[dict]:
    rows = []
    first_header = records[0].header
    telescope = config.str("TELESCOPE", "AUTO")
    instrument = config.str("INSTRUMENT", "AUTO")
    if telescope.upper() == "AUTO":
        telescope = str(first_header.get("TELESCOP", "")).strip()
    if instrument.upper() == "AUTO":
        instrument = str(first_header.get("INSTRUME", "")).strip()
    upper_sigma = config.float("UPPERLIMIT_SIGMA", 3.0)
    systematic = config.float("SYSTEMATIC_ERR", 0.0)
    for group_id, item in enumerate(bins, 1):
        snr = item.snr
        upper = not np.isfinite(snr) or snr < config.float("SNR_MIN", 3.0) or item.flux <= 0
        mag = magnitude(item.flux) if not upper else magnitude(upper_sigma * item.flux_err)
        stat_err = 1.0857362047581294 * item.flux_err / abs(item.flux) if item.flux > 0 else math.nan
        mag_err = math.sqrt(stat_err**2 + item.extra.get("zp_err", 0.0)**2 + systematic**2) if np.isfinite(stat_err) else math.nan
        members = [measurements[index] for index in item.indices]
        mid_mjd = (min(row["start_mjd"] for row in members) + max(row["end_mjd"] for row in members)) / 2
        rows.append({
            "time": item.time, "time_err": item.time_err, "time_unit": "s", "mjd": mid_mjd,
            "band": members[0]["band"], "flux_density": mag,
            "flux_density_err": "" if upper else mag_err, "flux_density_unit": "magnitude",
            "mag_system": config.str("MAG_SYSTEM", "AB"), "gext_corr": config.str("GEXT_CORR", "N").lower(),
            "upperlimit": "y" if upper else "n", "host_subtracted": config.str("HOST_SUBTRACTED", "N").lower(),
            "discard": config.str("DISCARD", "N").lower(),
            "telescope": telescope, "instrument": instrument, "reference": config.str("REFERENCE", "SNASP"),
            "comment": "SNR-based adaptive statistical stack", "group_id": group_id,
            "snr": snr, "n_images": len(item.indices), "exposure": item.exposure,
            "start_time": members[0]["start"], "end_time": max(members, key=lambda row: row["end_mjd"])["end"],
            "zeropoint": item.extra.get("zeropoint"), "zeropoint_err": item.extra.get("zp_err"),
            "fwhm": item.extra.get("fwhm"), "aperture_radius_arcsec": members[0]["aperture_radius_arcsec"],
            "close_reason": item.close_reason, "input_files": ";".join(row["file"] for row in members),
            "flux_ab": item.flux, "flux_ab_err": item.flux_err,
        })
    return rows


def write_products(output: Path, bins: list[Bin], measurements: list[dict], records: list[ImageRecord], config: Config, t0) -> list[dict]:
    curve = lightcurve_rows(bins, measurements, records, config, t0)
    extra = ["group_id", "snr", "n_images", "exposure", "start_time", "end_time", "zeropoint", "zeropoint_err", "fwhm", "aperture_radius_arcsec", "close_reason", "flux_ab", "flux_ab_err", "input_files"]
    write_csv(output / "lightcurve.csv", curve, REQUIRED_COLUMNS + extra)
    exposure_rows = []
    group_rows = []
    for item, curve_row in zip(bins, curve):
        weights = item.extra["weights"]
        for member_index, weight in zip(item.indices, weights):
            row = dict(measurements[member_index])
            row["group_id"] = curve_row["group_id"]
            row["group_weight"] = weight
            row["time"] = (row["start_mjd"] + row["end_mjd"]) / 2 - t0.mjd
            row["time"] *= 86400
            row["time_err"] = row["exposure"] / 2
            row["mag"] = magnitude(row["flux"])
            row["mag_err"] = 1.0857362047581294 * row["flux_err"] / abs(row["flux"]) if row["flux"] > 0 else np.nan
            exposure_rows.append(row)
            group_rows.append({
                "group_id": curve_row["group_id"], "exposure_index": row["index"], "file": row["file"],
                "start": row["start"], "end": row["end"], "start_rel": row["start_rel"], "end_rel": row["end_rel"],
                "exposure": row["exposure"], "weight": weight, "close_reason": item.close_reason,
                "orphan_merged": item.orphan_merged,
            })
    exposure_rows.sort(key=lambda row: row["index"])
    exposure_columns = ["index", "group_id", "file", "hdu", "start", "end", "mid", "time", "time_err", "start_mjd", "end_mjd", "mjd", "exposure", "band", "gain", "x", "y", "source_sum_adu", "net_adu", "rate", "rate_err", "flux", "flux_err", "snr", "mag", "mag_err", "background", "background_std", "global_background", "global_noise", "aperture_area", "n_bkg", "peak", "saturated", "fwhm", "seeing_arcsec", "aperture_radius_pix", "aperture_radius_arcsec", "bkg_rin_pix", "bkg_rout_pix", "zeropoint", "zp_err", "n_calibrators", "calibration_relaxed", "color_coeff", "n_detected", "saturation"]
    write_csv(output / "exposures.csv", exposure_rows, exposure_columns)
    write_csv(output / "groups.csv", group_rows, ["group_id", "exposure_index", "file", "start", "end", "start_rel", "end_rel", "exposure", "weight", "close_reason", "orphan_merged"])
    return curve


def stacked_lightcurve_rows(stacked: list[dict], bins: list[Bin], measurements: list[dict], records: list[ImageRecord], config: Config, t0) -> list[dict]:
    rows = lightcurve_rows(bins, measurements, records, config, t0)
    upper_sigma = config.float("UPPERLIMIT_SIGMA", 3.0)
    systematic = config.float("SYSTEMATIC_ERR", 0.0)
    for row, item, measured in zip(rows, bins, stacked):
        flux = measured["flux"]
        flux_err = measured["flux_err"]
        snr = measured["snr"]
        upper = not np.isfinite(snr) or snr < config.float("SNR_MIN", 3.0) or flux <= 0
        stat_err = 1.0857362047581294 * flux_err / abs(flux) if flux > 0 else math.nan
        mag_err = math.sqrt(stat_err**2 + measured["zp_err"]**2 + systematic**2) if np.isfinite(stat_err) else math.nan
        row.update({
            "flux_density": magnitude(flux) if not upper else magnitude(upper_sigma * flux_err),
            "flux_density_err": "" if upper else mag_err,
            "upperlimit": "y" if upper else "n",
            "comment": "Direct forced-aperture photometry on robust stacked image",
            "snr": snr,
            "zeropoint": measured["zeropoint"],
            "zeropoint_err": measured["zp_err"],
            "fwhm": measured["fwhm"],
            "flux_ab": flux,
            "flux_ab_err": flux_err,
        })
        row.update(measured)
    return rows


def write_stacked_products(output: Path, stacked: list[dict], bins: list[Bin], measurements: list[dict], records: list[ImageRecord], config: Config, t0) -> list[dict]:
    curve = stacked_lightcurve_rows(stacked, bins, measurements, records, config, t0)
    extra = [
        "group_id", "snr", "n_images", "exposure", "effective_exposure", "start_time", "end_time",
        "zeropoint", "zeropoint_err", "fwhm", "seeing_arcsec", "aperture_radius_arcsec", "close_reason",
        "x", "y", "source_sum_adu", "net_adu", "rate", "rate_err", "background", "background_std",
        "global_background", "global_noise", "aperture_area", "n_bkg", "peak", "saturated", "n_detected",
        "stack_file", "combine_method", "n_reject", "flux_ab", "flux_ab_err", "input_files",
    ]
    write_csv(output / "lightcurve_stacked.csv", curve, REQUIRED_COLUMNS + extra)
    return curve


def _stack_header(record: ImageRecord, item: Bin, measurements: list[dict], config: Config, t0, reference_zp: float) -> fits.Header:
    header = record.wcs.to_header()
    header["BUNIT"] = "ADU/s at reference zero point"
    header["DATE-OBS"] = min(measurements[index]["start"] for index in item.indices)
    header["DATE-END"] = max(measurements[index]["end"] for index in item.indices)
    header["EXPTIME"] = item.exposure
    header["EXPOSURE"] = item.exposure
    header["TELAPSE"] = item.end - item.start
    header["TSTART"] = item.start
    header["TSTOP"] = item.end
    header["TIME"] = item.time
    header["MJD-MID"] = (min(measurements[index]["start_mjd"] for index in item.indices) + max(measurements[index]["end_mjd"] for index in item.indices)) / 2
    header["TIMEZERO"] = t0.isot
    header["TIMESYS"] = "UTC"
    header["TIMEUNIT"] = "s"
    header["NSTACK"] = len(item.indices)
    header["SNR"] = item.snr
    header["SNRTHR"] = config.float("SNR_MIN", 3.0)
    header["MAGZP"] = reference_zp
    header["FILTER"] = record.band
    header["PHOTSRC"] = "dual: per-exposure statistical + stacked image"
    header["CREATOR"] = "SNASP"
    for index in item.indices:
        header.add_history(f"STACKMEMBER {measurements[index]['file']}")
    return header


def _combine_image_samples(samples, weight_values, noise_samples, exposure_values, method, sigma, max_iterations):
    valid = np.isfinite(samples)
    if method == "AUTO":
        method = "MEAN" if len(samples) <= 2 else "MEDIAN" if len(samples) == 3 else "SIGMA_CLIP"
    accepted = valid.copy()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", category=RuntimeWarning)
        if method == "MEDIAN":
            science = np.nanmedian(samples, axis=0)
        else:
            if method == "SIGMA_CLIP":
                for _ in range(max_iterations):
                    masked = np.where(accepted, samples, np.nan)
                    center = np.nanmedian(masked, axis=0)
                    scatter = 1.4826 * np.nanmedian(np.abs(masked - center), axis=0)
                    threshold = sigma * np.maximum(noise_samples, scatter)
                    updated = valid & (np.abs(samples - center) <= threshold)
                    updated = np.where(np.sum(valid, axis=0) >= 3, updated, valid)
                    if np.array_equal(updated, accepted):
                        break
                    accepted = updated
            weights = accepted * np.asarray(weight_values)[:, None, None]
            weight_total = np.sum(weights, axis=0)
            with np.errstate(invalid="ignore", divide="ignore"):
                science = np.sum(np.where(accepted, samples, 0) * weights, axis=0) / weight_total
    weights = accepted * np.asarray(weight_values)[:, None, None]
    exposures = accepted * np.asarray(exposure_values)[:, None, None]
    science[np.sum(weights, axis=0) <= 0] = np.nan
    rejected = int(np.sum(valid & ~accepted))
    return science, np.sum(weights, axis=0), np.sum(exposures, axis=0), rejected, method


def write_stack(path: Path, item: Bin, measurements: list[dict], records: list[ImageRecord], config: Config, t0, stack_method: str | None = None) -> None:
    members = [measurements[index] for index in item.indices]
    record_by_index = {record.index: record for record in records}
    reference = record_by_index[members[0]["index"]]
    shape = reference.shape
    reference_zp = members[0]["zeropoint"]
    reference_pixel_area = abs(np.linalg.det(reference.wcs.pixel_scale_matrix))
    science = np.full(shape, np.nan, dtype=np.float64)
    weight_sum = np.zeros(shape, dtype=np.float64)
    exposure_sum = np.zeros(shape, dtype=np.float64)
    weight_values = []
    exposure_values = []
    for member in members:
        normalization = 10 ** (0.4 * (reference_zp - member["zeropoint"]))
        noise_rate = member["background_std"] / member["exposure"] * abs(normalization)
        if config.str("COMBINE_WEIGHT", "IVAR").upper() == "IVAR":
            weight_values.append(1 / max(noise_rate**2, np.finfo(float).tiny))
        else:
            weight_values.append(member["exposure"])
        exposure_values.append(member["exposure"])
    method = (stack_method or config.str("STACK_METHOD", "AUTO")).upper()
    sigma = config.float("STACK_SIGMA", 3.0)
    max_iterations = config.int("STACK_MAXITER", 5)
    rejected = 0
    chunk_rows = 128
    with ExitStack() as context:
        prepared = []
        for member in members:
            record = record_by_index[member["index"]]
            hdul = context.enter_context(fits.open(record.path, memmap=True))
            data = hdul[record.hdu_index].data
            normalization = 10 ** (0.4 * (reference_zp - member["zeropoint"]))
            pixel_area_ratio = reference_pixel_area / abs(np.linalg.det(record.wcs.pixel_scale_matrix))
            prepared.append((member, record, data, normalization, pixel_area_ratio))
        for row0 in range(0, shape[0], chunk_rows):
            row1 = min(row0 + chunk_rows, shape[0])
            yy, xx = np.mgrid[row0:row1, 0:shape[1]]
            world = reference.wcs.pixel_to_world(xx, yy)
            samples = np.full((len(members), row1 - row0, shape[1]), np.nan, dtype=np.float32)
            noise_samples = np.full_like(samples, np.finfo(np.float32).max)
            for index, (member, record, data, normalization, pixel_area_ratio) in enumerate(prepared):
                source_x, source_y = record.wcs.world_to_pixel(world)
                sampled = map_coordinates(data, [source_y, source_x], order=1, mode="constant", cval=np.nan, prefilter=False)
                source_signal = np.maximum(sampled - member["global_background"], 0)
                noise = np.sqrt(member["background_std"]**2 + source_signal * member["gain"])
                noise_samples[index] = noise / member["exposure"] * abs(normalization) * pixel_area_ratio
                samples[index] = (sampled - member["global_background"]) / member["exposure"] * normalization * pixel_area_ratio
            combined, weights, exposures, count, method = _combine_image_samples(
                samples, weight_values, noise_samples, exposure_values, method, sigma, max_iterations,
            )
            science[row0:row1] = combined
            weight_sum[row0:row1] = weights
            exposure_sum[row0:row1] = exposures
            rejected += count
    header = _stack_header(reference, item, measurements, config, t0, reference_zp)
    header["COMBINE"] = method
    header["CLIP_SIG"] = sigma
    header["NREJECT"] = rejected
    hdul = fits.HDUList([
        fits.PrimaryHDU(np.asarray(science, dtype=np.float32), header=header),
        fits.ImageHDU(np.asarray(weight_sum, dtype=np.float32), header=header, name="WEIGHT"),
        fits.ImageHDU(np.asarray(exposure_sum, dtype=np.float32), header=header, name="EXPOSURE"),
    ])
    hdul.writeto(path, overwrite=True, output_verify="silentfix")
