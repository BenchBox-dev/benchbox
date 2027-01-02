from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

from benchbox.core.results.query_plan_models import TABLELESS_OPERATORS
from benchbox.utils.dialect_utils import predicate_conjuncts

_ENGINES = ("duckdb", "postgres")
_DUCKDB_METRIC_KEYS = ("operator_cardinality", "cardinality", "operator_rows_scanned", "operator_timing", "timing")
_PG_SCAN_TYPES = frozenset(
    {"Seq Scan", "Index Scan", "Index Only Scan", "Bitmap Heap Scan", "Tid Scan", "Tid Range Scan", "Foreign Scan"}
)
_PG_PREDICATE_KEYS = (
    ("Filter", "filter"),
    ("Index Cond", "index_cond"),
    ("Recheck Cond", "recheck_cond"),
    ("Join Filter", "join_filter"),
    ("One-Time Filter", "one_time_filter"),
)
_QUOTED_RE = re.compile(r"('(?:[^']|'')*')|\s+")


def plan_evidence(engine: str, static: object, analyzed: object) -> dict[str, Any]:
    if engine not in _ENGINES:
        raise ValueError(f"unsupported engine {engine!r}; expected one of {_ENGINES}")
    walk = _duckdb_units if engine == "duckdb" else _postgres_units
    static_view = walk(static, analyzed=False)
    analyzed_view = walk(analyzed, analyzed=True)

    source = static_view
    if static_view["status"] in ("missing", "invalid") and analyzed_view["status"] not in ("missing", "invalid"):
        source = analyzed_view
    residuals = source["residuals"]
    predicates = list(dict.fromkeys(r["predicate"] for r in residuals))

    return {
        "engine": engine,
        "static_status": static_view["status"],
        "analyzed_status": analyzed_view["status"],
        "residual_source": "static" if source is static_view else "analyzed",
        "residuals": residuals,
        "residual_predicates": predicates,
        "static_elimination": _static_state(static_view),
        "runtime_avoidance": _runtime_state(analyzed_view),
        "scans": analyzed_view["scans"],
        "work": analyzed_view["work"],
    }


