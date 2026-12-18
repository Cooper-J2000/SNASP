from __future__ import annotations

from pathlib import Path

import astropy.units as u
import numpy as np
import requests
from astropy.coordinates import SkyCoord
from astropy.table import Table

from .config import Config, ConfigError
from .metadata import ImageRecord


SUPPORTED = {"FILE", "PS1-DR1", "PS1-DR2", "SKYMAPPER-DR2", "SDSS", "2MASS", "GAIA-DR3", "LS-DR10", "P10-15"}


def _column(table: Table, name: str) -> str:
    if name in table.colnames:
        return name
    lookup = {column.lower(): column for column in table.colnames}
    if name.lower() not in lookup:
        raise ConfigError(f"Reference catalog has no column {name!r}")
    return lookup[name.lower()]


def _has(table: Table, name: str) -> bool:
    return name.lower() in {column.lower() for column in table.colnames}


def _read_table(path: Path) -> Table:
    try:
        return Table.read(path, format="ascii.csv" if path.suffix.lower() == ".csv" else None)
    except Exception:
        return Table.read(path)


def _download(url: str, path: Path, timeout: float, params: dict | None = None) -> None:
    try:
        response = requests.get(url, params=params, timeout=timeout)
        response.raise_for_status()
        if not response.content.strip():
            raise RuntimeError("empty response")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(response.content)
    except Exception as exc:
        raise RuntimeError(f"Catalog download failed: {url}: {exc}") from exc


def search_radius(record: ImageRecord, config: Config) -> float:
    configured = config.str("ASTREF_RADIUS", "AUTO").upper()
    if configured != "AUTO":
        return float(configured)
    ny, nx = record.shape
    center = record.wcs.pixel_to_world(nx / 2, ny / 2)
    corners = record.wcs.pixel_to_world([0, nx, 0, nx], [0, 0, ny, ny])
    return float(np.max(center.separation(corners).deg)) * 1.05


def detect_catalog_kind(table: Table) -> str:
    if _has(table, "gMeanPSFMag"):
        return "PS1-DR2"
    if _has(table, "g_petro"):
        return "SKYMAPPER-DR2"
    if _has(table, "camcol"):
        return "SDSS"
    if _has(table, "rd_flg"):
        return "2MASS"
    if _has(table, "phot_g_mean_mag"):
        return "GAIA-DR3"
    if _has(table, "flux_ivar_g"):
        return "LS-DR10"
    if _has(table, "tyRA"):
        return "P10-15"
    return "FILE"


