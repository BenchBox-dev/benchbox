from __future__ import annotations

import argparse
import logging
import time

from benchbox.core.flightdata import downloader, zip_cache
from benchbox.utils.printing import emit

PREFETCH_ROUNDS = 8
PREFETCH_ROUND_PAUSE_S = 90.0
PREFETCH_BUDGET_S = 2700.0

_sleep = time.sleep
logger = logging.getLogger(__name__)


def _missing_archives() -> list[str]:
    if zip_cache.cache_directory() is None:
        raise RuntimeError(f"{zip_cache.BTS_ZIP_CACHE_ENV} must name the archive directory")
    return [url for url, digest in downloader.PINNED_SOURCE_SHA256.items() if not zip_cache.has_verified(digest)]


def prefetch_pinned_zips(
    *, rounds: int = PREFETCH_ROUNDS, pause_s: float = PREFETCH_ROUND_PAUSE_S, budget_s: float = PREFETCH_BUDGET_S
) -> list[str]:
    deadline = downloader._monotonic() + budget_s
    pending = _missing_archives()
    for round_number in range(1, rounds + 1):
        still_missing = []
        for position, url in enumerate(pending):
            if downloader._monotonic() >= deadline:
                still_missing.extend(pending[position:])
                break
            try:
                downloader.fetch_bts_zip(url, deadline)
            except downloader.ChecksumMismatchError:
                raise
            except downloader.FetchDeadlineExceeded:
                still_missing.extend(pending[position:])
                break
            except Exception as exc:
                logger.warning("BTS prefetch of %s failed: %s", url, exc)
                still_missing.append(url)
        pending = still_missing
        if not pending or round_number == rounds or downloader._monotonic() >= deadline:
            break
        _sleep(pause_s)
    return pending


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify-only", action="store_true", help="Check cached archives without downloading any.")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    missing = _missing_archives() if args.verify_only else prefetch_pinned_zips()
    if missing:
        emit(f"{len(missing)} pinned BTS archive(s) missing or invalid:", stderr=True)
        for url in missing:
            emit(f"  {url}", stderr=True)
        return 1
    emit(f"all {len(downloader.PINNED_SOURCE_SHA256)} pinned BTS archives are cached")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
