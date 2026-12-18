from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
from astropy.io import fits
from astropy.wcs import WCS
from photutils.aperture import CircularAperture

from .config import Config
from .metadata import ImageRecord
from .photometry import PhotometryEngine
from .rebin import Bin


def measure_stack(
    path: Path,
    item: Bin,
    measurements: list[dict],
    records: list[ImageRecord],
    config: Config,
    engine: PhotometryEngine,
    reference_fwhm_arcsec: float,
) -> dict:
    members = [measurements[index] for index in item.indices]
    record_by_index = {record.index: record for record in records}
    reference = record_by_index[members[0]["index"]]
    with fits.open(path, memmap=False) as hdul:
        header = hdul[0].header.copy()
        data = np.asarray(hdul[0].data, dtype=np.float64)
        exposure = np.asarray(hdul["EXPOSURE"].data, dtype=np.float64)
    wcs = WCS(header)
    target_xy = wcs.world_to_pixel(reference.wcs.pixel_to_world(*reference.target_xy))
    target_xy = (float(target_xy[0]), float(target_xy[1]))
    geometry = engine.aperture_geometry(reference, reference_fwhm_arcsec)
    aperture = CircularAperture([target_xy], r=geometry[0])
    method = config.str("AP_METHOD", "exact")
    mask = aperture.to_mask(method=method, subpixels=config.int("SUBPIXELS", 5))[0]
    exposure_values = mask.multiply(exposure)
    science_values = mask.multiply(data)
    good = exposure_values is not None and science_values is not None
    if good:
        good = (mask.data > 0.5) & np.isfinite(exposure_values) & np.isfinite(science_values) & (exposure_values > 0)
        valid_exposures = exposure_values[good]
    else:
        valid_exposures = np.array([])
    if len(valid_exposures) == 0:
        raise ValueError(f"No valid stacked exposure in target aperture: {path.name}")
    effective_exposure = float(np.median(valid_exposures))
    record = replace(
        reference,
        path=path,
        header=header,
        wcs=wcs,
        exposure=1.0,
        target_xy=target_xy,
    )
    detection = engine.detect(record, data)
    configured_saturation = config.str("SATUR_LEVEL", "50000").upper()
    saturation_adu = float(reference.header.get("SATURATE", 50000)) if configured_saturation == "AUTO" else float(configured_saturation)
    detection.saturation = saturation_adu / reference.exposure
    target = engine.measure(record, data, np.array([target_xy]), geometry, detection)
    rate = float(target["net"][0])
    area = float(target["area"][0])
    n_bkg = int(target["n_bkg"][0])
    variance = max(rate, 0) / (record.gain * effective_exposure)
    variance += (area + area**2 / n_bkg) * float(target["bkg_std"][0])**2
    rate_err = float(np.sqrt(max(variance, np.finfo(float).tiny)))
    if not np.isfinite(rate) or not np.isfinite(rate_err) or rate_err <= 0:
        raise ValueError(f"Stacked target photometry failed: {path.name}")
    zeropoint = float(header["MAGZP"])
    ab_factor = 10 ** (-0.4 * zeropoint)
    scale = engine.pixel_scale(reference)
    return {
        "flux": rate * ab_factor,
        "flux_err": rate_err * ab_factor,
        "snr": rate / rate_err,
        "zeropoint": zeropoint,
        "zp_err": item.extra.get("zp_err", 0.0),
        "x": target_xy[0],
        "y": target_xy[1],
        "source_sum_adu": float(target["source_sum"][0]) * effective_exposure,
        "net_adu": rate * effective_exposure,
        "rate": rate,
        "rate_err": rate_err,
        "background": float(target["bkg"][0]),
        "background_std": float(target["bkg_std"][0]),
        "global_background": detection.background,
        "global_noise": detection.noise,
        "aperture_area": float(target["area"][0]),
        "n_bkg": int(target["n_bkg"][0]),
        "peak": float(target["peak"][0]),
        "saturated": bool(target["peak"][0] + target["bkg"][0] >= detection.saturation),
        "fwhm": detection.fwhm,
        "seeing_arcsec": detection.fwhm * scale,
        "aperture_radius_pix": geometry[0],
        "aperture_radius_arcsec": geometry[3],
        "effective_exposure": effective_exposure,
        "stack_file": path.name,
        "combine_method": header.get("COMBINE", "MEAN"),
        "n_reject": int(header.get("NREJECT", 0)),
        "n_detected": len(detection.table),
    }


def measure_stacks(
    stack_dir: Path,
    bins: list[Bin],
    measurements: list[dict],
    records: list[ImageRecord],
    config: Config,
    engine: PhotometryEngine,
    reference_fwhm_arcsec: float,
) -> list[dict]:
    return [
        measure_stack(stack_dir / f"stack_{group_id:03d}.fits", item, measurements, records, config, engine, reference_fwhm_arcsec)
        for group_id, item in enumerate(bins, 1)
    ]
