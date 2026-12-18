from __future__ import annotations

import json
import logging
import math
import threading
import time
import uuid
from pathlib import Path

import numpy as np
from astropy.table import Table

from .catalog import SUPPORTED, load_catalog, prepare_catalog
from .config import Config
from .metadata import load_records, parse_t0
from .photometry import PhotometryEngine
from .products import (
    REQUIRED_COLUMNS,
    lightcurve_rows,
    stacked_lightcurve_rows,
    write_csv,
    write_products,
    write_stack,
)
from .rebin import combine
from .stack_photometry import measure_stack


PROJECT_DIR = Path(__file__).resolve().parent.parent


def json_safe(value):
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items() if not str(key).startswith("_")}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        return float(value) if math.isfinite(float(value)) else None
    if isinstance(value, (np.bool_, bool)):
        return bool(value)
    if isinstance(value, Path):
        return str(value)
    return value


def default_values() -> dict[str, str]:
    config_path = PROJECT_DIR / "snasp.config"
    config = Config.read(config_path)
    values = dict(config.values)
    for key in ("IMAGENAME", "LOCAL_REFCAT", "ASTREFCAT_NAME", "P10TAB15PATH"):
        value = values.get(key, "").strip()
        if value:
            values[key] = config.resolve_path(value)
    values["OUTPUT_DIR"] = str(PROJECT_DIR / "snasp_web_output")
    values["FILTER_INPUT_BAND"] = "Y"
    values["UPPERLIMIT_SIGMA"] = values.get("UPPERLIMIT_SIGMA", "3.0")
    values["DISCARD"] = values.get("DISCARD", "N")
    values["OVERWRITE"] = "Y"
    return values


