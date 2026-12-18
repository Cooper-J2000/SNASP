from __future__ import annotations

import math
import warnings
from dataclasses import dataclass

import astropy.units as u
import numpy as np
from astropy.coordinates import SkyCoord, match_coordinates_sky
from astropy.stats import sigma_clipped_stats
from astropy.table import Table
from photutils.aperture import CircularAnnulus, CircularAperture, aperture_photometry
from photutils.detection import DAOStarFinder
from scipy.spatial import cKDTree

from .catalog import calibrator_mask, magnitude_columns, position_columns
from .config import Config
from .metadata import ImageRecord


@dataclass
class DetectionResult:
    table: Table
    fwhm: float
    background: float
    noise: float
    saturation: float


class PhotometryEngine:
    def __init__(self, config: Config, catalog: Table, catalog_name: str):
        self.config = config
        self.catalog = catalog
        self.catalog_name = catalog_name
        if config.str("ZP_MODE", "PER_IMAGE").upper() == "FIXED":
            self.ra_key = self.dec_key = self.mag_key = self.magerr_key = ""
            self.catalog_coords = SkyCoord([], [], unit=(u.deg, u.deg))
            self.catalog_good = np.array([], dtype=bool)
        else:
            self.ra_key, self.dec_key = position_columns(catalog, catalog_name, config)
            self.mag_key, self.magerr_key = magnitude_columns(catalog, catalog_name, config.str("BAND", "i"), config)
            self.catalog_coords = SkyCoord(np.asarray(catalog[self.ra_key], dtype=float), np.asarray(catalog[self.dec_key], dtype=float), unit=(u.deg, u.deg))
            self.catalog_good = calibrator_mask(catalog, catalog_name, config.str("BAND", "i"), config)
            relaxed_config = Config(dict(config.values), config.path)
            relaxed_config.values["STRICT"] = "N"
            self.catalog_good_relaxed = calibrator_mask(catalog, catalog_name, config.str("BAND", "i"), relaxed_config)

    @staticmethod
    def pixel_scale(record: ImageRecord) -> float:
        return float(np.sqrt(np.abs(np.linalg.det(record.wcs.pixel_scale_matrix))) * 3600)

    def _saturation(self, record: ImageRecord) -> float:
        configured = self.config.str("SATUR_LEVEL", "50000").upper()
        if configured == "AUTO":
            return float(record.header.get("SATURATE", 50000))
        return float(configured)

    def detect(self, record: ImageRecord, data: np.ndarray) -> DetectionResult:
        finite = np.isfinite(data)
        if not finite.any():
            raise ValueError("Image contains no finite pixels")
        sample = data[::4, ::4]
        _, background, noise = sigma_clipped_stats(sample[np.isfinite(sample)], sigma=3.0, maxiters=5)
        if not np.isfinite(noise) or noise <= 0:
            raise ValueError("Cannot estimate a positive image noise")
        initial_fwhm = self.config.float("INITIAL_FWHM", 4.0)
        import inspect
        finder_options = {
            "fwhm": initial_fwhm,
            "threshold": self.config.float("DETECT_THRESH", 4.0) * noise,
            "exclude_border": False,
        }
        brightest_key = "n_brightest" if "n_brightest" in inspect.signature(DAOStarFinder).parameters else "brightest"
        finder_options[brightest_key] = self.config.int("MAX_SOURCES", 3000)
        finder = DAOStarFinder(**finder_options)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            found = finder(np.nan_to_num(data - background, nan=0.0, posinf=0.0, neginf=0.0))
        saturation = self._saturation(record)
        if found is None or len(found) == 0:
            return DetectionResult(Table(names=("x", "y", "ra", "dec", "peak", "roundness", "sharpness", "snr"), dtype=(float,) * 8), initial_fwhm, background, noise, saturation)
        x_key = "x_centroid" if "x_centroid" in found.colnames else "xcentroid"
        y_key = "y_centroid" if "y_centroid" in found.colnames else "ycentroid"
        found = found[np.isfinite(found[x_key]) & np.isfinite(found[y_key])]
        x = np.asarray(found[x_key], dtype=float)
        y = np.asarray(found[y_key], dtype=float)
        coordinates = record.wcs.pixel_to_world(x, y)
        table = Table({
            "x": x, "y": y, "ra": coordinates.ra.deg, "dec": coordinates.dec.deg,
            "peak": np.asarray(found["peak"], dtype=float),
            "roundness": np.asarray(found["roundness1"], dtype=float),
            "sharpness": np.asarray(found["sharpness"], dtype=float),
            "snr": np.asarray(found["peak"], dtype=float) / noise,
        })
        fwhm = self._estimate_fwhm(data, background, noise, saturation, table, initial_fwhm)
        return DetectionResult(table, fwhm, float(background), float(noise), saturation)

    def _estimate_fwhm(self, data: np.ndarray, background: float, noise: float, saturation: float, sources: Table, initial: float) -> float:
        if len(sources) == 0:
            return initial
        quality = (sources["snr"] > max(20, self.config.float("CALIB_SNR_MIN", 10.0)))
        quality &= (sources["peak"] < saturation) & (np.abs(sources["roundness"]) < 0.4)
        quality &= (sources["sharpness"] > 0.15) & (sources["sharpness"] < 1.2)
        selected = sources[quality]
        if len(selected) == 0:
            return initial
        selected = selected[np.argsort(selected["peak"])[::-1][:100]]
        ny, nx = data.shape
        radius = int(math.ceil(1.5 * initial))
        values = []
        for row in selected:
            x0, y0 = int(round(row["x"])), int(round(row["y"]))
            if x0 - radius < 0 or y0 - radius < 0 or x0 + radius >= nx or y0 + radius >= ny:
                continue
            stamp = data[y0 - radius:y0 + radius + 1, x0 - radius:x0 + radius + 1] - background
            yy, xx = np.mgrid[y0 - radius:y0 + radius + 1, x0 - radius:x0 + radius + 1]
            rr = np.hypot(xx - row["x"], yy - row["y"])
            weights = np.where((rr <= 1.5 * initial) & np.isfinite(stamp), np.maximum(stamp, 0), 0)
            if weights.sum() <= 0:
                continue
            xc = np.sum(weights * xx) / weights.sum()
            yc = np.sum(weights * yy) / weights.sum()
            varx = np.sum(weights * (xx - xc) ** 2) / weights.sum()
            vary = np.sum(weights * (yy - yc) ** 2) / weights.sum()
            value = 2.354820045 * math.sqrt(max((varx + vary) / 2, 0))
            if 0.5 * initial < value < 3 * initial:
                values.append(value)
        if not values:
            return initial
        statistic = self.config.str("FWHM_STAT", "median").lower()
        return float(np.mean(values) if statistic == "mean" else np.median(values))

    def aperture_geometry(self, record: ImageRecord, reference_fwhm_arcsec: float) -> tuple[float, float, float, float]:
        scale = self.pixel_scale(record)
        configured_radius = self.config.float("APERTURE_RADIUS_ARCSEC", 0.0)
        radius_arcsec = configured_radius if configured_radius > 0 else reference_fwhm_arcsec * self.config.float("APERTURE_DIAM_FWHM", 1.5) / 2
        radius = radius_arcsec / scale
        r_in = reference_fwhm_arcsec * self.config.float("BKG_RIN_FWHM", 3.0) / scale
        r_out = reference_fwhm_arcsec * self.config.float("BKG_ROUT_FWHM", 5.0) / scale
        if r_in <= radius:
            r_in = radius + 2 * reference_fwhm_arcsec / scale
        if r_out <= r_in:
            r_out = r_in + 2 * reference_fwhm_arcsec / scale
        return radius, r_in, r_out, radius_arcsec

    def measure(self, record: ImageRecord, data: np.ndarray, positions: np.ndarray, geometry: tuple[float, float, float, float], detection: DetectionResult) -> dict[str, np.ndarray]:
        radius, r_in, r_out, _ = geometry
        positions = np.atleast_2d(np.asarray(positions, dtype=float))
        count = len(positions)
        if count == 0:
            return {key: np.array([]) for key in ("source_sum", "net", "rate", "rate_err", "bkg", "bkg_std", "area", "n_bkg", "peak")}
        ny, nx = data.shape
        valid = (positions[:, 0] >= 0) & (positions[:, 0] < nx) & (positions[:, 1] >= 0) & (positions[:, 1] < ny)
        aperture = CircularAperture(positions, r=radius)
        annulus = CircularAnnulus(positions, r_in=r_in, r_out=r_out)
        method = self.config.str("AP_METHOD", "exact")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            phot = aperture_photometry(data, aperture, method=method, subpixels=self.config.int("SUBPIXELS", 5))
        source_sum = np.asarray(phot["aperture_sum"], dtype=float)
        area = float(aperture.area)
        bkg = np.full(count, np.nan)
        bkg_std = np.full(count, np.nan)
        n_bkg = np.zeros(count, dtype=int)
        peak = np.full(count, np.nan)
        source_tree = cKDTree(np.column_stack([detection.table["x"], detection.table["y"]])) if len(detection.table) else None
        exclusion_radius = max(radius, 1.5 * detection.fwhm)
        for index, (ann_mask, ap_mask) in enumerate(zip(annulus.to_mask(method=method, subpixels=self.config.int("SUBPIXELS", 5)), aperture.to_mask(method=method, subpixels=self.config.int("SUBPIXELS", 5)))):
            ann_data = ann_mask.multiply(data)
            if ann_data is None:
                continue
            ann_weights = ann_mask.data
            yy, xx = np.nonzero(ann_weights > 0)
            values = ann_data[yy, xx]
            good = np.isfinite(values) & (ann_weights[yy, xx] > 0.5)
            if source_tree is not None and len(values):
                bbox = ann_mask.bbox
                absolute = np.column_stack([xx + bbox.ixmin, yy + bbox.iymin])
                distances, _ = source_tree.query(absolute)
                good &= distances > exclusion_radius
            values = values[good]
            if len(values) >= 5:
                _, median, std = sigma_clipped_stats(values, sigma=self.config.float("BKG_SIGMA", 3.0), maxiters=5)
                bkg[index] = median
                bkg_std[index] = std
                n_bkg[index] = len(values)
            ap_data = ap_mask.multiply(data)
            if ap_data is not None:
                finite_values = ap_data[np.isfinite(ap_data) & (ap_mask.data > 0)]
                if len(finite_values):
                    peak[index] = np.max(finite_values) - bkg[index]
        fallback = detection.noise
        bkg = np.where(np.isfinite(bkg), bkg, detection.background)
        bkg_std = np.where(np.isfinite(bkg_std) & (bkg_std > 0), bkg_std, fallback)
        n_bkg = np.where(n_bkg > 0, n_bkg, 1)
        net = source_sum - bkg * area
        variance = np.maximum(net, 0) / record.gain + (area + area**2 / n_bkg) * bkg_std**2
        rate = net / record.exposure
        rate_err = np.sqrt(np.maximum(variance, np.finfo(float).tiny)) / record.exposure
        source_sum[~valid] = np.nan
        rate[~valid] = np.nan
        rate_err[~valid] = np.nan
        return {"source_sum": source_sum, "net": net, "rate": rate, "rate_err": rate_err, "bkg": bkg, "bkg_std": bkg_std, "area": np.full(count, area), "n_bkg": n_bkg, "peak": peak}

    def calibrate(self, record: ImageRecord, data: np.ndarray, detection: DetectionResult, geometry: tuple[float, float, float, float]) -> tuple[float, float, int, float | None, Table]:
        if self.config.str("ZP_MODE", "PER_IMAGE").upper() == "FIXED":
            return self.config.float("FIXED_ZP", 0.0), 0.0, 0, None, Table()
        minimum = self.config.int("MIN_CALIBRATORS", 5)
        strict_error = None
        if self.config.bool("STRICT", True):
            try:
                result = self._calibrate_once(record, data, detection, geometry, relaxed=False)
                if result[2] >= minimum:
                    return result
                strict_error = ValueError(f"only {result[2]} strict calibrators")
            except ValueError as exc:
                strict_error = exc
        try:
            result = self._calibrate_once(record, data, detection, geometry, relaxed=True)
        except ValueError as relaxed_error:
            raise ValueError(f"Calibration failed in strict ({strict_error}) and relaxed ({relaxed_error}) modes") from relaxed_error
        if result[2] < minimum:
            raise ValueError(f"Only {result[2]} valid calibrators remain; MIN_CALIBRATORS={minimum}")
        result[-1].meta["calibration_relaxed"] = True
        return result

    def _calibrate_once(self, record: ImageRecord, data: np.ndarray, detection: DetectionResult, geometry: tuple[float, float, float, float], relaxed: bool) -> tuple[float, float, int, float | None, Table]:
        if len(detection.table) == 0:
            raise ValueError("No detected sources available for calibration")
        detected_coords = SkyCoord(detection.table["ra"], detection.table["dec"], unit=(u.deg, u.deg))
        idx, separation, _ = match_coordinates_sky(self.catalog_coords, detected_coords)
        threshold = self.config.float("MATCH_RADIUS_ARCSEC", 0.0)
        if threshold <= 0:
            threshold = geometry[3]
        catalog_good = self.catalog_good_relaxed if relaxed else self.catalog_good
        matched = catalog_good & (separation.arcsec <= threshold)
        catalog_indices = np.nonzero(matched)[0]
        detection_indices = idx[matched]
        if len(catalog_indices) == 0:
            raise ValueError("No reference stars matched image sources")
        order = np.argsort(separation.arcsec[matched])
        catalog_indices = catalog_indices[order]
        detection_indices = detection_indices[order]
        _, unique = np.unique(detection_indices, return_index=True)
        catalog_indices = catalog_indices[unique]
        detection_indices = detection_indices[unique]
        detections = detection.table[detection_indices]
        ny, nx = data.shape
        edge = self.config.float("EDGE_FWHM", 2.0) * detection.fwhm
        good = (detections["x"] > edge) & (detections["x"] < nx - edge) & (detections["y"] > edge) & (detections["y"] < ny - edge)
        good &= (detections["peak"] < detection.saturation) & (np.abs(detections["roundness"]) < 0.5)
        good &= (detections["snr"] > self.config.float("CALIB_SNR_MIN", 10.0))
        tree = cKDTree(np.column_stack([detection.table["x"], detection.table["y"]]))
        distances, _ = tree.query(np.column_stack([detection.table["x"], detection.table["y"]]), k=2)
        isolation = distances[:, 1] > 3 * detection.fwhm
        good &= isolation[detection_indices]
        catalog_indices = catalog_indices[good]
        detection_indices = detection_indices[good]
        if len(catalog_indices) == 0:
            raise ValueError("No isolated, unsaturated reference stars passed quality cuts")
        positions = np.column_stack([detection.table["x"][detection_indices], detection.table["y"][detection_indices]])
        measured = self.measure(record, data, positions, geometry, detection)
        with np.errstate(divide="ignore", invalid="ignore"):
            inst_mag = -2.5 * np.log10(measured["rate"])
            inst_err = 1.0857362047581294 * measured["rate_err"] / np.abs(measured["rate"])
        ref_mag = np.asarray(self.catalog[self.mag_key][catalog_indices], dtype=float)
        ref_err = np.asarray(self.catalog[self.magerr_key][catalog_indices], dtype=float)
        good = np.isfinite(inst_mag) & np.isfinite(inst_err) & np.isfinite(ref_mag) & np.isfinite(ref_err)
        good &= (measured["rate"] / measured["rate_err"] > self.config.float("CALIB_SNR_MIN", 10.0)) & (measured["peak"] < detection.saturation)
        catalog_indices = catalog_indices[good]
        detection_indices = detection_indices[good]
        inst_mag, inst_err, ref_mag, ref_err = inst_mag[good], inst_err[good], ref_mag[good], ref_err[good]
        if len(inst_mag) == 0:
            raise ValueError("No reference stars with valid aperture photometry")
        delta = ref_mag - inst_mag
        total_err = np.sqrt(inst_err**2 + ref_err**2)
        keep = np.ones(len(delta), dtype=bool)
        for _ in range(self.config.int("MAX_ITERATIONS", 5)):
            center = np.median(delta[keep])
            scatter = 1.4826 * np.median(np.abs(delta[keep] - center))
            if not np.isfinite(scatter) or scatter == 0:
                break
            updated = keep & (np.abs(delta - center) <= self.config.float("SIGMA_CLIP", 3.0) * scatter)
            if updated.sum() < max(1, self.config.int("MIN_CALIBRATORS", 5)) or np.array_equal(updated, keep):
                break
            keep = updated
        if keep.sum() == 0:
            raise ValueError("All calibrators were clipped")
        weights = 1 / np.maximum(total_err[keep], 1e-4) ** 2
        zp = float(np.sum(weights * delta[keep]) / np.sum(weights))
        scatter = float(np.std(delta[keep], ddof=1)) if keep.sum() > 1 else float(total_err[keep][0])
        zp_err = float(math.sqrt(1 / np.sum(weights) + scatter**2 / keep.sum()))
        color_coeff = None
        if self.config.bool("CALI_COLOR", False):
            zp, zp_err, color_coeff = self._color_calibration(delta, total_err, keep, catalog_indices)
        calibrators = Table({
            "ra": self.catalog[self.ra_key][catalog_indices[keep]],
            "dec": self.catalog[self.dec_key][catalog_indices[keep]],
            "catalog_mag": ref_mag[keep], "catalog_mag_err": ref_err[keep],
            "inst_mag": inst_mag[keep], "inst_mag_err": inst_err[keep],
            "x": detection.table["x"][detection_indices[keep]], "y": detection.table["y"][detection_indices[keep]],
        })
        return zp, zp_err, int(keep.sum()), color_coeff, calibrators

    def _color_calibration(self, delta: np.ndarray, total_err: np.ndarray, keep: np.ndarray, catalog_indices: np.ndarray) -> tuple[float, float, float]:
        bands = self.config.str("COLOR_TERM", "g-r").split("-")
        if len(bands) != 2 or bands[0] == bands[1]:
            raise ValueError("COLOR_TERM must contain two different bands")
        mag1, _ = magnitude_columns(self.catalog, self.catalog_name, bands[0], self.config)
        mag2, _ = magnitude_columns(self.catalog, self.catalog_name, bands[1], self.config)
        color = np.asarray(self.catalog[mag1][catalog_indices], dtype=float) - np.asarray(self.catalog[mag2][catalog_indices], dtype=float)
        valid = keep & np.isfinite(color)
        if valid.sum() < 3:
            raise ValueError("At least three calibrators with valid colors are required")
        weights = 1 / np.maximum(total_err[valid], 1e-4)
        coefficients, covariance = np.polyfit(color[valid], delta[valid], 1, w=weights, cov=True)
        slope, intercept = coefficients
        return float(intercept), float(math.sqrt(covariance[1, 1])), float(slope)

    def process(self, record: ImageRecord, reference_fwhm_arcsec: float | None = None) -> tuple[dict, float]:
        data = record.read_data()
        detection = self.detect(record, data)
        scale = self.pixel_scale(record)
        own_fwhm_arcsec = detection.fwhm * scale
        if reference_fwhm_arcsec is None:
            reference_fwhm_arcsec = own_fwhm_arcsec
        geometry = self.aperture_geometry(record, reference_fwhm_arcsec)
        target = self.measure(record, data, np.array([record.target_xy]), geometry, detection)
        zp, zp_err, n_calibrators, color_coeff, calibrators = self.calibrate(record, data, detection, geometry)
        rate = float(target["rate"][0])
        rate_err = float(target["rate_err"][0])
        if not np.isfinite(rate) or not np.isfinite(rate_err) or rate_err <= 0:
            raise ValueError("Target forced photometry failed; check target coordinates, WCS and aperture")
        ab_factor = 10 ** (-0.4 * zp)
        result = {
            "index": record.index, "file": record.name, "path": str(record.path), "hdu": record.hdu_index,
            "start": record.start.isot, "end": record.end.isot, "mid": record.mid.isot,
            "start_mjd": record.start_mjd, "end_mjd": record.end_mjd, "mjd": record.mid_mjd,
            "exposure": record.exposure, "band": record.band, "gain": record.gain,
            "x": record.target_xy[0], "y": record.target_xy[1],
            "source_sum_adu": float(target["source_sum"][0]), "net_adu": float(target["net"][0]),
            "rate": rate, "rate_err": rate_err, "flux": rate * ab_factor,
            "flux_err": rate_err * ab_factor, "snr": rate / rate_err,
            "background": float(target["bkg"][0]), "background_std": float(target["bkg_std"][0]),
            "global_background": detection.background, "global_noise": detection.noise,
            "aperture_area": float(target["area"][0]), "n_bkg": int(target["n_bkg"][0]),
            "peak": float(target["peak"][0]), "saturated": bool(target["peak"][0] + target["bkg"][0] >= detection.saturation),
            "fwhm": detection.fwhm, "seeing_arcsec": own_fwhm_arcsec,
            "aperture_radius_pix": geometry[0], "aperture_radius_arcsec": geometry[3],
            "bkg_rin_pix": geometry[1], "bkg_rout_pix": geometry[2],
            "zeropoint": zp, "zp_err": zp_err, "n_calibrators": n_calibrators,
            "calibration_relaxed": bool(calibrators.meta.get("calibration_relaxed", False)),
            "color_coeff": color_coeff if color_coeff is not None else np.nan,
            "n_detected": len(detection.table), "saturation": detection.saturation,
        }
        return result, reference_fwhm_arcsec
