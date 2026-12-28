#!/usr/bin/env python3

from __future__ import annotations

import argparse
import sys
import time

from benchbox.utils.path_utils import get_benchmark_runs_datagen_path

try:
    import cudf

    print(f"cuDF version: {cudf.__version__}")

    try:
        import cupy

        print(f"CuPy version: {cupy.__version__}")
        print(f"CUDA Device: {cupy.cuda.Device()}")
    except Exception as e:
        print(f"GPU info: {e}")
except ImportError:
    print("Error: cuDF not installed.")
    print()
    print("Install cuDF with:")
    print("  pip install cudf-cu12  # For CUDA 12.x")
    print("  pip install cudf-cu11  # For CUDA 11.x")
    print()
    print("Requirements:")
    print("  - NVIDIA GPU with CUDA support")
    print("  - NVIDIA CUDA Toolkit installed")
    print("  - cuDF version matching your CUDA version")
    sys.exit(1)


def check_gpu_memory() -> dict[str, float]:
    try:
        import cupy

        mempool = cupy.get_default_memory_pool()
        pinned_mempool = cupy.get_default_pinned_memory_pool()

        device = cupy.cuda.Device()
        free_mem, total_mem = device.mem_info

        return {
            "free_gb": free_mem / (1024**3),
            "total_gb": total_mem / (1024**3),
            "used_pool_gb": mempool.used_bytes() / (1024**3),
            "pinned_pool_gb": pinned_mempool.n_free_blocks(),
        }
    except Exception:
        return {"free_gb": 0, "total_gb": 0}


def estimate_memory_requirement(scale_factor: float) -> float:
    return scale_factor * 0.5


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run SSB on cuDF (GPU)")
    parser.add_argument("--scale", type=float, default=0.01, help="Scale factor")
    parser.add_argument("--device", type=int, default=0, help="CUDA device ID")
    parser.add_argument("--spill", action="store_true", help="Enable GPU->CPU memory spilling")
    args = parser.parse_args(argv)

    scale_factor = args.scale
    device_id = args.device

    print("=" * 70)
    print("cuDF GPU DataFrame SSB Benchmark")
    print("=" * 70)

    print("\nGPU Status:")
    mem_info = check_gpu_memory()
    if mem_info["total_gb"] > 0:
        print(f"  Total GPU Memory: {mem_info['total_gb']:.1f} GB")
        print(f"  Free GPU Memory: {mem_info['free_gb']:.1f} GB")

        required = estimate_memory_requirement(scale_factor)
        print(f"\nMemory Requirement for SF={scale_factor}:")
        print(f"  Estimated: {required:.2f} GB")

        if required > mem_info["free_gb"]:
            print("  WARNING: May need more GPU memory! Consider:")
            print("    - Using smaller scale factor")
            print("    - Enabling spill_to_host with --spill flag")
            print("    - Closing other GPU applications")
    else:
        print("  Could not query GPU memory")

    data_dir = get_benchmark_runs_datagen_path("ssb", scale_factor)
    if not data_dir.exists():
        print(f"\nWarning: Data directory not found: {data_dir}")
        print("Generate data first with:")
        print(
            f"  benchbox run --platform duckdb --benchmark ssb --scale {scale_factor} --phases generate --table-format parquet"
        )
        print("\nSkipping query execution.")
        return 0

    print("\nLoading BenchBox DataFrame components...")
    from benchbox.platforms.dataframe.cudf_df import CuDFDataFrameAdapter

    print(f"\nCreating cuDF adapter (device={device_id}, spill={args.spill})...")
    adapter = CuDFDataFrameAdapter(
        device_id=device_id,
        spill_to_host=args.spill,
        verbose=True,
    )

    ctx = adapter.create_context()

    from benchbox.core.ssb.schema import TABLES

    print("\nLoading tables to GPU memory...")
    load_start = time.time()
    for table in TABLES:
        paths = sorted(data_dir.rglob(f"{table}*.parquet"))
        if not paths:
            print(f"No Parquet files for {table} under {data_dir}")
            return 1
        start = time.time()
        row_count = adapter.load_table(ctx, table, paths)
        print(f"  {table}: {row_count:,} rows loaded in {time.time() - start:.2f}s")

    total_load_time = time.time() - load_start
    print(f"\nTotal load time: {total_load_time:.2f}s")

    mem_after = check_gpu_memory()
    if mem_after["total_gb"] > 0:
        used = mem_after["total_gb"] - mem_after["free_gb"]
        print(f"GPU memory used: {used:.2f} GB / {mem_after['total_gb']:.1f} GB")

    print("\n" + "-" * 70)
    print("Executing Sample Queries")
    print("-" * 70)

    from benchbox.core.ssb.dataframe_queries import get_ssb_query

    sample_queries = ["Q1.1", "Q2.1"]

    for qid in sample_queries:
        query = get_ssb_query(qid)
        if query is None:
            print(f"\nQuery {qid} not found")
            continue

        print(f"\n{qid}: {query.query_name}")
        print(f"  Description: {query.description}")

        try:
            start = time.time()
            result = query.execute(ctx, "pandas")
            exec_time = time.time() - start

            print(f"  Execution time: {exec_time:.4f}s (GPU)")
            print(f"  Result shape: {result.shape}")
            print("  First 3 rows:")

            display_df = result.head(3).to_pandas() if hasattr(result, "to_pandas") else result.head(3)
            print(display_df)

        except Exception as e:
            print(f"  Error: {e}")

    print("\n" + "-" * 70)
    print("Cleanup")
    print("-" * 70)

    try:
        import cupy

        mempool = cupy.get_default_memory_pool()
        pinned_mempool = cupy.get_default_pinned_memory_pool()

        mempool.free_all_blocks()
        pinned_mempool.free_all_blocks()
        print("GPU memory pools cleared")
    except Exception:
        pass

    print("\n" + "=" * 70)
    print("cuDF GPU Benchmark Complete!")
    print("=" * 70)

    print("\nNext steps:")
    print("  - Try larger scale factors: --scale 1.0")
    print("  - Enable memory spilling: --spill")
    print("  - Compare with CPU: benchbox run --platform polars-df --benchmark ssb")
    print("  - Run full benchmark: benchbox run --platform cudf-df --benchmark ssb")

    return 0


if __name__ == "__main__":
    sys.exit(main())
