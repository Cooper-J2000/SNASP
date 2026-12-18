# SNASP

**SNASP (SNR-based Adaptive Stacking Photometry)** is a Python toolkit for ground-based astronomical FITS images. It combines forced-aperture photometry, per-image calibration, adaptive or manual exposure grouping, robust image stacking, and stacked-image photometry.

SNASP provides both an interactive web interface and a command-line pipeline. The implementation follows the statistical combination concepts used by Swift/UVOT `uvotproduct`, with additional support for ground-based reference catalogs, local backgrounds, physical apertures, and manual stacking groups.

## Features

- Forced-aperture target photometry with signed fluxes, local background estimates, and upper limits.
- Per-image zero-point calibration or a fixed zero point.
- Local and online reference catalogs.
- Adaptive statistical grouping from the command line.
- Manual, non-overlapping stacking groups in the web interface.
- Robust stacked FITS images with WCS registration, exposure normalization, weight maps, and exposure maps.
- Direct forced-aperture photometry on stacked images.
- Interactive exposure tracks and light curves with linked time axes.
- CSV output compatible with downstream light-curve processing.

## Requirements

- Python 3.10 or later
- NumPy
- Astropy
- Photutils
- SciPy
- Matplotlib
- Requests

HEASoft, SExtractor, and astroquery are not required.

Install the dependencies:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

## Web interface

Start the local server from the repository root:

```bash
python -m snasp.web
```

The default address is `http://127.0.0.1:8765`. To start the server without opening a browser:

```bash
python -m snasp.web --no-browser --host 127.0.0.1 --port 8765
```

### Workflow

1. Select one band and configure the image path, output path, reference catalog, target coordinates, and reference epoch.
2. Expand **Advanced parameter configuration** to adjust calibration, aperture, detection, and stacking settings.
3. Load the images and run per-exposure photometry.
4. Optionally enter an integer of at least two in the device-track toolbar and click **Uniform grouping**. Each track is independently ordered by time and divided into complete groups of N frames; any remainder smaller than N stays ungrouped. This replaces the current grouping scheme.
5. Drag horizontally along one device track to create a group of consecutive exposures.
6. Drag an ungrouped exposure vertically to move it to another device track without changing its time.
7. Double-click a group outline to remove the group.
8. Generate stacked-image photometry and export the resulting tables.

Device tracks are initially derived from the FITS `TELESCOP` and `INSTRUME` keywords. Each segment represents one exposure, using its start time and exposure duration. Hovering over a segment displays its file name and metadata.

The light curve uses:

- Light gray for individual exposures.
- Blue for statistical combinations of manual groups.
- Green for direct photometry on stacked images.

Detections have horizontal and vertical error bars. Upper limits use an inverted triangle and a horizontal time-coverage line without a vertical error bar. The magnitude axis is reversed so that brighter magnitudes appear higher.

The time axis supports linear or logarithmic seconds relative to T0, and linear MJD. Logarithmic relative time displays only positive times. Hold the right mouse button on a device track and drag horizontally to zoom around the clicked time: drag right to zoom in or left to zoom out. The clicked time remains anchored at its original screen position, and the light curve follows the same range.

## Command-line pipeline

Edit `snasp.config`, then run:

```bash
python snasp.py -c snasp.config
```

To skip stacked FITS products and stacked-image photometry:

```bash
python snasp.py -c snasp.config --no-stacks
```

The command-line pipeline supports adaptive grouping through `GROUP_SIZES=AUTO`. A comma-separated list such as `GROUP_SIZES=3,2,4` provides reproducible manual grouping; the values must sum to the number of valid input exposures.

## Input requirements

Each input image must contain:

- A two-dimensional image HDU with celestial WCS.
- An exposure start time in `DATE-OBS`, `MJD-OBS`, or `JD`.
- A positive exposure duration in `EXPTIME`, `EXPOSURE`, `ONTIME`, or `TELAPSE`.
- A gain value when `GAIN=AUTO`, or a positive configured `GAIN`.

`IMAGENAME` accepts a file, directory, wildcard, comma-separated list, or `@file-list`. Relative paths in `snasp.config` are resolved relative to the configuration file.

Important configuration entries include:

