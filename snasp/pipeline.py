from __future__ import annotations

import logging
import time
from pathlib import Path

from .catalog import load_catalog, prepare_catalog
from .config import Config
from .metadata import load_records, parse_t0
from .photometry import PhotometryEngine
from .plotting import plot_lightcurve, plot_timeline
from .products import write_products, write_stack, write_stacked_products
from .rebin import adaptive_bins, default_settings, manual_bins
from .stack_photometry import measure_stacks


def _logger(output: Path) -> logging.Logger:
    logger = logging.getLogger(f"snasp.{id(output)}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    for handler in [logging.StreamHandler(), logging.FileHandler(output / "snasp.log", encoding="utf-8")]:
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


def run(config_path: str | Path) -> Path:
    started = time.time()
    config = Config.read(config_path)
    output = Path(config.resolve_path(config.str("OUTPUT_DIR", "snasp_output")))
    if output.exists() and any(output.iterdir()) and not config.bool("OVERWRITE", False):
        raise FileExistsError(f"Output directory is not empty: {output}; set OVERWRITE=Y to replace SNASP products")
    output.mkdir(parents=True, exist_ok=True)
    logger = _logger(output)
    logger.info("SNASP starting with %s", config.path)
    (output / "config_used.config").write_text(config.copy_text(), encoding="utf-8")

    records = load_records(config)
    t0 = parse_t0(config)
    if config.bool("EXCLUDE_PRE_T0", False):
        records = [record for record in records if record.start > t0]
        if not records:
            raise ValueError("No exposures start after T0")
    config.values["BAND"] = records[0].band
    logger.info("Loaded %d images; band=%s; T0=%s", len(records), records[0].band, t0.isot)
    logger.info("Time range: %s to %s", records[0].start.isot, max(record.end.isot for record in records))

    if config.str("ZP_MODE", "PER_IMAGE").upper() == "FIXED":
        from astropy.table import Table
        catalog, catalog_name, catalog_path = Table({"ra": [], "dec": []}), "FIXED", None
    else:
        catalog, catalog_name, catalog_path = load_catalog(config, records[0])
        catalog = prepare_catalog(catalog, catalog_name, config)
    logger.info("Reference catalog %s: %d rows; cache=%s", catalog_name, len(catalog), catalog_path)
    engine = PhotometryEngine(config, catalog, catalog_name)

    measurements = []
    reference_fwhm_arcsec = None
    for number, record in enumerate(records, 1):
        frame_started = time.time()
        try:
            result, reference_fwhm_arcsec = engine.process(record, reference_fwhm_arcsec)
        except Exception as exc:
            if config.bool("SKIP_BAD", False):
                logger.warning("Skipping %s: %s", record.name, exc)
                continue
            raise
        result["start_rel"] = (record.start - t0).sec
        result["end_rel"] = (record.end - t0).sec
        measurements.append(result)
        logger.info(
            "[%d/%d] %s | SNR=%.3f ZP=%.4f±%.4f Ncal=%d FWHM=%.2f pix | %.2f s",
            number, len(records), record.name, result["snr"], result["zeropoint"], result["zp_err"],
            result["n_calibrators"], result["fwhm"], time.time() - frame_started,
        )
    if not measurements:
        raise ValueError("No image produced valid photometry")

    settings = default_settings(config)
    group_sizes = config.str("GROUP_SIZES", "AUTO").strip()
    if group_sizes.upper() == "AUTO":
        bins = adaptive_bins(measurements, settings)
        logger.info("Adaptive grouping: %d valid exposures -> %d groups", len(measurements), len(bins))
    else:
        try:
            sizes = [int(value.strip()) for value in group_sizes.split(",")]
        except ValueError as exc:
            raise ValueError("GROUP_SIZES must be AUTO or a comma-separated list of positive integers") from exc
        bins = manual_bins(measurements, sizes, settings["weight"])
        logger.info("Manual GROUP_SIZES grouping: %d valid exposures -> %d groups", len(measurements), len(bins))
    for index, item in enumerate(bins, 1):
        logger.info("G%03d: N=%d time=%.3f±%.3f s SNR=%.3f reason=%s", index, len(item.indices), item.time, item.time_err, item.snr, item.close_reason)

    curve = write_products(output, bins, measurements, records, config, t0)
    logger.info("Wrote lightcurve.csv, exposures.csv and groups.csv")
    plot_timeline(output / "stacking_timeline.png", bins, measurements, t0)

    stacked_curve = None
    if config.bool("SAVE_STACKS", True):
        stack_dir = output / "stacks"
        stack_dir.mkdir(exist_ok=True)
        for old_stack in stack_dir.glob("stack_*.fits"):
            old_stack.unlink()
        method_overrides = {}
        override_text = config.str("STACK_METHOD_OVERRIDES", "AUTO").strip()
        if override_text.upper() != "AUTO":
            for entry in override_text.split(","):
                try:
                    group_id, method = entry.split(":", 1)
                    group_id = int(group_id)
                except ValueError as exc:
                    raise ValueError("STACK_METHOD_OVERRIDES must be AUTO or entries such as 10:MEAN,14:MEDIAN") from exc
                method = method.strip().upper()
                if group_id < 1 or group_id > len(bins) or method not in {"AUTO", "MEAN", "MEDIAN", "SIGMA_CLIP"}:
                    raise ValueError(f"Invalid STACK_METHOD_OVERRIDES entry: {entry}")
                method_overrides[group_id] = method
        for index, item in enumerate(bins, 1):
            frame_started = time.time()
            write_stack(stack_dir / f"stack_{index:03d}.fits", item, measurements, records, config, t0, method_overrides.get(index))
            logger.info("Wrote stack_%03d.fits (%d members, %.2f s)", index, len(item.indices), time.time() - frame_started)
        if config.bool("STACK_PHOTOMETRY", True):
            stacked = measure_stacks(stack_dir, bins, measurements, records, config, engine, reference_fwhm_arcsec)
            stacked_curve = write_stacked_products(output, stacked, bins, measurements, records, config, t0)
            for row in stacked_curve:
                logger.info("G%03d stacked-image: SNR=%.3f mag=%.4f %s", row["group_id"], row["snr"], row["flux_density"], row["upperlimit"])
            logger.info("Wrote lightcurve_stacked.csv")
    if stacked_curve is None:
        (output / "lightcurve_stacked.csv").unlink(missing_ok=True)
    if config.bool("SAVE_LIGHTCURVE_PLOT", True):
        plot_lightcurve(output / "lightcurve.png", curve, stacked_curve)
    logger.info("Wrote timeline and light-curve plots")

    detections = sum(row["upperlimit"] == "n" for row in curve)
    stacked_detections = sum(row["upperlimit"] == "n" for row in stacked_curve) if stacked_curve else 0
    logger.info("Completed: statistical %d/%d detections; stacked-image %d/%d detections; %.2f s", detections, len(curve), stacked_detections, len(stacked_curve) if stacked_curve else 0, time.time() - started)
    logger.info("Products: %s", output)
    return output
