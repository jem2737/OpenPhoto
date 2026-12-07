"""Board power from the Jetson INA3221 sensor, when one is present."""
import re
from pathlib import Path
from typing import Optional

_RAIL = "VDD_IN"
_LABEL = re.compile(r"in([0-9]+)_label")


def _read(path: Path) -> str:
    return path.read_text(encoding="ascii").strip()


def read_power_watts(hwmon_root: Path = Path("/sys/class/hwmon")) -> Optional[float]:
    """Return the VDD_IN rail power in watts, or None when it cannot be read."""
    try:
        sensors = sorted(hwmon_root.glob("hwmon*"))
    except Exception:
        return None
    for sensor in sensors:
        try:
            if _read(sensor / "name") != "ina3221":
                continue
            for label in sorted(sensor.glob("in*_label")):
                match = _LABEL.fullmatch(label.name)
                if match is None or _read(label) != _RAIL:
                    continue
                channel = match.group(1)
                millivolts = int(_read(sensor / f"in{channel}_input"))
                milliamps = int(_read(sensor / f"curr{channel}_input"))
                return round(millivolts * milliamps / 1e6, 2)
        except Exception:
            continue
    return None
