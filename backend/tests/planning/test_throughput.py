import pytest

from autoeval_planner.errors import ConfigError
from autoeval_planner.throughput import Level, ThroughputProfile


def test_manual_shorthand_expands_to_two_levels():
    profile = ThroughputProfile.from_dict(
        {"decode_tps": 1000, "max_concurrency": 8}, source="shorthand"
    )
    assert profile.max_concurrency == 8
    assert profile.peak_decode_tps == pytest.approx(1000)
    assert profile.rate_at(1) == pytest.approx(125)
    assert profile.rate_at(4) == pytest.approx(500)
    assert profile.rate_at(99) == pytest.approx(1000)


def test_level_interpolation_and_round_trip(tmp_path):
    profile = ThroughputProfile(
        source="manual",
        levels=[
            Level(concurrency=1, decode_tps=100, ttft_sec=1.0),
            Level(concurrency=4, decode_tps=400, ttft_sec=2.0),
        ],
    )
    assert profile.rate_at(2) == pytest.approx(200)
    assert profile.ttft_at(2) == pytest.approx(1.3333, rel=1e-3)

    path = tmp_path / "throughput.json"
    profile.save(path)
    loaded = ThroughputProfile.load(path)
    assert loaded.max_concurrency == 4
    assert loaded.rate_at(4) == pytest.approx(400)


def test_scaled_profile_keeps_concurrency():
    profile = ThroughputProfile(
        source="manual",
        levels=[Level(concurrency=1, decode_tps=100), Level(concurrency=8, decode_tps=800)],
    )
    scaled = profile.scaled(0.5)
    assert scaled.rate_at(8) == pytest.approx(400)
    assert scaled.max_concurrency == 8


def test_invalid_levels_are_rejected():
    with pytest.raises(ConfigError):
        ThroughputProfile(source="manual", levels=[])
    with pytest.raises(ConfigError):
        ThroughputProfile(source="manual", levels=[Level(concurrency=1, decode_tps=0)])


def test_healthy_max_concurrency_excludes_noisy_or_slow_tiers():
    profile = ThroughputProfile(
        source="probe",
        levels=[
            Level(concurrency=1, decode_tps=100.0, error_rate=0.0),
            Level(concurrency=2, decode_tps=50.0, error_rate=0.5),
        ],
    )
    assert profile.max_concurrency == 2
    assert profile.healthy_max_concurrency == 1
    round_tripped = ThroughputProfile.from_dict(profile.to_dict())
    assert round_tripped.max_concurrency == 2
    assert round_tripped.healthy_max_concurrency == 1

    unhealthy = ThroughputProfile(
        source="probe",
        levels=[Level(concurrency=1, decode_tps=100.0, error_rate=0.5)],
    )
    assert unhealthy.healthy_max_concurrency is None

    noisy_top = ThroughputProfile(
        source="probe",
        levels=[
            Level(concurrency=1, decode_tps=83.0, error_rate=0.0),
            Level(concurrency=4, decode_tps=443.0, error_rate=0.0),
            Level(concurrency=8, decode_tps=782.0, error_rate=0.125),
        ],
    )
    assert noisy_top.max_concurrency == 8
    assert noisy_top.healthy_max_concurrency == 4


def test_prefill_round_trip_and_scaled_equivalence(tmp_path):
    profile = ThroughputProfile(
        source="probe",
        levels=[
            Level(concurrency=1, decode_tps=100.0, prefill_tps=1024.0, ttft_sec=0.5),
            Level(concurrency=2, decode_tps=200.0, ttft_sec=0.8),
        ],
    )
    assert profile.peak_prefill_tps == pytest.approx(1024.0)
    path = tmp_path / "curve.json"
    profile.save(path)
    loaded = ThroughputProfile.load(path)
    assert loaded.peak_prefill_tps == pytest.approx(1024.0)
    assert loaded.scaled(1).peak_prefill_tps == pytest.approx(1024.0)
    assert loaded.scaled(0.5).peak_prefill_tps == pytest.approx(512.0)


def test_legacy_derived_prefill_is_restored():
    profile = ThroughputProfile.from_dict(
        {
            "source": "probe",
            "levels": [{"concurrency": 1, "decode_tps": 100.0, "ttft_sec": 0.5}],
            "derived": {"peak_prefill_tps": 1024.0},
        }
    )
    assert profile.peak_prefill_tps == pytest.approx(1024.0)
    assert profile.scaled(1).peak_prefill_tps == pytest.approx(1024.0)