def load_catalog(config: Config, record: ImageRecord) -> tuple[Table, str, Path | None]:
    name = config.str("ASTREF_CATALOG", "PS1-DR2").upper()
    if name not in SUPPORTED:
        raise ConfigError(f"Unsupported ASTREF_CATALOG={name}; choose from {sorted(SUPPORTED)}")
    if name == "FILE":
        path = Path(config.resolve_path(config.require("LOCAL_REFCAT")))
        if not path.is_file():
            raise ConfigError(f"Local reference catalog does not exist: {path}")
        table = _read_table(path)
        detected = detect_catalog_kind(table)
        return table, detected, path

    center = record.wcs.pixel_to_world(record.shape[1] / 2, record.shape[0] / 2)
    ra, dec = center.ra.deg, center.dec.deg
    radius = search_radius(record, config)
    cache_value = config.str("ASTREFCAT_NAME", "AUTO")
    if cache_value.upper() == "AUTO":
        cache_value = f"{name.lower()}_{ra:.4f}_{dec:.4f}_{radius:.3f}.csv"
    cache = Path(config.resolve_path(cache_value))
    if cache.is_file():
        return _read_table(cache), name, cache

    timeout = config.float("REF_TIMEOUT", 60)
    if name.startswith("PS1-"):
        release = name.split("-")[1].lower()
        radius = min(radius, 0.5)
        url = f"https://catalogs.mast.stsci.edu/api/v0.1/panstarrs/{release}/mean.csv"
        params = {"nDetections.gt": 10, "ra": ra, "dec": dec, "radius": radius}
        _download(url, cache, timeout, params)
    elif name == "SKYMAPPER-DR2":
        url = f"https://nadc.china-vo.org/data/data/skymapper2/cs.csvs?ra={ra}&dec={dec}&sr={radius}"
        _download(url, cache, timeout)
    elif name == "2MASS":
        url = f"https://nadc.china-vo.org/data/data/twomass/cs.csvs?ra={ra}&dec={dec}&sr={radius}"
        _download(url, cache, timeout)
    elif name == "GAIA-DR3":
        url = f"https://nadc.china-vo.org/data/data/gaiadr3-source/cs.csvs?ra={ra}&dec={dec}&sr={radius}"
        _download(url, cache, timeout)
    elif name == "LS-DR10":
        url = f"https://nadc.china-vo.org/data/data/legacysurvey10tractor/cs.csvs?ra={ra}&dec={dec}&sr={radius}"
        _download(url, cache, timeout)
    elif name == "P10-15":
        source = Path(config.resolve_path(config.require("P10TAB15PATH")))
        table = _read_table(source)
        coordinates = SkyCoord(table[_column(table, "tyRA")], table[_column(table, "tyDE")], unit=(u.deg, u.deg))
        table = table[center.separation(coordinates) <= radius * u.deg]
        cache.parent.mkdir(parents=True, exist_ok=True)
        table.write(cache, format="ascii.csv", overwrite=True)
    elif name == "SDSS":
        columns = ["objid", "camcol", "ra", "dec", "clean"]
        for band in "ugriz":
            columns.extend([f"psfmag_{band}", f"psfmagerr_{band}", f"modelmag_{band}", f"modelmagerr_{band}"])
        sql = (
            f"SELECT {','.join(columns)} FROM PhotoObj AS p "
            f"JOIN dbo.fGetNearbyObjEq({ra},{dec},{radius * 60}) AS n ON p.objid=n.objid"
        )
        _download("https://skyserver.sdss.org/dr17/SkyServerWS/SearchTools/SqlSearch", cache, timeout, {"cmd": sql, "format": "csv"})
    table = _read_table(cache)
    if len(table) == 0:
        raise RuntimeError(f"Reference catalog {name} is empty")
    return table, name, cache


def _add_band_transforms(table: Table, name: str) -> None:
    if name.startswith("PS1"):
        kinds = {"PSF": ("{}MeanPSFMag", "{}MeanPSFMagErr"), "Ap": ("{}MeanApMag", "{}MeanApMagErr"), "Kron": ("{}MeanKronMag", "{}MeanKronMagErr")}
    elif name == "SKYMAPPER-DR2":
        kinds = {"psf": ("{}_psf", "e_{}_psf"), "petro": ("{}_petro", "e_{}_petro")}
    elif name == "SDSS":
        kinds = {"psf": ("psfmag_{}", "psfmagerr_{}"), "model": ("modelmag_{}", "modelmagerr_{}"), "petro": ("petromag_{}", "petromagerr_{}")}
    elif name == "LS-DR10":
        kinds = {"model": ("{}_model", "e_{}_model"), "ap": ("{}_ap", "e_{}_ap")}
    else:
        return
    for mag_pattern, err_pattern in kinds.values():
        required = [mag_pattern.format(b) for b in "gri"] + [err_pattern.format(b) for b in "gri"]
        if not all(_has(table, key) for key in required):
            continue
        g = np.asarray(table[_column(table, mag_pattern.format("g"))], dtype=float)
        r = np.asarray(table[_column(table, mag_pattern.format("r"))], dtype=float)
        i = np.asarray(table[_column(table, mag_pattern.format("i"))], dtype=float)
        eg = np.asarray(table[_column(table, err_pattern.format("g"))], dtype=float)
        er = np.asarray(table[_column(table, err_pattern.format("r"))], dtype=float)
        ei = np.asarray(table[_column(table, err_pattern.format("i"))], dtype=float)
        derived = {
            "B": (g + 0.3130 * (g - r) + 0.2271, np.sqrt((1.3130 * eg)**2 + (0.3130 * er)**2 + 0.0107**2)),
            "V": (g - 0.5784 * (g - r) - 0.0038, np.sqrt((0.4216 * eg)**2 + (0.5784 * er)**2 + 0.0054**2)),
            "R": (r - 0.2936 * (r - i) - 0.1439, np.sqrt((0.7064 * er)**2 + (0.2936 * ei)**2 + 0.0072**2)),
            "I": (r - 1.2444 * (r - i) - 0.3820, np.sqrt((0.2444 * er)**2 + (1.2444 * ei)**2 + 0.0078**2)),
            "c_atlas": (0.49 * g + 0.51 * r, np.sqrt((0.49 * eg)**2 + (0.51 * er)**2)),
            "o_atlas": (0.55 * r + 0.45 * i, np.sqrt((0.55 * er)**2 + (0.45 * ei)**2)),
        }
        for band, (mag, err) in derived.items():
            table[mag_pattern.format(band)] = mag
            table[err_pattern.format(band)] = err


