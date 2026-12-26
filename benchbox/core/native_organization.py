from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any

from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV

if TYPE_CHECKING:
    from benchbox.core.data_organization.config import DataOrganizationConfig


def pop_data_organization_config(
    kwargs: dict[str, Any], logger_name: str, **defaults: Any
) -> DataOrganizationConfig | None:
    config = kwargs.pop("data_organization", None)
    raw_config = os.getenv(DATA_ORGANIZATION_ENV) if config is None else None
    if config is None and not raw_config:
        return None
    from benchbox.core.data_organization.config import DataOrganizationConfig

    source = DATA_ORGANIZATION_ENV if raw_config else "data_organization"
    try:
        if not isinstance(config, DataOrganizationConfig):
            config = DataOrganizationConfig.from_dict(
                {**defaults, **(json.loads(raw_config) if raw_config else config)}
            )
        if config.output_format == "text" and defaults.get("output_format") != "text":
            raise ValueError("output_format='text' applies to the tpcdi source files only")
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"{logger_name}: invalid {source}: {exc}") from exc
    return config


class NativeOrganizationMixin:
    native_library_nullability = False
    _data_organization_config: DataOrganizationConfig | None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._data_organization_config = pop_data_organization_config(kwargs, type(self).__module__)
        super().__init__(*args, **kwargs)

    def refuse_legacy_organization(self) -> None:
        if (
            not getattr(self, "uses_native_datagen", False)
            and getattr(self, "_data_organization_config", None) is not None
        ):
            from benchbox.utils.datagen_backend import DatagenBackendError

            raise DatagenBackendError(
                "Data organization requires the native datagen backend (--datagen-backend native); "
                "legacy generators do not support organized output."
            )
