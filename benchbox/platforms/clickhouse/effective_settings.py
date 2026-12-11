from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from benchbox.platforms.spark_effective_config import (
    EFFECTIVE_SESSION_CONFIG_VERSION,
    SNAPSHOT_AFTER_CONFIGURATION,
    SNAPSHOT_RUN_START,
    STATUS_CAPTURED,
    STATUS_NOT_READABLE,
    redact_spark_conf_value,
    redact_spark_conf_values,
)

CHANGED_SETTINGS_SOURCE = "system.settings"
CHANGED_SETTINGS_QUERY = "SELECT name, value FROM system.settings WHERE changed ORDER BY name"
CHANGED_BEFORE_RUN = "changed_before_run"


@dataclass
class _Snapshot:
    status: str
    values: dict[str, str]


@dataclass
class EffectiveClickHouseSettings:
    engine: str
    snapshots: dict[str, _Snapshot] = field(default_factory=dict)

    def take_snapshot(self, name: str, connection: Any) -> None:
        try:
            rows = connection.execute(CHANGED_SETTINGS_QUERY)
            values = {str(row[0]): str(row[1]) for row in rows or [] if len(row) > 1}
        except Exception:
            self.snapshots[name] = _Snapshot(STATUS_NOT_READABLE, {})
            return
        self.snapshots[name] = _Snapshot(STATUS_CAPTURED, values)

    def discrepancies(self) -> list[dict[str, str]]:
        configured = self._readable(SNAPSHOT_AFTER_CONFIGURATION)
        run_start = self._readable(SNAPSHOT_RUN_START)
        if configured is None or run_start is None:
            return []
        found: list[dict[str, str]] = []
        for key in sorted(configured.keys() | run_start.keys()):
            before, after = configured.get(key), run_start.get(key)
            if before != after:
                entry = {"key": key, "kind": CHANGED_BEFORE_RUN, "snapshot": SNAPSHOT_RUN_START}
                entry["actual"] = redact_spark_conf_value(key, after) if after is not None else "<unset>"
                found.append(entry)
        return found

    def _readable(self, name: str) -> dict[str, str] | None:
        snapshot = self.snapshots.get(name)
        if snapshot is None or snapshot.status != STATUS_CAPTURED:
            return None
        return snapshot.values

    def payload(self) -> dict[str, Any] | None:
        if not self.snapshots:
            return None
        return {
            "version": EFFECTIVE_SESSION_CONFIG_VERSION,
            "engine": self.engine,
            "snapshots": {
                name: {
                    "status": snapshot.status,
                    "sources": [CHANGED_SETTINGS_SOURCE] if snapshot.status == STATUS_CAPTURED else [],
                    "values": redact_spark_conf_values(snapshot.values),
                }
                for name, snapshot in self.snapshots.items()
            },
            "discrepancies": self.discrepancies(),
        }

    def console_lines(self) -> list[str]:
        if not self.snapshots:
            return []
        lines = [
            f"⚠️  {self.engine} session settings are not readable at {name}; effective settings are unverified"
            for name, snapshot in sorted(self.snapshots.items())
            if snapshot.status != STATUS_CAPTURED
        ]
        lines.extend(
            f"⚠️  {self.engine} session setting {entry['key']}: {entry['kind']} (actual {entry['actual']})"
            for entry in self.discrepancies()
        )
        if not lines:
            run_start = self.snapshots.get(SNAPSHOT_RUN_START)
            count = len(run_start.values) if run_start is not None else 0
            lines.append(f"{self.engine} effective session settings recorded: {count} changed from defaults")
        return lines