def prepare_catalog(table: Table, name: str, config: Config) -> Table:
    table = table.copy()
    if name == "GAIA-DR3" and not _has(table, "magerr"):
        flux_over_error = table[_column(table, "phot_g_mean_flux_over_error")]
        table["magerr"] = 1.0857362047581294 / np.asarray(flux_over_error, dtype=float)
    if name == "LS-DR10":
        for band in "griz":
            flux = np.asarray(table[_column(table, f"flux_{band}")], dtype=float)
            ivar = np.asarray(table[_column(table, f"flux_ivar_{band}")], dtype=float)
            with np.errstate(divide="ignore", invalid="ignore"):
                table[f"{band}_model"] = 22.5 - 2.5 * np.log10(flux)
                table[f"e_{band}_model"] = 1.0857362047581294 / (np.sqrt(ivar) * flux)
            for index in range(1, 9):
                apflux = np.asarray(table[_column(table, f"apflux_{band}_{index}")], dtype=float)
                with np.errstate(divide="ignore", invalid="ignore"):
                    table[f"{band}_ap_{index}"] = 22.5 - 2.5 * np.log10(apflux)
                    table[f"e_{band}_ap_{index}"] = np.abs(np.asarray(table[f"e_{band}_model"]) * apflux / flux)
            if _has(table, f"psfsize_{band}"):
                sizes = np.asarray(table[_column(table, f"psfsize_{band}")])
                choices = np.array([0.5, 0.75, 1.0, 1.5, 2.0, 3.5, 5.0, 7.0])
                selected = np.argmin(np.abs(sizes[:, None] - choices), axis=1) + 1
                table[f"{band}_ap"] = [table[f"{band}_ap_{i}"][j] for j, i in enumerate(selected)]
                table[f"e_{band}_ap"] = [table[f"e_{band}_ap_{i}"][j] for j, i in enumerate(selected)]
    if name == "P10-15":
        relative_error = np.asarray(table[_column(table, "eVt")], dtype=float) / np.asarray(table[_column(table, "Vt")], dtype=float)
        for band in ["U", "B", "V", "R", "I", "u'", "g'", "r'", "i'", "z'"]:
            if _has(table, band):
                table[f"e_{band}"] = relative_error * np.asarray(table[_column(table, band)], dtype=float)
    _add_band_transforms(table, name)
    return table


def position_columns(table: Table, name: str, config: Config) -> tuple[str, str]:
    ra_override = config.str("REF_RA_COL", "AUTO")
    dec_override = config.str("REF_DEC_COL", "AUTO")
    if ra_override.upper() != "AUTO" or dec_override.upper() != "AUTO":
        return _column(table, ra_override), _column(table, dec_override)
    candidates = {
        "PS1": ("raMean", "decMean"), "SKYMAPPER": ("raj2000", "dej2000"),
        "P10-15": ("tyRA", "tyDE"), "2MASS": ("ra", "decl"),
    }
    for prefix, pair in candidates.items():
        if name.startswith(prefix):
            return _column(table, pair[0]), _column(table, pair[1])
    for pair in [("ra", "dec"), ("raj2000", "dej2000"), ("raMean", "decMean"), ("tyRA", "tyDE")]:
        if _has(table, pair[0]) and _has(table, pair[1]):
            return _column(table, pair[0]), _column(table, pair[1])
    raise ConfigError("Cannot identify catalog coordinates; set REF_RA_COL and REF_DEC_COL")


