from __future__ import annotations

import hashlib
import io
import urllib.error
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from benchbox.core.flightdata import downloader as dl, prefetch, zip_cache

pytestmark = [pytest.mark.unit, pytest.mark.fast]

URL = "https://example.test/pinned.zip"
DATA = b"pinned-zip-bytes"
DIGEST = hashlib.sha256(DATA).hexdigest()


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def cache(tmp_path, monkeypatch):
    directory = tmp_path / "zips"
    monkeypatch.setenv(zip_cache.BTS_ZIP_CACHE_ENV, str(directory))
    monkeypatch.setitem(dl.PINNED_SOURCE_SHA256, URL, DIGEST)
    monkeypatch.setattr(dl, "_sleep", lambda _s: None)
    return directory


def _network(monkeypatch, outcomes):
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req.full_url)
        outcome = outcomes[min(len(calls), len(outcomes)) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return _Response(outcome)

    monkeypatch.setattr(dl.tls, "urlopen", fake_urlopen)
    return calls


def test_a_cached_archive_is_served_without_touching_the_network(cache, monkeypatch):
    cache.mkdir()
    (cache / f"{DIGEST}.zip").write_bytes(DATA)
    calls = _network(monkeypatch, [urllib.error.URLError("BTS is down")])

    assert dl.fetch_bts_zip(URL) == DATA
    assert calls == []


def test_a_fetched_archive_is_cached_for_the_next_run(cache, monkeypatch):
    calls = _network(monkeypatch, [DATA])

    assert dl.fetch_bts_zip(URL) == DATA
    assert (cache / f"{DIGEST}.zip").read_bytes() == DATA
    assert dl.fetch_bts_zip(URL) == DATA
    assert len(calls) == 1


def test_a_corrupt_cache_entry_is_discarded_and_refetched(cache, monkeypatch):
    cache.mkdir()
    (cache / f"{DIGEST}.zip").write_bytes(b"truncated")
    calls = _network(monkeypatch, [DATA])

    assert dl.fetch_bts_zip(URL) == DATA
    assert len(calls) == 1
    assert (cache / f"{DIGEST}.zip").read_bytes() == DATA


@pytest.mark.parametrize("absent", [False, True], ids=["closed", "absent"])
def test_unavailable_timing_stream_preserves_fetched_bytes_and_checksum_errors(cache, monkeypatch, absent):
    closed = io.StringIO()
    closed.close()
    stream = Mock(wraps=closed)
    monkeypatch.setattr(dl, "sys", SimpleNamespace(__stderr__=None if absent else stream, stderr=None))
    monkeypatch.setenv("BENCHBOX_BTS_TIMING", "1")
    _network(monkeypatch, [b"republished", DATA])
    source = dl.FlightDataDownloader(scale_factor=0.1, output_dir=cache)
    with pytest.raises(dl.ChecksumMismatchError):
        source._fetch_bts_zip(URL)
    assert source._fetch_bts_zip(URL) == DATA
    assert stream.write.call_count == (0 if absent else 2)


def test_a_republished_archive_is_refused_and_never_cached(cache, monkeypatch):
    _network(monkeypatch, [b"republished"])

    with pytest.raises(dl.ChecksumMismatchError):
        dl.fetch_bts_zip(URL)
    assert not cache.exists() or not list(cache.glob("*"))


def test_an_unpinned_url_is_never_cached(cache, monkeypatch):
    _network(monkeypatch, [DATA])

    assert dl.fetch_bts_zip("https://example.test/other.zip") == DATA
    assert not cache.exists() or not list(cache.glob("*"))


def test_the_downloader_without_a_cache_directory_still_fetches(tmp_path, monkeypatch):
    monkeypatch.delenv(zip_cache.BTS_ZIP_CACHE_ENV, raising=False)
    monkeypatch.setitem(dl.PINNED_SOURCE_SHA256, URL, DIGEST)
    calls = _network(monkeypatch, [DATA])

    assert dl.FlightDataDownloader(scale_factor=0.1, output_dir=tmp_path)._fetch_bts_zip(URL) == DATA
    assert len(calls) == 1


@pytest.mark.parametrize("contents", [None, b"corrupt", DATA])
def test_zero_prefetch_rounds_check_archive_integrity_without_fetching(cache, monkeypatch, contents):
    monkeypatch.setattr(dl, "PINNED_SOURCE_SHA256", {URL: DIGEST})
    calls = _network(monkeypatch, [DATA])
    if contents is not None:
        cache.mkdir()
        (cache / f"{DIGEST}.zip").write_bytes(contents)

    assert prefetch.prefetch_pinned_zips(rounds=0) == ([] if contents == DATA else [URL])
    assert not calls


def test_prefetch_fills_only_the_missing_archives_and_retries_a_down_server(cache, monkeypatch):
    other = b"second"
    other_url = "https://example.test/second.zip"
    monkeypatch.setattr(dl, "PINNED_SOURCE_SHA256", {URL: DIGEST, other_url: hashlib.sha256(other).hexdigest()})
    cache.mkdir()
    (cache / f"{DIGEST}.zip").write_bytes(DATA)
    down = urllib.error.URLError("RemoteDisconnected")
    calls = _network(monkeypatch, [down] * dl.BTS_FETCH_ATTEMPTS + [other])
    monkeypatch.setattr(prefetch, "_sleep", lambda _s: None)

    assert prefetch.prefetch_pinned_zips(rounds=3, pause_s=0) == []
    assert calls == [other_url] * (dl.BTS_FETCH_ATTEMPTS + 1)
    assert zip_cache.has_verified(hashlib.sha256(other).hexdigest())


def test_prefetch_reports_what_it_could_not_fetch_after_its_rounds(cache, monkeypatch):
    monkeypatch.setattr(dl, "PINNED_SOURCE_SHA256", {URL: DIGEST})
    _network(monkeypatch, [urllib.error.URLError("down")])
    monkeypatch.setattr(prefetch, "_sleep", lambda _s: None)

    assert prefetch.prefetch_pinned_zips(rounds=2, pause_s=0) == [URL]


def test_prefetch_refuses_to_run_without_a_cache_directory(monkeypatch):
    monkeypatch.delenv(zip_cache.BTS_ZIP_CACHE_ENV, raising=False)

    with pytest.raises(RuntimeError, match=zip_cache.BTS_ZIP_CACHE_ENV):
        prefetch.prefetch_pinned_zips()


def test_prefetch_stops_starting_fetches_once_its_time_budget_is_spent(cache, monkeypatch):
    other_url = "https://example.test/second.zip"
    monkeypatch.setattr(dl, "PINNED_SOURCE_SHA256", {URL: DIGEST, other_url: "0" * 64})
    clock = [0.0]
    monkeypatch.setattr(dl, "_monotonic", lambda: clock[0])
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req.full_url)

        class _Slow(_Response):
            def __exit__(self, *exc):
                clock[0] += 100.0
                return False

        return _Slow(DATA)

    monkeypatch.setattr(dl.tls, "urlopen", fake_urlopen)

    assert prefetch.prefetch_pinned_zips(rounds=5, pause_s=0, budget_s=50) == [other_url]
    assert calls == [URL]


def test_a_fetch_that_trickles_past_its_deadline_is_cut_off_and_not_retried(cache, monkeypatch):
    class _Trickle(_Response):
        def read(self, size=-1):
            clock[0] += 40.0
            return b"x"

    clock = [0.0]
    monkeypatch.setattr(dl, "_monotonic", lambda: clock[0])
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req.full_url)
        return _Trickle(b"")

    monkeypatch.setattr(dl.tls, "urlopen", fake_urlopen)

    with pytest.raises(dl.FetchDeadlineExceeded):
        dl.fetch_bts_zip(URL, deadline=100.0)
    assert len(calls) == 1
    assert not cache.exists() or not list(cache.glob("*"))


def test_prefetch_returns_the_unfetched_urls_when_a_download_overruns_the_budget(cache, monkeypatch):
    monkeypatch.setattr(dl, "PINNED_SOURCE_SHA256", {URL: DIGEST})

    def overrun(url, deadline=None):
        raise dl.FetchDeadlineExceeded("fetch deadline reached")

    monkeypatch.setattr(dl, "fetch_bts_zip", overrun)

    assert prefetch.prefetch_pinned_zips(rounds=3, pause_s=0, budget_s=50) == [URL]
