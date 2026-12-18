from __future__ import annotations

import glob
import warnings
from dataclasses import dataclass
from pathlib import Path

import astropy.units as u
import numpy as np
from astropy.coordinates import SkyCoord
from astropy.io import fits
from astropy.io.fits.verify import VerifyWarning
from astropy.time import Time
from astropy.wcs import WCS, FITSFixedWarning

from .config import Config, ConfigError


@dataclass
class ImageRecord:
    path: Path
    hdu_index: int
    header: fits.Header
    wcs: WCS
    start: Time
    end: Time
    exposure: float
    band: str
    gain: float
    target_xy: tuple[float, float]
    index: int = -1

    @property
    def mid(self) -> Time:
        return self.start + (self.end - self.start) / 2

    @property
    def start_mjd(self) -> float:
        return float(self.start.mjd)

    @property
    def end_mjd(self) -> float:
        return float(self.end.mjd)

    @property
    def mid_mjd(self) -> float:
        return float(self.mid.mjd)

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def shape(self) -> tuple[int, int]:
        return int(self.header["NAXIS2"]), int(self.header["NAXIS1"])

    def read_data(self) -> np.ndarray:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", VerifyWarning)
            with fits.open(self.path, memmap=True) as hdul:
                return np.array(hdul[self.hdu_index].data, dtype=np.float64, copy=True)


def expand_inputs(value: str, base_dir: Path) -> list[Path]:
    value = value.strip()
    paths: list[Path] = []
    if value.startswith("@"):
        list_path = Path(value[1:])
        if not list_path.is_absolute():
            list_path = base_dir / list_path
        with list_path.open(encoding="utf-8") as stream:
            entries = [line.strip() for line in stream if line.strip() and not line.lstrip().startswith("#")]
        for entry in entries:
            paths.extend(expand_inputs(entry, list_path.parent))
    else:
        entries = [item.strip() for item in value.split(",") if item.strip()]
        for entry in entries:
            candidate = Path(entry)
            if not candidate.is_absolute():
                candidate = base_dir / candidate
            if candidate.is_dir():
                matches = sorted(candidate.glob("*.fits")) + sorted(candidate.glob("*.fits.gz"))
            elif any(char in str(candidate) for char in "*?["):
                matches = [Path(item) for item in sorted(glob.glob(str(candidate)))]
            else:
                matches = [candidate]
            paths.extend(matches)
    unique: list[Path] = []
    seen = set()
    for path in paths:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(resolved)
    if not unique:
        raise ConfigError(f"No FITS images found from IMAGENAME={value}")
    missing = [str(path) for path in unique if not path.is_file()]
    if missing:
        raise ConfigError("Input images do not exist: " + ", ".join(missing[:5]))
    return unique


def parse_target(config: Config) -> SkyCoord:
    ra = config.require("OBJRA")
    dec = config.require("OBJDEC")
    try:
        if ":" in ra or ":" in dec:
            return SkyCoord(ra, dec, unit=(u.hourangle, u.deg), frame="icrs")
        return SkyCoord(float(ra), float(dec), unit=(u.deg, u.deg), frame="icrs")
    except Exception as exc:
        raise ConfigError(f"Cannot parse OBJRA/OBJDEC: {ra} {dec}") from exc


def parse_t0(config: Config) -> Time:
    value = config.require("T0")
    fmt = config.str("T0_FORMAT", "UTC").upper()
    try:
        if fmt in {"UTC", "ISOT", "ISO"}:
            return Time(value, format="isot" if "T" in value else "iso", scale="utc")
        if fmt == "MJD":
            return Time(float(value), format="mjd", scale="utc")
        if fmt == "JD":
            return Time(float(value), format="jd", scale="utc")
    except Exception as exc:
        raise ConfigError(f"Cannot parse T0={value!r} with T0_FORMAT={fmt}") from exc
    raise ConfigError("T0_FORMAT must be UTC, MJD or JD")