| Entry | Purpose |
| --- | --- |
| `IMAGENAME` | Input FITS images |
| `OBJRA`, `OBJDEC` | ICRS target coordinates |
| `BAND` | Photometric band; one band per run |
| `T0`, `T0_FORMAT` | UTC, MJD, or JD reference epoch |
| `ASTREF_CATALOG` | Reference catalog selection |
| `LOCAL_REFCAT` | Local catalog path when `ASTREF_CATALOG=FILE` |
| `GAIN` | Electrons per ADU, or `AUTO` |
| `APERTURE_RADIUS_ARCSEC` | Fixed aperture radius; zero enables FWHM scaling |
| `SNR_MIN` | Detection threshold |
| `UPPERLIMIT_SIGMA` | Upper-limit significance |
| `COMBINE_WEIGHT` | `IVAR` or `EXPOSURE` statistical weighting |
| `STACK_METHOD` | `AUTO`, `MEAN`, `MEDIAN`, or `SIGMA_CLIP` |
| `OUTPUT_DIR` | Output directory |

Supported catalog identifiers are `FILE`, `PS1-DR1`, `PS1-DR2`, `SKYMAPPER-DR2`, `SDSS`, `2MASS`, `GAIA-DR3`, `LS-DR10`, and `P10-15`. Online catalogs are cached locally. Provide the appropriate local files when using `FILE` or `P10-15`.

## Output products

The command-line pipeline writes the following products to `OUTPUT_DIR`:

- `lightcurve.csv`: statistically combined photometry.
- `lightcurve_stacked.csv`: direct stacked-image photometry.
- `exposures.csv`: per-exposure metadata, calibration, and measurements.
- `groups.csv`: exposure-to-group assignments and weights.
- `stacks/stack_XXX.fits`: stacked science, `WEIGHT`, and `EXPOSURE` images.
- `stacking_timeline.png` and `lightcurve.png`: diagnostic plots.
- `snasp.log` and `config_used.config`: run log and effective configuration.

The web interface also writes `web_session.json`, `snasp_web.log`, and the current manual grouping state. Its export action downloads `lightcurve_statistical.csv`, plus `lightcurve_stacked.csv` when valid stacked-image results are available. Grouped exposures are represented by their group result; ungrouped exposures retain their individual measurements.

Both export formats begin with these 17 columns in this exact order:

```text
time,time_err,time_unit,mjd,band,flux_density,flux_density_err,flux_density_unit,mag_system,gext_corr,upperlimit,host_subtracted,discard,telescope,instrument,reference,comment
```

For optical magnitude rows, `flux_density` contains the magnitude and `flux_density_unit=magnitude`. Upper-limit rows have `upperlimit=y` and an empty magnitude error. `time` and `mjd` identify the midpoint of the exposure coverage, while `time_err` is half of the total coverage in seconds.

## Method overview

Each exposure is measured independently at the target coordinates. Reference stars provide a zero point and its uncertainty unless fixed-zero-point mode is selected. Statistical groups combine calibrated fluxes using inverse-variance or exposure-time weights. Group times use the full exposure coverage rather than the sum of exposure durations.

Stacked images are registered to a reference WCS, background-subtracted, normalized to a common zero point, and corrected for input/output pixel-area ratios. `AUTO` uses a weighted mean for two inputs, a median for three inputs, and sigma-clipped weighted averaging for larger groups. Rejected pixels do not contribute to the accumulated weight or exposure.

Statistical and stacked-image measurements use the same target coordinates, physical aperture, group times, magnitude system, and upper-limit definition.

## Acknowledgements and Swift/UVOT method references

SNASP was developed with reference to the **official NASA Swift/UVOT processing pipeline**. In particular, its per-exposure measurement strategy, adaptive statistical grouping, exposure-coverage timing, and orphan-group merging were informed by `uvotproduct` and the UVOT rebinning implementation. SNASP adapts these concepts for ground-based FITS images and adds an independent interactive workflow, local catalog calibration, robust image stacking, and stacked-image photometry.

Official Swift/HEASARC references used during development:

- [`uvotproduct` help and algorithm description](https://heasarc.gsfc.nasa.gov/docs/software/lheasoft/help/uvotproduct.html)
- [HEASoft 6.35.2 `uvotproduct` source](https://heasarc.gsfc.nasa.gov/FTP/software/lheasoft/lheasoft6.35.2/src/swift/uvot/tasks/uvotproduct/uvotproduct)
- [HEASoft 6.35.2 `UVOT::Rebin` source](https://heasarc.gsfc.nasa.gov/FTP/software/lheasoft/lheasoft6.35.2/src/swift/uvot/lib/perl/UVOT/Rebin.pm)
- [`uvotmaghist` help](https://heasarc.gsfc.nasa.gov/docs/software/lheasoft/help/uvotmaghist.html)

SNASP is an independent Python implementation and is not an official Swift or HEASoft software product.
