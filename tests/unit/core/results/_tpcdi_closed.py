from __future__ import annotations

from typing import Any

from benchbox.core.results import corpus_rule, subscale_policy
from benchbox.validation import bundle

CLOSED_STATUS = "document_only"


def pin_tpcdi_closed(monkeypatch: Any) -> dict[str, Any]:
    data = dict(corpus_rule.load_data())
    data["support_status"] = {**data["support_status"], "tpcdi": CLOSED_STATUS}
    for module in (corpus_rule, bundle._corpus_rule, subscale_policy._corpus_rule):
        monkeypatch.setattr(module, "load_data", lambda *_args, **_kwargs: data)
    return data