def _time_from_header(header: fits.Header) -> Time:
    if "DATE-OBS" in header:
        value = str(header["DATE-OBS"]).strip()
        return Time(value, format="isot" if "T" in value else "iso", scale="utc")
    if "MJD-OBS" in header:
        return Time(float(header["MJD-OBS"]), format="mjd", scale="utc")
    if "JD" in header:
        return Time(float(header["JD"]), format="jd", scale="utc")
    raise ConfigError("Missing DATE-OBS, MJD-OBS and JD")


def _exposure_from_header(header: fits.Header) -> float:
    for key in ("EXPTIME", "EXPOSURE", "ONTIME", "TELAPSE"):
        if key in header and np.isfinite(header[key]) and float(header[key]) > 0:
            return float(header[key])
    raise ConfigError("Missing a positive EXPTIME/EXPOSURE/ONTIME")


def _gain(config: Config, header: fits.Header) -> float:
    configured = config.str("GAIN", "AUTO").upper()
    if configured not in {"AUTO", "HEADER", "0", "0.0"}:
        gain = float(configured)
        if gain <= 0:
            raise ConfigError("GAIN must be positive or AUTO")
        return gain
    keys = [config.str("GAIN_KEY", "EGAIN").upper(), "EGAIN", "GAIN"]
    for key in keys:
        if key in header and np.isfinite(header[key]) and float(header[key]) > 0:
            return float(header[key])
    raise ConfigError("Gain is unavailable; set GAIN to a positive e-/ADU value")


def load_records(config: Config) -> list[ImageRecord]:
    target = parse_target(config)
    records: list[ImageRecord] = []
    configured_band = config.str("BAND", "AUTO")
    for path in expand_inputs(config.require("IMAGENAME"), config.base_dir):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", FITSFixedWarning)
                warnings.simplefilter("ignore", VerifyWarning)
                with fits.open(path, memmap=True) as hdul:
                    candidates = [i for i, hdu in enumerate(hdul) if hdu.data is not None and getattr(hdu.data, "ndim", 0) == 2]
                    if not candidates:
                        raise ConfigError("No two-dimensional image HDU")
                    hdu_index = config.int("IMAGE_HDU", -1)
                    if hdu_index < 0:
                        hdu_index = candidates[0]
                    if hdu_index >= len(hdul) or hdul[hdu_index].data is None:
                        raise ConfigError(f"Invalid IMAGE_HDU={hdu_index}")
                    header = hdul[hdu_index].header.copy()
                    wcs = WCS(header)
            if not wcs.has_celestial:
                raise ConfigError("Image WCS has no celestial axes")
            start = _time_from_header(header)
            exposure = _exposure_from_header(header)
            if "DATE-END" in header and not config.bool("DATE_OBS_IS_MID", False):
                end = Time(str(header["DATE-END"]), format="isot" if "T" in str(header["DATE-END"]) else "iso", scale="utc")
            else:
                end = start + exposure * u.s
            if config.bool("DATE_OBS_IS_MID", False):
                start = start - exposure * u.s / 2
                end = start + exposure * u.s
            if end <= start:
                raise ConfigError("Exposure end is not after its start")
            header_band = str(header.get("FILTER", "")).strip()
            if configured_band.upper() == "AUTO":
                band = header_band
            else:
                band = configured_band
                if config.bool("FILTER_INPUT_BAND", False) and header_band and header_band.lower() != configured_band.lower():
                    continue
            x, y = wcs.all_world2pix(target.ra.deg, target.dec.deg, 0)
            records.append(ImageRecord(path, hdu_index, header, wcs, start, end, exposure, band, _gain(config, header), (float(x), float(y))))
        except Exception as exc:
            if config.bool("SKIP_BAD", False):
                warnings.warn(f"Skipping {path}: {exc}")
                continue
            raise ConfigError(f"{path}: {exc}") from exc
    if not records:
        raise ConfigError("No usable input images")
    bands = {record.band for record in records}
    if len(bands) != 1:
        raise ConfigError(f"Input contains multiple bands: {sorted(bands)}; run each band separately")
    records.sort(key=lambda item: (item.start.mjd, item.name))
    for index, record in enumerate(records):
        record.index = index
    return records
