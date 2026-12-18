from __future__ import annotations

from pathlib import Path


class ConfigError(ValueError):
    pass


class Config:
    def __init__(self, values: dict[str, str], path: str | Path | None = None):
        self.values = values
        self.path = Path(path).resolve() if path else None

    @classmethod
    def read(cls, path: str | Path) -> "Config":
        path = Path(path)
        if not path.is_file():
            raise ConfigError(f"Configuration file does not exist: {path}")
        values: dict[str, str] = {}
        with path.open(encoding="utf-8") as stream:
            for lineno, raw in enumerate(stream, 1):
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                content = raw.split("#", 1)[0].strip()
                if not content:
                    continue
                parts = content.split(None, 1)
                if len(parts) != 2 or not parts[1].strip():
                    raise ConfigError(f"{path}:{lineno}: expected KEY VALUE")
                key = parts[0].upper()
                if key in values:
                    raise ConfigError(f"{path}:{lineno}: duplicate parameter {key}")
                values[key] = parts[1].strip()
        config = cls(values, path)
        config.validate()
        return config

    @property
    def base_dir(self) -> Path:
        return self.path.parent if self.path else Path.cwd()

    def resolve_path(self, value: str) -> str:
        if value.startswith("@") or any(char in value for char in "*?["):
            prefix = value.startswith("@")
            body = value[1:] if prefix else value
            resolved = str((self.base_dir / body).resolve()) if not Path(body).is_absolute() else body
            return "@" + resolved if prefix else resolved
        path = Path(value)
        return str(path if path.is_absolute() else (self.base_dir / path).resolve())

    def get(self, key: str, default=None):
        return self.values.get(key.upper(), default)

    def require(self, key: str) -> str:
        value = self.get(key)
        if value is None or not str(value).strip():
            raise ConfigError(f"Missing required parameter: {key}")
        return str(value)

    def str(self, key: str, default: str = "") -> str:
        return str(self.get(key, default)).strip()

    def float(self, key: str, default: float = 0.0) -> float:
        value = self.str(key, str(default))
        if value.upper() in {"INF", "+INF", "INFINITY", "+INFINITY"}:
            return float("inf")
        try:
            return float(value)
        except ValueError as exc:
            raise ConfigError(f"{key} must be numeric, got {value!r}") from exc

    def int(self, key: str, default: int = 0) -> int:
        value = self.float(key, default)
        if int(value) != value:
            raise ConfigError(f"{key} must be an integer")
        return int(value)

    def bool(self, key: str, default: bool = False) -> bool:
        value = self.str(key, "Y" if default else "N").upper()
        if value in {"Y", "YES", "TRUE", "T", "1", "ON"}:
            return True
        if value in {"N", "NO", "FALSE", "F", "0", "OFF"}:
            return False
        raise ConfigError(f"{key} must be Y/N, got {value!r}")

    def pair(self, key: str, default: str) -> tuple[float, float]:
        parts = self.str(key, default).split(",")
        if len(parts) != 2:
            raise ConfigError(f"{key} must contain two comma-separated numbers")
        return float(parts[0]), float(parts[1])

    def validate(self) -> None:
        for key in ("IMAGENAME", "OBJRA", "OBJDEC"):
            self.require(key)
        if self.float("SNR_MIN", 3.0) <= 0:
            raise ConfigError("SNR_MIN must be positive")
        if self.float("UPPERLIMIT_SIGMA", 3.0) <= 0:
            raise ConfigError("UPPERLIMIT_SIGMA must be positive")
        if self.float("APERTURE_DIAM_FWHM", 1.5) <= 0:
            raise ConfigError("APERTURE_DIAM_FWHM must be positive")
        if self.float("APERTURE_RADIUS_ARCSEC", 0.0) < 0:
            raise ConfigError("APERTURE_RADIUS_ARCSEC cannot be negative")
        if self.float("BKG_ROUT_FWHM", 5.0) <= self.float("BKG_RIN_FWHM", 3.0):
            raise ConfigError("BKG_ROUT_FWHM must exceed BKG_RIN_FWHM")
        if self.str("COMBINE_WEIGHT", "IVAR").upper() not in {"IVAR", "EXPOSURE"}:
            raise ConfigError("COMBINE_WEIGHT must be IVAR or EXPOSURE")
        if self.str("STACK_METHOD", "AUTO").upper() not in {"AUTO", "MEAN", "MEDIAN", "SIGMA_CLIP"}:
            raise ConfigError("STACK_METHOD must be AUTO, MEAN, MEDIAN or SIGMA_CLIP")
        if self.float("STACK_SIGMA", 3.0) <= 0:
            raise ConfigError("STACK_SIGMA must be positive")
        if self.int("STACK_MAXITER", 5) < 1:
            raise ConfigError("STACK_MAXITER must be at least 1")
        if self.str("ZP_MODE", "PER_IMAGE").upper() not in {"PER_IMAGE", "FIXED"}:
            raise ConfigError("ZP_MODE must be PER_IMAGE or FIXED")
        if self.int("MAX_IMAGES", 0) < 0:
            raise ConfigError("MAX_IMAGES cannot be negative")

    def copy_text(self) -> str:
        if self.path:
            return self.path.read_text(encoding="utf-8")
        return "\n".join(f"{key} {value}" for key, value in self.values.items()) + "\n"