class WebSession:
    def __init__(self, values: dict[str, str]):
        self.id = uuid.uuid4().hex[:10]
        self.values = {str(key).upper(): str(value) for key, value in values.items()}
        self.lock = threading.RLock()
        self.status = "queued"
        self.phase = "等待处理"
        self.error = ""
        self.progress = {"current": 0, "total": 0}
        self.created_at = time.time()
        self.config: Config | None = None
        self.output: Path | None = None
        self.t0 = None
        self.records = []
        self.measurements: list[dict] = []
        self.engine: PhotometryEngine | None = None
        self.reference_fwhm_arcsec: float | None = None
        self.tracks: list[dict] = []
        self.image_tracks: dict[int, str] = {}
        self.groups: list[dict] = []
        self.single_rows: dict[int, dict] = {}
        self.next_group_id = 1
        self.next_track_id = 1
        self.stack_status = "idle"
        self.stack_error = ""
        self.stack_progress = {"current": 0, "total": 0}
        self.stack_rows: dict[int, dict] = {}
        self.logger: logging.Logger | None = None

    def start(self) -> None:
        thread = threading.Thread(target=self._run_photometry, name=f"snasp-phot-{self.id}", daemon=True)
        thread.start()

    def _set_progress(self, phase: str, current: int, total: int) -> None:
        with self.lock:
            self.phase = phase
            self.progress = {"current": current, "total": total}

    def _run_photometry(self) -> None:
        try:
            with self.lock:
                self.status = "running"
                self.phase = "读取配置与 FITS 头文件"
            config = Config(dict(self.values))
            config.validate()
            output = Path(config.resolve_path(config.str("OUTPUT_DIR", "snasp_web_output"))).resolve()
            if output.exists() and any(output.iterdir()) and not config.bool("OVERWRITE", False):
                raise FileExistsError(f"输出目录非空：{output}；请更换目录或启用 OVERWRITE")
            output.mkdir(parents=True, exist_ok=True)
            logger = logging.getLogger(f"snasp.web.{self.id}")
            logger.setLevel(logging.INFO)
            logger.propagate = False
            handler = logging.FileHandler(output / "snasp_web.log", encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
            logger.addHandler(handler)
            with self.lock:
                self.config = config
                self.output = output
                self.logger = logger
                (output / "config_used.config").write_text(
                    "\n".join(f"{key} {value}" for key, value in config.values.items()) + "\n",
                    encoding="utf-8",
                )
            logger.info("Web session %s starting", self.id)

            records = load_records(config)
            t0 = parse_t0(config)
            if config.bool("EXCLUDE_PRE_T0", False):
                records = [record for record in records if record.start > t0]
                if not records:
                    raise ValueError("参考时刻之后没有可用曝光")
            for index, record in enumerate(records):
                record.index = index
            config.values["BAND"] = records[0].band
            logger.info("Loaded %d images, band=%s", len(records), records[0].band)
            self._set_progress("加载参考星表", 0, len(records))
            if config.str("ZP_MODE", "PER_IMAGE").upper() == "FIXED":
                catalog, catalog_name = Table({"ra": [], "dec": []}), "FIXED"
            else:
                catalog, catalog_name, _ = load_catalog(config, records[0])
                catalog = prepare_catalog(catalog, catalog_name, config)
            engine = PhotometryEngine(config, catalog, catalog_name)

            measurements = []
            processed_records = []
            reference_fwhm_arcsec = None
            for number, record in enumerate(records, 1):
                self._set_progress(f"逐帧测光：{record.name}", number - 1, len(records))
                started = time.time()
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
                processed_records.append(record)
                logger.info(
                    "[%d/%d] %s SNR=%.3f ZP=%.4f %.2fs",
                    number, len(records), record.name, result["snr"], result["zeropoint"], time.time() - started,
                )
                self._set_progress(f"逐帧测光：{record.name}", number, len(records))
            if not measurements:
                raise ValueError("没有图像产生有效测光结果")

            for index, (record, result) in enumerate(zip(processed_records, measurements)):
                record.index = index
                result["index"] = index
            with self.lock:
                self.records = processed_records
                self.measurements = measurements
                self.engine = engine
                self.t0 = t0
                self.reference_fwhm_arcsec = reference_fwhm_arcsec
                self._build_tracks()
                single_bins = []
                for index, measurement in enumerate(measurements):
                    item = combine(measurements, [index], config.str("COMBINE_WEIGHT", "IVAR"))
                    item.close_reason = "single_exposure"
                    single_bins.append(item)
                    self.single_rows[index] = self._row_for_bin(
                        item, 0, "Single-exposure forced-aperture photometry",
                    )
                write_products(output, single_bins, measurements, processed_records, config, t0)
                self.status = "ready"
                self.phase = f"已完成 {len(measurements)} 张图像的逐帧测光"
                self.progress = {"current": len(measurements), "total": len(measurements)}
                self._write_export("statistical")
                self._save_state()
            logger.info("Photometry complete: %d exposures", len(measurements))
        except Exception as exc:
            with self.lock:
                self.status = "error"
                self.phase = "处理失败"
                self.error = str(exc)
            if self.logger:
                self.logger.exception("Photometry failed")

    def _build_tracks(self) -> None:
        track_by_key = {}
        for record in self.records:
            telescope = str(record.header.get("TELESCOP", "")).strip()
            instrument = str(record.header.get("INSTRUME", "")).strip()
            device = str(record.header.get("DEVICE", record.header.get("CAMERA", ""))).strip()
            telescope = telescope or "未知望远镜"
            instrument = instrument or device or "未知设备"
            key = f"{telescope}\n{instrument}"
            if key not in track_by_key:
                track_id = f"track-{self.next_track_id}"
                self.next_track_id += 1
                track = {"id": track_id, "name": f"{telescope} · {instrument}", "telescope": telescope, "instrument": instrument}
                self.tracks.append(track)
                track_by_key[key] = track_id
            self.image_tracks[record.index] = track_by_key[key]

    def _require_ready(self) -> None:
        if self.status != "ready":
            raise ValueError("逐帧测光尚未完成")
        if self.stack_status == "running":
            raise ValueError("stack-phot 正在运行，请等待完成后再修改分组")

    def _track(self, track_id: str) -> dict:
        for track in self.tracks:
            if track["id"] == track_id:
                return track
        raise KeyError("设备轨不存在")

    def _row_metadata(self, row: dict, item, group_id: int, comment: str) -> dict:
        members = [self.measurements[index] for index in item.indices]
        record = self.records[members[0]["index"]]
        telescope = self.config.str("TELESCOPE", "AUTO")
        instrument = self.config.str("INSTRUMENT", "AUTO")
        if telescope.upper() == "AUTO":
            telescope = str(record.header.get("TELESCOP", "")).strip()
        if instrument.upper() == "AUTO":
            instrument = str(record.header.get("INSTRUME", "")).strip()
        row.update({
            "group_id": group_id,
            "comment": comment,
            "telescope": telescope,
            "instrument": instrument,
            "discard": self.config.str("DISCARD", "N").lower(),
        })
        return row

    def _row_for_bin(self, item, group_id: int, comment: str) -> dict:
        row = lightcurve_rows([item], self.measurements, self.records, self.config, self.t0)[0]
        return self._row_metadata(row, item, group_id, comment)

    def _invalidate_stacks(self) -> None:
        self.stack_status = "idle"
        self.stack_error = ""
        self.stack_progress = {"current": 0, "total": 0}
        self.stack_rows = {}
        if self.output:
            (self.output / "lightcurve_stacked.csv").unlink(missing_ok=True)
            stack_dir = self.output / "stacks"
            if stack_dir.is_dir():
                for old_stack in stack_dir.glob("stack_*.fits"):
                    old_stack.unlink()

    def add_track(self, name: str) -> dict:
        with self.lock:
            self._require_ready()
            name = name.strip()
            if not name:
                raise ValueError("设备轨名称不能为空")
            track = {"id": f"track-{self.next_track_id}", "name": name, "telescope": "", "instrument": ""}
            self.next_track_id += 1
            self.tracks.append(track)
            self._save_state()
            return track

    def rename_track(self, track_id: str, name: str) -> None:
        with self.lock:
            self._require_ready()
            name = name.strip()
            if not name:
                raise ValueError("设备轨名称不能为空")
            self._track(track_id)["name"] = name
            self._save_state()

    def delete_track(self, track_id: str, move_to: str | None = None) -> None:
        with self.lock:
            self._require_ready()
            self._track(track_id)
            if len(self.tracks) <= 1:
                raise ValueError("至少需要保留一条设备轨")
            members = [index for index, value in self.image_tracks.items() if value == track_id]
            if any(group["track_id"] == track_id for group in self.groups):
                raise ValueError("请先解除该设备轨上的叠加组")
            if members:
                if not move_to or move_to == track_id:
                    raise ValueError("请选择接收图像的设备轨")
                self._track(move_to)
                for index in members:
                    self.image_tracks[index] = move_to
            self.tracks = [track for track in self.tracks if track["id"] != track_id]
            self._save_state()

    def move_image(self, image_id: int, track_id: str) -> None:
        with self.lock:
            self._require_ready()
            self._track(track_id)
            if image_id not in self.image_tracks:
                raise KeyError("图像不存在")
            if any(image_id in group["image_ids"] for group in self.groups):
                raise ValueError("该图像已属于叠加组，请先双击解除叠加组")
            self.image_tracks[image_id] = track_id
            self._save_state()

    def _create_group(self, track_id: str, positions: list[int], uniform: bool = False) -> dict:
        item = combine(self.measurements, positions, self.config.str("COMBINE_WEIGHT", "IVAR"))
        item.close_reason = "uniform_web" if uniform else "manual_web"
        item.extra["last_end"] = max(self.measurements[index]["end_rel"] for index in positions)
        group_id = self.next_group_id
        self.next_group_id += 1
        method = "Uniform" if uniform else "Manual"
        group = {
            "id": group_id,
            "track_id": track_id,
            "image_ids": positions,
            "_bin": item,
            "row": self._row_for_bin(item, group_id, f"{method} statistical stack ({len(positions)} images)"),
        }
        self.groups.append(group)
        self.groups.sort(key=lambda value: value["row"]["mjd"])
        return group

    def add_group(self, track_id: str, image_ids: list[int]) -> dict:
        with self.lock:
            self._require_ready()
            self._track(track_id)
            image_ids = list(dict.fromkeys(int(value) for value in image_ids))
            if len(image_ids) < 2:
                raise ValueError("一个叠加组至少需要两张图像")
            if any(self.image_tracks.get(index) != track_id for index in image_ids):
                raise ValueError("叠加组成员必须属于同一设备轨")
            occupied = {index for group in self.groups for index in group["image_ids"]}
            if occupied.intersection(image_ids):
                raise ValueError("所选图像已属于其他叠加组")
            id_set = set(image_ids)
            track_images = [index for index, value in self.image_tracks.items() if value == track_id]
            track_images.sort(key=lambda index: self.measurements[index]["start_mjd"])
            selected = [index for index in track_images if index in id_set]
            if len(selected) != len(image_ids):
                raise ValueError("所选图像不存在")
            first = track_images.index(selected[0])
            last = track_images.index(selected[-1])
            if selected != track_images[first:last + 1]:
                raise ValueError("叠加组必须由设备轨内时间连续的图像组成")
            group = self._create_group(track_id, selected)
            self._invalidate_stacks()
            self._write_export("statistical")
            self._save_state()
            return group

    def uniform_groups(self, size: int) -> dict:
        with self.lock:
            self._require_ready()
            if isinstance(size, bool) or not isinstance(size, int) or size < 2:
                raise ValueError("均匀分组的每组帧数必须是大于等于 2 的整数")
            self.groups = []
            self.next_group_id = 1
            for track in self.tracks:
                images = [index for index, value in self.image_tracks.items() if value == track["id"]]
                images.sort(key=lambda index: (self.measurements[index]["start_mjd"], self.measurements[index]["file"]))
                for first in range(0, len(images) - size + 1, size):
                    self._create_group(track["id"], images[first:first + size], uniform=True)
            self._invalidate_stacks()
            self._write_export("statistical")
            self._save_state()
            grouped_images = sum(len(group["image_ids"]) for group in self.groups)
            return {
                "groups": len(self.groups),
                "grouped_images": grouped_images,
                "ungrouped_images": len(self.measurements) - grouped_images,
            }

    def delete_group(self, group_id: int) -> None:
        with self.lock:
            self._require_ready()
            original = len(self.groups)
            self.groups = [group for group in self.groups if group["id"] != group_id]
            if len(self.groups) == original:
                raise KeyError("叠加组不存在")
            self._invalidate_stacks()
            self._write_export("statistical")
            self._save_state()

    def start_stacks(self) -> None:
        with self.lock:
            self._require_ready()
            if not self.groups:
                raise ValueError("请先建立至少一个叠加组")
            self.stack_status = "running"
            self.stack_error = ""
            self.stack_rows = {}
            self.stack_progress = {"current": 0, "total": len(self.groups)}
            self.phase = "准备生成叠加图像"
        thread = threading.Thread(target=self._run_stacks, name=f"snasp-stack-{self.id}", daemon=True)
        thread.start()

    def _run_stacks(self) -> None:
        try:
            stack_dir = self.output / "stacks"
            stack_dir.mkdir(parents=True, exist_ok=True)
            for old_stack in stack_dir.glob("stack_*.fits"):
                old_stack.unlink()
            groups = list(self.groups)
            for number, group in enumerate(groups, 1):
                with self.lock:
                    self.phase = f"叠加并测光：组 G{group['id']:03d}"
                item = group["_bin"]
                path = stack_dir / f"stack_{group['id']:03d}.fits"
                write_stack(path, item, self.measurements, self.records, self.config, self.t0)
                measured = measure_stack(
                    path, item, self.measurements, self.records, self.config,
                    self.engine, self.reference_fwhm_arcsec,
                )
                row = stacked_lightcurve_rows(
                    [measured], [item], self.measurements, self.records, self.config, self.t0,
                )[0]
                row = self._row_metadata(
                    row, item, group["id"], f"Direct forced-aperture photometry on stacked image ({len(item.indices)} images)",
                )
                with self.lock:
                    self.stack_rows[group["id"]] = row
                    self.stack_progress = {"current": number, "total": len(groups)}
                if self.logger:
                    self.logger.info("G%03d stack photometry complete, SNR=%.3f", group["id"], row["snr"])
            with self.lock:
                self.stack_status = "ready"
                self.phase = "stack-phot 测光完成"
                self._write_export("stack")
                self._save_state()
        except Exception as exc:
            with self.lock:
                self.stack_status = "error"
                self.stack_error = str(exc)
                self.phase = "stack-phot 处理失败"
                self.stack_rows = {}
            if self.logger:
                self.logger.exception("Stack photometry failed")

    def _export_rows(self, kind: str) -> list[dict]:
        grouped = {index for group in self.groups for index in group["image_ids"]}
        rows = []
        if kind == "statistical":
            rows.extend(group["row"] for group in self.groups)
        elif kind == "stack":
            if self.stack_status != "ready":
                raise ValueError("尚未生成有效的 stack-phot 测光数据")
            rows.extend(self.stack_rows[group["id"]] for group in self.groups)
        else:
            raise KeyError("未知导出类型")
        rows.extend(self.single_rows[index] for index in range(len(self.measurements)) if index not in grouped)
        rows.sort(key=lambda row: row["mjd"])
        return rows

    def _write_export(self, kind: str) -> Path:
        if not self.output:
            raise ValueError("输出目录尚未建立")
        filename = "lightcurve_statistical.csv" if kind == "statistical" else "lightcurve_stacked.csv"
        path = self.output / filename
        write_csv(path, self._export_rows(kind), REQUIRED_COLUMNS)
        return path

    def export(self, kind: str) -> Path:
        with self.lock:
            self._require_ready()
            return self._write_export(kind)

    def _save_state(self) -> None:
        if not self.output:
            return
        state = self.state()
        state["saved_at"] = time.time()
        (self.output / "web_session.json").write_text(
            json.dumps(json_safe(state), ensure_ascii=False, indent=2, allow_nan=False),
            encoding="utf-8",
        )

    def state(self) -> dict:
        with self.lock:
            images = []
            for index, measurement in enumerate(self.measurements):
                record = self.records[index]
                images.append({
                    "id": index,
                    "file": record.name,
                    "path": str(record.path),
                    "start": record.start.isot,
                    "end": record.end.isot,
                    "start_mjd": record.start_mjd,
                    "end_mjd": record.end_mjd,
                    "mjd": record.mid_mjd,
                    "start_rel": measurement["start_rel"],
                    "end_rel": measurement["end_rel"],
                    "exposure": record.exposure,
                    "band": record.band,
                    "telescope": str(record.header.get("TELESCOP", "")),
                    "instrument": str(record.header.get("INSTRUME", "")),
                    "track_id": self.image_tracks.get(index),
                    "row": self.single_rows.get(index),
                })
            groups = [{
                "id": group["id"],
                "track_id": group["track_id"],
                "image_ids": group["image_ids"],
                "row": group["row"],
            } for group in self.groups]
            return json_safe({
                "id": self.id,
                "status": self.status,
                "phase": self.phase,
                "error": self.error,
                "progress": self.progress,
                "created_at": self.created_at,
                "output_dir": str(self.output) if self.output else "",
                "t0": {"isot": self.t0.isot, "mjd": self.t0.mjd} if self.t0 is not None else None,
                "config": self.values,
                "images": images,
                "tracks": self.tracks,
                "groups": groups,
                "stack": {
                    "status": self.stack_status,
                    "error": self.stack_error,
                    "progress": self.stack_progress,
                    "rows": self.stack_rows,
                },
            })


class SessionManager:
    def __init__(self):
        self.sessions: dict[str, WebSession] = {}
        self.lock = threading.Lock()

    def create(self, values: dict[str, str]) -> WebSession:
        session = WebSession(values)
        with self.lock:
            self.sessions[session.id] = session
        session.start()
        return session

    def get(self, session_id: str) -> WebSession:
        with self.lock:
            if session_id not in self.sessions:
                raise KeyError("会话不存在或已过期")
            return self.sessions[session_id]
