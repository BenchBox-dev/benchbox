from __future__ import annotations

import argparse
from pathlib import Path

from benchbox.core.analysis.sampling import analyze_sampling, plan_work
from benchbox.core.results.loader import load_result_file


def fmt(value: float | None, spec: str = ".3f") -> str:
    return "n/a" if value is None else format(value, spec)


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare sampling methods within one saved result bundle")
    parser.add_argument("result", type=Path)
    args = parser.parse_args()
    result, bundle = load_result_file(args.result)
    analysis = analyze_sampling(bundle)
    plans = plan_work(result.query_results)
    print(f"Full-scan rows: {analysis.baseline_rows if analysis.baseline_rows is not None else 'n/a'}")
    for note in analysis.notes:
        print(f"note: {note}")
    for qid, m in analysis.methods.items():
        print(
            f"{qid}: n={m.observations} empty={m.empty_draws} nonempty={m.observations - m.empty_draws} "
            f"failed={m.failed} rejected={m.rejected} median_rows={fmt(m.median_rows, '.1f')} "
            f"fraction={fmt(m.actual_fraction, '.4f')} (nominal {fmt(m.nominal_fraction, '.2f')}) "
            f"fraction_cv={fmt(m.fraction_cv)} median_abs_price_err={fmt(m.absolute_relative_price_error, '.2%')} "
            f"flag_dist={fmt(m.flag_distance)} median_ms={fmt(m.median_ms, '.1f')} timing_cv={fmt(m.timing_cv)} "
            f"speedup={fmt(m.speedup, '.2f')}"
        )
        for name, value in m.resources.items():
            print(f"  {name}: median {value:,.0f}, {fmt(m.resource_ratios.get(name))}x of full scan")
        if qid in plans:
            print(
                f"  captured plan: {plans[qid].operator or 'no limit or top-N'}, rows read {fmt(plans[qid].rows_read, ',')}"
            )
        if m.notes:
            print(f"  notes: {', '.join(m.notes)}")


if __name__ == "__main__":
    main()
