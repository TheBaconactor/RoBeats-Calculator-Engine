"""macOS / Apple Silicon hardware sizing, FG prebuild memory accounting, and Taichi cache-key tests."""

from __future__ import annotations

from types import SimpleNamespace


def test_fg_prebuild_live_worker_commit_uses_rss_not_500gb_vms_on_darwin(monkeypatch) -> None:
    from gear_optimizer.frontier import fg_prebuild

    class _FakeProc:
        def memory_info(self):
            return SimpleNamespace(rss=int(0.85e9), vms=int(500.48e9))

    monkeypatch.setattr(fg_prebuild, "_fg_prebuild_pool_worker_processes", lambda: [_FakeProc()])
    monkeypatch.setattr(fg_prebuild.sys, "platform", "darwin")
    assert 0.8 <= fg_prebuild._fg_prebuild_live_worker_commit_gb() <= 0.9

    monkeypatch.setattr(fg_prebuild.sys, "platform", "linux")
    assert fg_prebuild._fg_prebuild_live_worker_commit_gb() > 400.0


def test_apple_silicon_solve_worker_count_uses_p_cores(monkeypatch) -> None:
    from gear_optimizer.core import cpu_affinity

    monkeypatch.setattr(cpu_affinity.sys, "platform", "darwin")
    monkeypatch.setattr(cpu_affinity, "_darwin_perflevel_cpus", lambda: (4, 6))
    monkeypatch.setattr(cpu_affinity, "logical_core_count", lambda: 10)

    assert cpu_affinity.performance_core_count() == 4
    assert cpu_affinity.solve_worker_count() == 4


def test_timeline_prebuild_worker_count_scales_reserve_for_16gb_host(monkeypatch) -> None:
    import psutil

    from gear_optimizer.core import cpu_affinity

    monkeypatch.setattr(cpu_affinity, "logical_core_count", lambda: 10)

    class _Fake16GB:
        total = int(17.18e9)
        available = int(8.0e9)

    monkeypatch.setattr(psutil, "virtual_memory", lambda: _Fake16GB())
    # Reserve = min(8.0, 17.18 * 0.25) = 4.295 GB -> budget 3.705 GB / 1.75 -> 2 workers (was 1).
    assert cpu_affinity.timeline_prebuild_worker_count() == 2


def test_configure_taichi_and_blas_set_macos_defaults(monkeypatch) -> None:
    from gear_optimizer import settings

    monkeypatch.delenv("TI_ADVANCED_OPTIMIZATION", raising=False)
    monkeypatch.delenv("VECLIB_MAXIMUM_THREADS", raising=False)
    monkeypatch.setattr(settings.sys, "platform", "darwin")

    settings.configure_taichi()
    settings.configure_worker_blas()
    assert settings.taichi_advanced_optimization() == "0"
    assert settings.os.environ["VECLIB_MAXIMUM_THREADS"] == "1"
