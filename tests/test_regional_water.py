"""TDD for the regional Weather & Water fetch adapters (PS-TOPICS-02).

The network calls themselves are exercised only at build time (and inspected by
the owner). Here we pin the pure pieces: county-scoped request URLs and the
response parsers that turn multi-station USGS / SNOTEL payloads into tidy,
county-tagged frames. A county with no station (e.g. Island/Kitsap for rivers)
must parse to an empty frame, not raise — absence is a real, expected state.
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

import build_warehouse as bw
import city_config as cfg


# --------------------------------------------------------------------------- #
# USGS Water Data OGC API — county-scoped daily streamflow                     #
# --------------------------------------------------------------------------- #
# Legacy NWIS dv (countyCd=...) stopped answering on 2026-11-28. Gage discovery
# now reads combined-metadata (state_code + county_code), then one daily call per
# gage, as gregan does for its single gage.
def test_usgs_county_series_url():
    url = bw.usgs_county_series_url("53033", "00060")
    assert url.startswith(
        "https://api.waterdata.usgs.gov/ogcapi/v0/collections/combined-metadata/items?f=json"
    )
    assert "state_code=53" in url
    assert "county_code=033" in url
    # USGS gages only: a cooperator id can't be fetched as USGS-<id>.
    assert "agency_code=USGS" in url
    # No site-type filter: NWIS countyCd had none, so tidal streams (ST-TS) and
    # canals stay in, as before.
    assert "site_type_code" not in url
    assert "parameter_code=00060" in url
    # Pin the daily mean; a gage publishing max/min too would otherwise mix stats.
    assert "statistic_id=00003" in url


def _series(site, name, end, lon=-122.2, lat=47.4, stat="00003"):
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [lon, lat]},
        "properties": {
            "monitoring_location_id": f"USGS-{site}",
            "monitoring_location_name": name,
            "statistic_id": stat,
            "end": end,
        },
    }


def test_parse_usgs_series_keeps_active_daily_gages():
    feats = [
        _series("12119000", "CEDAR RIVER AT RENTON, WA", "2026-12-01T00:00:00+00:00",
                lon=-122.2015, lat=47.4826),
        # Same gage listed twice (another time series): one row.
        _series("12119000", "CEDAR RIVER AT RENTON, WA", "2026-11-30T00:00:00+00:00"),
        # Retired gage (last value 2018) is not "active".
        _series("12100000", "OLD GAGE, WA", "2018-09-30T00:00:00+00:00"),
        # A non-daily-mean statistic is ignored.
        _series("12113000", "GREEN RIVER NEAR AUBURN, WA", "2026-12-01", stat="00001"),
        # No end date: activity can't be confirmed.
        _series("12112600", "SOOS CREEK, WA", None),
    ]
    df = bw.parse_usgs_series(feats, active_since=date(2025, 12, 1))
    assert list(df["site_no"]) == ["12119000"]
    row = df.iloc[0]
    assert row["station_name"] == "CEDAR RIVER AT RENTON, WA"
    assert (row["lat"], row["lon"]) == (47.4826, -122.2015)


def test_parse_usgs_series_empty_county_is_empty_frame():
    # Island/Kitsap: no gages -> empty frame with the gage columns, no raise.
    df = bw.parse_usgs_series([], active_since=date(2025, 12, 1))
    assert df.empty
    assert list(df.columns) == ["site_no", "station_name", "lat", "lon"]


def _page(features, next_url=None):
    links = [{"rel": "next", "href": next_url}] if next_url else []
    return {"features": features, "links": links}


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise bw.requests.HTTPError(f"{self.status_code}", response=self)

    def json(self):
        return self._payload


def _serve(monkeypatch, pages: dict):
    calls: list[str] = []

    def fake_get(url, **_kw):
        calls.append(url)
        return _Resp(pages[url])

    monkeypatch.setattr(bw.requests, "get", fake_get)
    return calls


def test_fetch_usgs_pages_follows_next_links(monkeypatch):
    calls = _serve(monkeypatch, {"a": _page([{"n": 1}], "b"), "b": _page([{"n": 2}])})
    assert bw.fetch_usgs_pages("a") == [{"n": 1}, {"n": 2}]
    assert calls == ["a", "b"]


def test_fetch_usgs_pages_retries_rate_limit_and_server_errors(monkeypatch):
    replies = [_Resp({}, 429), _Resp({}, 503), _Resp(_page([{"n": 1}]))]
    sleeps: list[float] = []
    monkeypatch.setattr(bw.requests, "get", lambda url, **_kw: replies.pop(0))
    monkeypatch.setattr(bw.time, "sleep", sleeps.append)
    assert bw.fetch_usgs_pages("a") == [{"n": 1}]
    assert len(sleeps) == 2


def test_fetch_usgs_pages_gives_up_after_attempts(monkeypatch):
    monkeypatch.setattr(bw.requests, "get", lambda url, **_kw: _Resp({}, 503))
    monkeypatch.setattr(bw.time, "sleep", lambda s: None)
    with pytest.raises(bw.requests.HTTPError):
        bw.fetch_usgs_pages("a")


def test_fetch_usgs_pages_does_not_retry_client_errors(monkeypatch):
    calls: list[str] = []

    def get(url, **_kw):
        calls.append(url)
        return _Resp({}, 400)

    monkeypatch.setattr(bw.requests, "get", get)
    with pytest.raises(bw.requests.HTTPError):
        bw.fetch_usgs_pages("a")
    assert calls == ["a"]


def test_fetch_usgs_pages_raises_on_repeated_next_link(monkeypatch):
    _serve(monkeypatch, {"a": _page([{"n": 1}], "a")})
    with pytest.raises(RuntimeError, match="repeated next link"):
        bw.fetch_usgs_pages("a")


def test_fetch_usgs_dv_drops_nulls_and_sentinels(monkeypatch):
    url = bw.usgs_daily_url("12119000", "00060", "2014-01-01", "2014-01-04")
    feats = [
        {"properties": {"time": "2014-01-01", "value": "512"}},
        {"properties": {"time": "2014-01-02", "value": None}},
        {"properties": {"time": "2014-01-03", "value": -999999}},
        {"properties": {"time": "2014-01-04", "value": "498"}},
    ]
    _serve(monkeypatch, {url: _page(feats)})
    df = bw.fetch_usgs_dv("12119000", "00060", "2014-01-01", "2014-01-04")
    assert list(df["obs_date"]) == ["2014-01-01", "2014-01-04"]
    assert list(df["value"]) == ["512", "498"]


def test_fetch_usgs_dv_raises_on_empty_series(monkeypatch):
    url = bw.usgs_daily_url("12119000", "00060", "2014-01-01", "2014-01-04")
    _serve(monkeypatch, {url: _page([])})
    with pytest.raises(ValueError, match="no series"):
        bw.fetch_usgs_dv("12119000", "00060", "2014-01-01", "2014-01-04")


def test_fetch_county_streamflow_tidy_frame(monkeypatch):
    gages = bw.parse_usgs_series(
        [_series("12119000", "CEDAR RIVER AT RENTON, WA", "2026-12-01", lon=-122.2, lat=47.5)],
        active_since=date(2025, 12, 1),
    )
    monkeypatch.setattr(bw, "fetch_usgs_gages", lambda *a, **k: gages)
    monkeypatch.setattr(
        bw, "fetch_usgs_dv",
        lambda site, *a: pd.DataFrame({"obs_date": ["2014-01-01"], "value": ["512"]}),
    )
    df = bw.fetch_county_streamflow("53033", "00060", "2014-01-01", date(2026, 12, 10))
    assert list(df.columns) == [
        "obs_date", "discharge_cfs", "site_no", "station_name", "lat", "lon"
    ]
    assert df.iloc[0].to_dict() == {
        "obs_date": "2014-01-01", "discharge_cfs": "512", "site_no": "12119000",
        "station_name": "CEDAR RIVER AT RENTON, WA", "lat": 47.5, "lon": -122.2,
    }


def test_fetch_county_streamflow_one_row_per_gage_day(monkeypatch):
    # A site with two daily-mean discharge series (e.g. two sublocations) returns
    # both from `daily`; raw.river is unique on (site_no, obs_date).
    gages = bw.parse_usgs_series(
        [_series("12119000", "CEDAR RIVER AT RENTON, WA", "2026-12-01")],
        active_since=date(2025, 12, 1),
    )
    monkeypatch.setattr(bw, "fetch_usgs_gages", lambda *a, **k: gages)
    monkeypatch.setattr(
        bw, "fetch_usgs_dv",
        lambda site, *a: pd.DataFrame(
            {"obs_date": ["2014-01-01", "2014-01-01", "2014-01-02"], "value": ["512", "510", "498"]}
        ),
    )
    df = bw.fetch_county_streamflow("53033", "00060", "2014-01-01", date(2026, 12, 10))
    assert list(df["obs_date"]) == ["2014-01-01", "2014-01-02"]
    assert list(df["discharge_cfs"]) == ["512", "498"]


def test_fetch_county_streamflow_no_gages_is_empty(monkeypatch):
    monkeypatch.setattr(
        bw, "fetch_usgs_gages",
        lambda *a, **k: bw.parse_usgs_series([], active_since=date(2025, 12, 1)),
    )
    df = bw.fetch_county_streamflow("53035", "00060", "2014-01-01", date(2026, 12, 10))
    assert df.empty
    assert "discharge_cfs" in df.columns


# --------------------------------------------------------------------------- #
# NRCS SNOTEL — station discovery filtered to region counties                  #
# --------------------------------------------------------------------------- #
def test_snotel_stations_url():
    url = bw.snotel_stations_url("SNTL", "WA")
    assert "networkCds=SNTL" in url
    assert "stateCds=WA" in url


_SNOTEL_STATIONS = [
    {"stationTriplet": "791:WA:SNTL", "name": "Stampede Pass", "countyName": "King",
     "stateCode": "WA", "elevation": 3860, "latitude": 47.28, "longitude": -121.34},
    {"stationTriplet": "999:OR:SNTL", "name": "Somewhere OR", "countyName": "Klamath",
     "stateCode": "OR", "elevation": 5000, "latitude": 42.0, "longitude": -121.0},
    {"stationTriplet": "908:WA:SNTL", "name": "Stevens Pass", "countyName": "Chelan",
     "stateCode": "WA", "elevation": 4060, "latitude": 47.74, "longitude": -121.09},
    {"stationTriplet": "352:WA:SNTL", "name": "Corral Pass", "countyName": "Pierce",
     "stateCode": "WA", "elevation": 6000, "latitude": 46.93, "longitude": -121.47},
    # Same county name as a region county, but in Montana — must not map to WA.
    {"stationTriplet": "123:MT:SNTL", "name": "Elsewhere MT", "countyName": "Jefferson",
     "stateCode": "MT", "elevation": 7000, "latitude": 46.2, "longitude": -112.1},
]


def test_parse_snotel_stations_keeps_only_region_counties():
    kept = bw.parse_snotel_stations(_SNOTEL_STATIONS, cfg.REGION_COUNTIES)
    triplets = {s["triplet"] for s in kept}
    # King + Pierce are region counties; Klamath (OR) and Chelan are not, and
    # Jefferson MT shares a name with Jefferson WA but is out of state.
    assert triplets == {"791:WA:SNTL", "352:WA:SNTL"}


def test_parse_snotel_stations_resolves_county_fips():
    kept = bw.parse_snotel_stations(_SNOTEL_STATIONS, cfg.REGION_COUNTIES)
    by_triplet = {s["triplet"]: s for s in kept}
    assert by_triplet["791:WA:SNTL"]["county"] == "53033"  # King
    assert by_triplet["352:WA:SNTL"]["county"] == "53053"  # Pierce


# --------------------------------------------------------------------------- #
# add_headline_flag — mark each county's curated headline station              #
# --------------------------------------------------------------------------- #
def test_add_headline_flag_marks_most_valid_observations_per_county():
    import pandas as pd

    # King: A has 2 valid rows, B has 1 -> A is headline.
    # Pierce: only C -> C is headline.
    df = pd.DataFrame(
        {
            "county": ["53033", "53033", "53033", "53053"],
            "site": ["A", "A", "B", "C"],
            "val": [1, 2, 3, 4],
        }
    )
    valid = pd.Series([True, True, True, True])
    out = bw.add_headline_flag(df, "site", valid)
    flags = dict(zip(out["site"], out["is_headline"], strict=True))
    # A appears twice; both rows flagged headline.
    assert flags["A"] is True
    assert flags["B"] is False
    assert flags["C"] is True
    # Original columns preserved, one new boolean column added.
    assert "is_headline" in out.columns
    assert len(out) == len(df)


def test_add_headline_flag_dense_station_beats_sparse_smaller_id():
    import pandas as pd

    # Both stations span the same years (the old distinct-year score tied them,
    # handing the headline to the smaller id). The daily station has more valid
    # observations and must win despite sorting after the sparse co-op id.
    days = pd.date_range("2014-01-01", "2015-12-31", freq="D")
    dense = pd.DataFrame({"county": "53033", "site": "USW00024233", "d": days})
    sparse = pd.DataFrame(
        {"county": "53033", "site": "USC00451233",
         "d": pd.to_datetime(["2014-06-01", "2015-06-01"])}
    )
    df = pd.concat([dense, sparse], ignore_index=True)
    out = bw.add_headline_flag(df, "site", pd.Series(True, index=df.index))
    headline = set(out.loc[out["is_headline"], "site"])
    assert headline == {"USW00024233"}


def test_add_headline_flag_ignores_invalid_rows():
    import pandas as pd

    # A has more rows, but only one carries the charted measurement; B has two.
    df = pd.DataFrame(
        {"county": ["53033"] * 5, "site": ["A", "A", "A", "B", "B"]}
    )
    valid = pd.Series([True, False, False, True, True])
    out = bw.add_headline_flag(df, "site", valid)
    assert set(out.loc[out["is_headline"], "site"]) == {"B"}


# --------------------------------------------------------------------------- #
# headline validity — the per-network "usable observation" rule, on the column #
# names each fetcher actually produces                                         #
# --------------------------------------------------------------------------- #
def test_weather_valid_needs_precip_and_both_temperatures():
    import pandas as pd

    # GHCN CSVs are read dtype=str; blank fields arrive as NaN.
    df = pd.DataFrame(
        {
            "PRCP": ["3", "3", "3", None],
            "TMAX": ["150", None, "150", "150"],
            "TMIN": ["50", "50", None, "50"],
        }
    )
    assert list(bw.weather_headline_valid(df)) == [True, False, False, False]


def test_river_valid_excludes_negative_sentinels_and_blanks():
    import pandas as pd

    df = pd.DataFrame({"discharge_cfs": ["512", "0", "-999999", "", None]})
    assert list(bw.river_headline_valid(df)) == [True, True, False, False, False]


def test_tides_valid_needs_msl():
    import pandas as pd

    # NOAA monthly_mean JSON values are strings; a missing datum is "".
    df = pd.DataFrame({"MSL": ["7.01", "", None]})
    assert list(bw.tides_headline_valid(df)) == [True, False, False]


def test_snow_valid_needs_swe():
    import pandas as pd

    df = pd.DataFrame({"swe_in": [12.3, None, 0.0]})
    assert list(bw.snow_headline_valid(df)) == [True, False, True]