def magnitude_columns(table: Table, name: str, band: str, config: Config) -> tuple[str, str]:
    mag_override = config.str("REF_MAG_COL", "AUTO")
    err_override = config.str("REF_MAGERR_COL", "AUTO")
    if mag_override.upper() != "AUTO":
        return _column(table, mag_override), _column(table, err_override)
    if name.startswith("PS1"):
        return _column(table, f"{band}MeanApMag"), _column(table, f"{band}MeanApMagErr")
    if name == "SKYMAPPER-DR2":
        return _column(table, f"{band}_psf"), _column(table, f"e_{band}_psf")
    if name == "SDSS":
        return _column(table, f"modelmag_{band}"), _column(table, f"modelmagerr_{band}")
    if name == "2MASS":
        key = band[0].lower()
        return _column(table, f"{key}_m"), _column(table, f"{key}_msigcom")
    if name == "GAIA-DR3":
        if band.upper() == "G":
            return _column(table, "phot_g_mean_mag"), _column(table, "magerr")
        if _has(table, f"{band}_abmag_xpsp"):
            return _column(table, f"{band}_abmag_xpsp"), _column(table, f"{band}_abmagerr_xpsp")
    if name == "LS-DR10":
        return _column(table, f"{band}_ap"), _column(table, f"e_{band}_ap")
    if name == "P10-15":
        key = f"{band}'" if band in "ugriz" else band
        return _column(table, key), _column(table, f"e_{key}")
    for mag, err in [(band, f"e_{band}"), (f"{band}_mag", f"{band}_magerr"), (f"mag_{band}", f"e_mag_{band}")]:
        if _has(table, mag) and _has(table, err):
            return _column(table, mag), _column(table, err)
    raise ConfigError(f"Cannot identify {band}-band catalog magnitudes; set REF_MAG_COL and REF_MAGERR_COL")


def calibrator_mask(table: Table, name: str, band: str, config: Config) -> np.ndarray:
    mag_key, err_key = magnitude_columns(table, name, band, config)
    mag = np.asarray(table[mag_key], dtype=float)
    err = np.asarray(table[err_key], dtype=float)
    mask = np.isfinite(mag) & np.isfinite(err) & (err > 0)
    mask &= err < 1.0857362047581294 / config.float("CALIB_SNR_MIN", 10.0)
    low, high = config.pair("MAG_LIMIT", "14,23")
    selection_key = mag_key
    if name.startswith("PS1") and _has(table, "rMeanPSFMag"):
        selection_key = _column(table, "rMeanPSFMag")
    selection_mag = np.asarray(table[selection_key], dtype=float)
    mask &= (selection_mag >= low) & (selection_mag <= high)
    if name == "SDSS" and _has(table, "clean"):
        mask &= np.asarray(table[_column(table, "clean")]).astype(bool)
    if config.bool("STRICT", True) and name.startswith("PS1"):
        required = ["iMeanPSFMag", "iMeanKronMag", "gMeanPSFMag", "gMeanPSFMagStd", "gMeanPSFMagNpt", "rMeanPSFMagNpt", "iMeanPSFMagNpt", "zMeanPSFMagNpt"]
        if all(_has(table, key) for key in required):
            i_psf = np.asarray(table[_column(table, "iMeanPSFMag")], dtype=float)
            i_kron = np.asarray(table[_column(table, "iMeanKronMag")], dtype=float)
            g_psf = np.asarray(table[_column(table, "gMeanPSFMag")], dtype=float)
            mask &= (i_psf >= 14) & (i_psf - i_kron >= -1.5) & (i_psf - i_kron <= -0.04) & (g_psf - i_psf <= 3)
            npt = np.array([np.asarray(table[_column(table, f"{b}MeanPSFMagNpt")], dtype=float) for b in "griz"])
            mask &= np.all(npt >= 6, axis=0)
            std = np.asarray(table[_column(table, "gMeanPSFMagStd")], dtype=float)
            limit = (-59562.88132240652 + 26033.76397640325 * g_psf + 4904.584447388286 * g_psf**2 + 516.1652478744579 * g_psf**3 - 32.65924784026809 * g_psf**4 + 7.597578720012634e-06 * g_psf**8 - 9.384153316363922e-08 * g_psf**9)
            mask &= std <= limit
    return mask
