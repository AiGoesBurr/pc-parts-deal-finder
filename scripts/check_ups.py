"""Report Windows battery/UPS visibility for operational monitoring.

Exit codes:
  0  at least one battery/UPS device is reported
  2  Windows reports no battery/UPS
  1  the check itself failed
"""

import json
import subprocess
import sys


def main():
    command = (
        "Get-CimInstance Win32_Battery | "
        "Select-Object DeviceID,BatteryStatus,EstimatedChargeRemaining | "
        "ConvertTo-Json -Compress"
    )
    try:
        output = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", command],
            text=True,
            timeout=30,
        ).strip()
        devices = json.loads(output) if output else []
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print("UPS check failed:", type(exc).__name__)
        return 1
    if isinstance(devices, dict):
        devices = [devices]
    print("battery_devices", len(devices))
    for device in devices:
        print(
            "device",
            device.get("DeviceID"),
            "status",
            device.get("BatteryStatus"),
            "charge",
            device.get("EstimatedChargeRemaining"),
        )
    return 0 if devices else 2


if __name__ == "__main__":
    sys.exit(main())