def compare_plan_evidence(reference: dict[str, Any], challenge: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    parts = []
    ref_pred = _predicate_index(reference)
    ch_pred = _predicate_index(challenge)
    usable = _residuals_usable(reference) and _residuals_usable(challenge)
    residual: dict[str, Any]

    if not usable:
        residual = {"status": "unknown"}
        parts.append("inconclusive: residual predicate evidence is missing or incomplete")
    else:
        matched = [key for key in ref_pred if key in ch_pred]
        extra = [ch_pred[key] for key in ch_pred if key not in ref_pred]
        total = len(ref_pred)
        residual = {"status": "compared", "matched": len(matched), "reference_total": total, "challenge_only": extra}
        if not ref_pred:
            parts.append("no residual baseline: reference plan shows no residual predicates to match")
        else:
            if len(matched) == total:
                verdict = "retained"
            elif matched:
                verdict = "partial"
            else:
                verdict = "not observed"
            text = f"{verdict}: {len(matched)}/{total} reference residual predicates present in challenge plan"
            if extra:
                text += f", {len(extra)} challenge-only"
            if verdict != "retained":
                text += "; absence from the plan is not proof of elimination"
            parts.append(text)

    parts.append(
        f"static_elimination reference={reference.get('static_elimination', 'unknown')} "
        f"challenge={challenge.get('static_elimination', 'unknown')}"
    )
    parts.append(
        f"runtime_avoidance reference={reference.get('runtime_avoidance', 'unknown')} "
        f"challenge={challenge.get('runtime_avoidance', 'unknown')}"
    )
    ref_work = (reference.get("work") or {}).get("rows_scanned")
    ch_work = (challenge.get("work") or {}).get("rows_scanned")
    if ref_work is not None and ch_work is not None:
        parts.append(f"rows_scanned reference={ref_work} challenge={ch_work}")
        if any(plan["work"].get("row_counts_approximate") for plan in (reference, challenge)):
            parts.append("approximate row counts from rounded per-loop averages")
    else:
        parts.append("rows_scanned unavailable for comparison")
    return "; ".join(parts), residual


def _residuals_usable(evidence: dict[str, Any]) -> bool:
    return evidence.get("static_status") == "complete" or (
        evidence.get("residual_source") == "analyzed" and evidence.get("analyzed_status") == "complete"
    )


def _predicate_index(evidence: dict[str, Any]) -> dict[str, str]:
    return {_normalize(p): p for p in evidence.get("residual_predicates") or ()}


def _normalize(predicate: str) -> str:
    text = _QUOTED_RE.sub(lambda m: m.group(1) or "", predicate.strip())
    while text.startswith("(") and text.endswith(")") and _balanced(text[1:-1]):
        text = text[1:-1]
    return text


def _balanced(text: str) -> bool:
    depth = 0
    quoted = False
    for ch in text:
        if ch == "'":
            quoted = not quoted
        elif not quoted:
            depth += ch == "("
            depth -= ch == ")"
            if depth < 0:
                return False
    return depth == 0


def _combine(states: list[str | None], hit: str, miss: str) -> str:
    if not states or None in states:
        return "unknown"
    if all(s == hit for s in states):
        return hit
    if all(s == miss for s in states):
        return miss
    return "partial"


def _static_state(view: dict[str, Any]) -> str:
    if view["status"] != "complete":
        return "unknown"
    empties, live = view["empties"], view["scans"]
    if empties and not live:
        return "eliminated"
    if empties:
        return "partial"
    if live and view["residuals"]:
        return "retained"
    return "unknown"


def _runtime_state(view: dict[str, Any]) -> str:
    if view["status"] != "complete":
        return "unknown"
    states = [s["state"] for s in view["scans"]] + ["avoided"] * view["empties"]
    return _combine(states, "executed", "avoided")


def _loads(raw: object) -> tuple[Any, str | None]:
    if raw is None:
        return None, "missing"
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        if not raw.strip():
            return None, "missing"
        try:
            return json.loads(raw), None
        except json.JSONDecodeError:
            return None, "invalid"
    if isinstance(raw, dict | list):
        return raw, None
    return None, "invalid"


def _empty_view(status: str) -> dict[str, Any]:
    return {
        "status": status,
        "residuals": [],
        "scans": [],
        "empties": 0,
        "work": dict.fromkeys(
            ("rows_scanned", "loops", "rows_removed", "buffers", "planning_time_ms", "execution_time_ms")
        ),
    }


def _number(value: object) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value


def _sum(values: list[float | int | None]) -> float | int | None:
    if not values or None in values:
        return None
    total = sum(value for value in values if value is not None)
    return round(total) if isinstance(total, float) and total.is_integer() else total


def _rows_scanned(totals: list[float | int | None], proven_tableless: bool) -> float | int | None:
    return 0 if not totals and proven_tableless else _sum(totals)


def _nodes(roots: list[Any], child_key: str) -> Iterator[dict[str, Any] | None]:
    stack: list[Any] = list(reversed(roots))
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            yield None
            continue
        yield node
        children = node.get(child_key, [])
        if not isinstance(children, list):
            yield None
        else:
            stack.extend(reversed(children))


def _duckdb_names(node: dict[str, Any]) -> list[str]:
    names = [node.get(k) for k in ("operator_type", "operator_name", "name", "type")]
    return [n.strip().upper() for n in names if isinstance(n, str) and n.strip()]


def _duckdb_scan(node: dict[str, Any], name: str, relation: str | None, analyzed: bool) -> dict[str, Any]:
    scanned = _number(node.get("operator_rows_scanned", node.get("rows_scanned")))
    groups = _number(node.get("row_groups_scanned"))
    scanned_bytes = _number(node.get("bytes_scanned"))
    if scanned is None and not node.get("children"):
        scanned = _number(node.get("cumulative_rows_scanned"))
    state = None
    if analyzed:
        if any(value is not None and value > 0 for value in (groups, scanned_bytes, scanned)):
            state = "executed"
        elif groups == 0 or node.get("operator_rows_scanned") == 0:
            state = "avoided"
    return {
        "node": name,
        "relation": relation,
        "state": state,
        "rows_scanned": scanned if analyzed else None,
        "bytes_scanned": scanned_bytes if analyzed else None,
        "row_groups_scanned": groups if analyzed else None,
        "loops": None,
        "rows_removed": None,
    }


def _duckdb_profile(data: Any, work: dict[str, Any]) -> Any:
    if not isinstance(data, dict) or "operator" not in data:
        return data
    for phase in ("planner", "optimizer", "physical_planner"):
        section = data.get(phase)
        duration = _number(section.get("total_time")) if isinstance(section, dict) else None
        if duration is not None:
            work[f"{phase}_ms"] = duration * 1000
    return data["operator"]


def _duckdb_units(raw: object, *, analyzed: bool) -> dict[str, Any]:
    data, problem = _loads(raw)
    if problem:
        return _empty_view(problem)
    view = _empty_view("complete")
    complete = True
    saw_metric = False
    every_leaf_tableless = True
    row_totals: list[float | int | None] = []
    if analyzed:
        data = _duckdb_profile(data, view["work"])

    for node in _nodes(data if isinstance(data, list) else [data], "children"):
        if node is None:
            complete = False
            continue
        names = _duckdb_names(node)
        if not names and node is data and analyzed and "latency" in node and node.get("children"):
            saw_metric = True
            continue
        if not names:
            complete = False
            continue
        if analyzed and any(k in node for k in (*_DUCKDB_METRIC_KEYS, "latency")):
            saw_metric = True
        if not node.get("children") and TABLELESS_OPERATORS.isdisjoint(names):
            every_leaf_tableless = False
        extra = node.get("extra_info")
        is_scan = any("SCAN" in n or n.startswith("READ_") for n in names)
        is_filter = "FILTER" in names
        if "EMPTY_RESULT" in names:
            view["empties"] += 1
            continue
        if not (is_scan or is_filter):
            continue
        if not isinstance(extra, dict):
            complete = False
            extra = {}
        name = names[-1]
        for key in ("Filters", "Expression") if is_scan else ("Expression",):
            for predicate in _lines(extra.get(key)):
                view["residuals"].append({"node": name, "kind": "filter", "predicate": predicate})
        if not is_scan:
            continue
        scan = _duckdb_scan(node, name, extra.get("Table"), analyzed)
        row_totals.append(scan["rows_scanned"])
        view["scans"].append(scan)

    if analyzed and not saw_metric:
        complete = False
    if not complete:
        view["status"] = "incomplete"
    if analyzed:
        view["work"]["rows_scanned"] = _rows_scanned(row_totals, complete and every_leaf_tableless)
    return view


def _lines(value: object) -> list[str]:
    if isinstance(value, str):
        return [line.strip() for line in value.splitlines() if line.strip()]
    if isinstance(value, list):
        return [v.strip() for v in value if isinstance(v, str) and v.strip()]
    return []


def _postgres_units(raw: object, *, analyzed: bool) -> dict[str, Any]:
    data, problem = _loads(raw)
    if problem:
        return _empty_view(problem)
    wrapper = data[0] if isinstance(data, list) and len(data) == 1 else data
    if not isinstance(wrapper, dict) or not isinstance(wrapper.get("Plan"), dict):
        return _empty_view("invalid")

    view = _empty_view("complete")
    complete = True
    every_leaf_tableless = True
    removed_totals: list[float | int | None] = []
    scanned_totals: list[float | int | None] = []
    loop_totals: list[float | int | None] = []

    for node in _nodes([wrapper["Plan"]], "Plans"):
        if node is None or not isinstance(node.get("Node Type"), str):
            complete = False
            continue
        node_type = node["Node Type"]
        loops = _number(node.get("Actual Loops"))
        if not node.get("Plans") and (node_type not in TABLELESS_OPERATORS or loops is None):
            every_leaf_tableless = False
        for key, kind in _PG_PREDICATE_KEYS:
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                predicates = predicate_conjuncts(value, "postgres")
                if predicates is None:
                    complete = False
                    predicates = [value.strip()]
                view["residuals"].extend(
                    {"node": node_type, "kind": kind, "predicate": predicate} for predicate in predicates
                )
        if (
            node_type == "Result"
            and str(node.get("One-Time Filter", "")).strip().lower() == "false"
            and not node.get("Plans")
        ):
            view["empties"] += 1
            continue
        if node_type not in _PG_SCAN_TYPES:
            continue

        state = rows = removed = None
        if analyzed and loops is None:
            complete = False
        if analyzed and loops is not None:
            if loops == 0:
                state, rows, removed = "avoided", 0, 0
            else:
                state = "executed"
                rows, removed = _postgres_scan_work(node, loops)
        view["scans"].append(
            {
                "node": node_type,
                "relation": node.get("Relation Name"),
                "state": state,
                "rows_scanned": rows,
                "loops": loops if analyzed else None,
                "rows_removed": removed,
            }
        )
        scanned_totals.append(rows)
        removed_totals.append(removed)
        loop_totals.append(loops if analyzed else None)

    if not complete:
        view["status"] = "incomplete"

    if analyzed and view["status"] == "complete":
        work = view["work"]
        work["rows_scanned"] = _rows_scanned(scanned_totals, every_leaf_tableless)
        work["rows_removed"] = _sum(removed_totals)
        work["loops"] = _sum(loop_totals)
        work["row_counts_approximate"] = any(loops is not None and loops > 1 for loops in loop_totals)
        work["buffers"] = _postgres_buffers(wrapper["Plan"])
        work["planning_time_ms"] = _number(wrapper.get("Planning Time"))
        work["execution_time_ms"] = _number(wrapper.get("Execution Time"))
    return view


def _postgres_scan_work(node: dict[str, Any], loops: float | int) -> tuple[float | int | None, float | int | None]:
    actual = _number(node.get("Actual Rows"))
    if actual is None:
        return None, None
    removed = 0
    for cond_key, removed_key in (
        ("Filter", "Rows Removed by Filter"),
        ("Recheck Cond", "Rows Removed by Index Recheck"),
    ):
        if cond_key in node:
            value = _number(node.get(removed_key))
            if value is None:
                return None, None
            removed += value
    return round((actual + removed) * loops), round(removed * loops)


def _postgres_buffers(plan: dict[str, Any]) -> dict[str, int | float] | None:
    buffers = {}
    for key, value in plan.items():
        number = _number(value)
        if key.endswith(" Blocks") and number is not None:
            buffers[key[: -len(" Blocks")].lower().replace(" ", "_")] = number
    return buffers or None
