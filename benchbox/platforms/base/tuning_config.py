from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from benchbox.core.exceptions import FileLayoutMismatchError, ReuseRefusedError, UnprovenTuningError
from benchbox.core.loaded_tables import is_data_loading_skipped

if TYPE_CHECKING:
    from benchbox.core.tuning.interface import UnifiedTuningConfiguration


def apply_standard_unified_tuning(adapter: Any, unified_config: UnifiedTuningConfiguration, connection: Any) -> None:
    if not unified_config:
        return

    from benchbox.core.tuning.applied_ledger import PHASE_DDL, recording_connection

    recording = recording_connection(
        connection,
        getattr(adapter, "_applied_tuning_ledger", None),
        PHASE_DDL,
        execute_verbs=getattr(adapter, "ledger_execute_verbs", ()),
    )

    adapter.apply_constraint_configuration(unified_config.primary_keys, unified_config.foreign_keys, recording)
    if unified_config.platform_optimizations:
        adapter.apply_platform_optimizations(unified_config.platform_optimizations, recording)
    for _table_name, table_tuning in unified_config.table_tunings.items():
        adapter.apply_table_tunings(table_tuning, recording)


class TuningConfigMixin:
    platform_name: str
    canonical_platform_type: str
    logger: logging.Logger
    tuning_enabled: bool
    _tuning_marker_save_failed: bool

    def apply_unified_tuning(self, unified_config: UnifiedTuningConfiguration, connection: Any) -> None:
        if unified_config:
            self.log_verbose(f"Unified tuning not implemented for {self.platform_name} - using base class no-op")
        else:
            self.log_very_verbose("No unified tuning configuration provided")
        return None

    def get_effective_tuning_configuration(self) -> UnifiedTuningConfiguration | None:
        return getattr(self, "unified_tuning_configuration", None)

    def validate_tuning_configuration_for_platform(self) -> list[str]:
        effective_config = self.get_effective_tuning_configuration()
        if not effective_config:
            return []

        return effective_config.validate_for_platform(self.canonical_platform_type)

    def validate_tuning_configuration(self, unified_config: UnifiedTuningConfiguration) -> list[str]:
        if not unified_config:
            return []

        return unified_config.validate_for_platform(self.canonical_platform_type)

    has_tuning_metadata_store = True

    def _validate_database_tunings(self, **connection_config):
        try:
            from benchbox.core.tuning.metadata import (
                MetadataValidationResult,
                TuningMetadataManager,
            )

            unsupported = self.tuning_metadata_unsupported_reason()
            if unsupported is not None:
                result = MetadataValidationResult()
                unknown = f"{unsupported} BenchBox cannot tell whether this database was tuned"
                external = getattr(self, "table_mode", "native") == "external"
                if external or (self.tuning_enabled and self.get_effective_tuning_configuration()):
                    result.add_error(f"{unknown}, so a tuned or external run cannot reuse it.")
                else:
                    result.add_warning(f"{unknown}.")
                self._drift_validation_result = result
                return result

            self._validating_database = True
            temp_connection = None
            if hasattr(self, "_create_direct_connection"):
                temp_connection = self._create_direct_connection(**connection_config)
            else:
                temp_connection = self.create_connection(**connection_config)

            try:
                metadata_manager = TuningMetadataManager(
                    self, connection_config=connection_config, connection=temp_connection
                )

                effective_config = self.get_effective_tuning_configuration()
                if effective_config and self.tuning_enabled:
                    result = metadata_manager.validate_unified_tunings(effective_config)
                    external = getattr(self, "table_mode", "native") == "external"
                    if result.is_valid and result.completion_unproven and not external:
                        raise UnprovenTuningError(
                            "Refusing to reuse the existing database: benchbox 0.6.0 recorded its tuning before "
                            "loading, so nothing shows that the requested table sorting, clustering, partitioning "
                            "or distribution finished. It was left unchanged. " + self._reload_remedy()
                        )
                else:
                    existing_tunings = metadata_manager.load_unified_tunings()
                    result = MetadataValidationResult()
                    if metadata_manager.last_load_error:
                        result.add_error(f"Failed to load tuning metadata: {metadata_manager.last_load_error}")
                        if not metadata_manager.last_load_records_invalid:
                            result.check_error = metadata_manager.last_load_error
                    if (
                        existing_tunings is not None or self._has_tuned_run_marker(metadata_manager)
                    ) and metadata_manager.tuned_records_apply_to_this_benchmark():
                        result.add_warning("Database contains tuning metadata but no tunings expected")
                        if not self.tuning_enabled:
                            result.add_error(
                                "Refusing to reuse a tuned database for a notuning run; recreate the database first"
                            )
                if not self.has_tuning_metadata_store:
                    result.check_error = None
                self._drift_validation_result = result
                return result

            finally:
                self.close_connection(temp_connection)
                self._validating_database = False

        except ReuseRefusedError:
            raise
        except Exception as e:
            from benchbox.core.tuning.metadata import MetadataValidationResult

            self._validating_database = False
            result = MetadataValidationResult()
            result.add_error(f"Failed to validate database tunings: {e}")
            if self.has_tuning_metadata_store:
                result.check_error = str(e) or type(e).__name__
            self._drift_validation_result = result
            return result

    def tuning_metadata_unsupported_reason(self) -> str | None:
        from benchbox.core.tuning.metadata import metadata_store_unsupported_reason

        return metadata_store_unsupported_reason(getattr(self, "canonical_platform_type", None) or self.platform_name)

    def _note_tuning_metadata_unsupported(self) -> bool:
        reason = self.tuning_metadata_unsupported_reason()
        if reason is None:
            return False
        ledger = getattr(self, "_applied_tuning_ledger", None)
        if ledger is not None and not ledger.metadata_store_unsupported:
            ledger.metadata_store_unsupported = True
            self.logger.warning(
                "%s This run proceeds without a tuned-run marker, and later tuned runs cannot reuse its database.",
                reason,
            )
        return True

    def _has_tuned_run_marker(self, metadata_manager: Any) -> bool:
        probe = getattr(metadata_manager, "has_tuned_run_marker", None)
        if not self.has_tuning_metadata_store or not callable(probe):
            return False
        return bool(probe())

    def ensure_tuned_run_marker(self, connection: Any) -> bool:
        effective_config = self.get_effective_tuning_configuration()
        if not self.tuning_enabled or not effective_config:
            return True
        if self._note_tuning_metadata_unsupported():
            return True

        try:
            from benchbox.core.tuning.metadata import TuningMetadataManager

            metadata_manager = TuningMetadataManager(self, connection=connection)
            marked = metadata_manager.write_tuned_run_marker()
            self._pending_tuning_generation = metadata_manager.pending_generation if marked else None
            return bool(marked)

        except Exception as e:
            self.logger.error(f"Failed to write tuned-run marker: {e}")
            return False

    def save_tuning_metadata(self, connection: Any) -> bool:
        self._tuning_marker_save_failed = False
        effective_config = self.get_effective_tuning_configuration()
        if not self.tuning_enabled or not effective_config:
            return True
        if self._note_tuning_metadata_unsupported():
            return False

        try:
            from benchbox.core.tuning.metadata import TuningMetadataManager

            metadata_manager = TuningMetadataManager(self, connection=connection)
            metadata_manager.pending_generation = vars(self).pop("_pending_tuning_generation", None)
            saved = metadata_manager.save_unified_tunings(effective_config)
            self._tuning_marker_save_failed = bool(metadata_manager.marker_save_failed)
            if metadata_manager.marker_save_failed:
                from benchbox.core.tuning.metadata import MetadataValidationResult

                marker_result = MetadataValidationResult()
                marker_result.add_warning("Tuning metadata is incomplete; the database cannot be reused")
                self._drift_validation_result = marker_result
            return saved

        except Exception as e:
            self.logger.error(f"Failed to save tuning metadata: {e}")
            return False

    def _loads_layout_files(self) -> bool:
        if (
            self.load_file_layout is None
            or self.dry_run
            or getattr(self, "dry_run_mode", False)
            or self.table_mode == "external"
        ):
            return False
        benchmark = self._current_benchmark()
        return not is_data_loading_skipped(benchmark) and self._benchmark_schema_loader(benchmark) is None

    def _can_store_load_layout(self) -> bool:
        return self.stores_load_layout and self.tuning_metadata_unsupported_reason() is None

    def record_loaded_file_layout(self, connection: Any) -> None:
        if not self._loads_layout_files() or not self._can_store_load_layout():
            return
        from benchbox.core.tuning.metadata import TuningMetadataManager

        try:
            saved = TuningMetadataManager(self, connection=connection).write_load_layout(self.load_file_layout)
            self._commit_if_supported(connection)
        except Exception as exc:
            saved = False
            self.logger.debug(f"Could not write the loaded file layout: {exc}")
        if not saved:
            self.logger.warning(
                "Could not record the file layout loaded into this database; a later run cannot verify it"
            )

    def require_loaded_file_layout(self, connection: Any, *, allow_unrecorded: bool = False) -> None:
        if not (self.load_layout_checked or self.load_format_defaulted) or not self._loads_layout_files():
            return
        from benchbox.core.tuning.metadata import TuningMetadataManager

        unrecorded = {TuningMetadataManager.UNRECORDED_LOAD_LAYOUT}
        recorded = unrecorded
        if self._can_store_load_layout():
            recorded = TuningMetadataManager(self, connection=connection).loaded_layouts()
        self.loaded_layout_confirmed = recorded == {self.load_file_layout}
        if self.loaded_layout_confirmed or (
            recorded == unrecorded and (allow_unrecorded or not self.load_layout_requested)
        ):
            return
        if not self.load_layout_checked:
            self.logger.warning(
                "Reusing a database that was loaded from different files than this run's default Parquet data. "
                "The result will not record an input format. " + self._reload_remedy()
            )
            return
        raise FileLayoutMismatchError(
            "Refusing to reuse the existing database: it was not recorded as loaded with the current file layout "
            "(file count, sorting, partitioning, table format or compression). It was left unchanged. "
            + self._reload_remedy()
        )

    def _reload_remedy(self) -> str:
        if getattr(self, "skip_database_management", False):
            return "BenchBox does not drop managed databases; reset the benchmark tables yourself and re-run."
        if self.manual_drop_hint:
            return f"Remove this database yourself and re-run. {self.manual_drop_hint}."
        return (
            "Reload it explicitly with --platform-option force_recreate=true (keeps the generated files), "
            "or --force datagen to regenerate them first."
        )

    def record_refresh_applied(self, connection: Any) -> None:
        if self.tuning_metadata_unsupported_reason() is not None:
            return
        from benchbox.core.tuning.metadata import TuningMetadataManager

        if not TuningMetadataManager(self, connection=connection).write_refresh_marker():
            raise RuntimeError(
                "Could not record that refresh functions or data maintenance modified this database; "
                "refusing to run them because a later run could not tell the data had changed"
            )
        self._commit_if_supported(connection)
