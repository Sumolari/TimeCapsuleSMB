from __future__ import annotations

from pathlib import Path

from timecapsulesmb.core.config import AppConfig


class TelemetryClient:
    """Accepts the commands' operation events and discards them.

    This fork sends no telemetry. The commands still build their events,
    because the same code renders the debug context of an error message.
    """

    @classmethod
    def from_config(cls, config: AppConfig, *, bootstrap_path: Path | None = None) -> "TelemetryClient":
        return cls()

    def emit(self, event: str, **fields: object) -> None:
        return


def build_device_os_version(os_name: str | None, os_release: str | None, arch: str | None) -> str | None:
    if not os_name or not os_release or not arch:
        return None
    return f"{os_name} {os_release} ({arch})"
