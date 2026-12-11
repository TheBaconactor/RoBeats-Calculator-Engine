import threading
from types import SimpleNamespace

from gear_optimizer.pipeline import solve as solve_module
from gear_optimizer.pipeline.song import NativeSongRuntimeState


def _mock_song():
    inputs = SimpleNamespace(
        timed_song="timed", curves="curves", meta_primary_color="Rush", fg_gear_name_rank=5, fg_mini_sig_id=6
    )
    return SimpleNamespace(gpu_inputs=inputs, config=SimpleNamespace(), runtime=NativeSongRuntimeState())


def test_exact_search_dispatches_gpu_callbacks_on_executor_and_fg_runs_on_host(monkeypatch):
    from gear_optimizer.domain.leaderboard import LOADOUTS_PER_SONG_LIMIT
    from gear_optimizer.frontier import timeline_cache
    from gear_optimizer.gpu import executor as executor_module
    from gear_optimizer.gpu import exact_search, fg_scoring
    from gear_optimizer.pipeline import fg as fg_stage
    from gear_optimizer.solver import exact_bnb

    eval_calls, prep_calls, fg_calls, on_executor = [], [], [], threading.Event()
    abort = threading.Event()

    def eval_seed_and_polish(inputs, centers, abort_requested, *, neighbors, on_submitted=None):
        assert on_executor.is_set()
        eval_calls.append(("seed", inputs, centers, neighbors, abort_requested))
        if on_submitted is not None:
            on_submitted()
        return "g", "r", "s"

    def solve_base(inputs, payload, effective, evaluate_batch, *, limit, on_submitted=None, callbacks=None):
        assert not on_executor.is_set()
        assert effective == (5, 6) and limit == LOADOUTS_PER_SONG_LIMIT and payload == "payload"
        assert callbacks.seed_and_polish("centers", "neighbors", on_submitted) == ("g", "r", "s")
        return SimpleNamespace(selection="selection", dual="dual")

    def prepare_fg_static(song):
        prep_calls.append(song)
        song.runtime.fg.fg_response_scoring_bundle = "bundle"

    def eval_fg_batch(base_components, song_arg, selected_color, scoring_bundle, *, floors=None, abort_requested):
        assert on_executor.is_set()
        eval_calls.append(("fg", base_components, song_arg, selected_color, scoring_bundle, floors, abort_requested))
        return {"fg": "ok"}

    def fg_turn(song, selection, *, dual=None, payload=None, pincer_scan=None, extract_fg=None, evaluate_batch=None, evaluate_fg=None, limit=None):
        assert not on_executor.is_set()
        assert song.runtime.fg.fg_response_scoring_bundle == "bundle"
        assert callable(pincer_scan) and callable(extract_fg) and callable(evaluate_batch) and callable(evaluate_fg)
        assert evaluate_fg("stats", "floors") == {"fg": "ok"}
        fg_calls.append((song, selection, dual, payload))
        return "search result"

    monkeypatch.setattr(timeline_cache, "build_or_load_timeline_frontier_payload", lambda _s, _c: SimpleNamespace(payload="payload"))
    monkeypatch.setattr(exact_search, "eval_seed_and_polish", eval_seed_and_polish)
    monkeypatch.setattr(fg_scoring, "eval_fg_batch", eval_fg_batch)
    monkeypatch.setattr(exact_bnb, "solve_base_exact", solve_base)
    monkeypatch.setattr(fg_stage, "prepare_fg_static", prepare_fg_static)
    monkeypatch.setattr(fg_stage, "fg_turn", fg_turn)
    monkeypatch.setattr(executor_module, "get_gpu_executor", lambda: SimpleNamespace(abort_requested=abort.is_set))
    song = _mock_song()

    class _Executor:
        def call(self, fn, *args, on_submitted=None):
            on_executor.set()
            try:
                return fn(*args, on_submitted=on_submitted) if on_submitted is not None else fn(*args)
            finally:
                on_executor.clear()

    assert solve_module.run_exact_search(song, _Executor())[0] == "search result"
    assert eval_calls == [
        ("seed", song.gpu_inputs, "centers", "neighbors", abort.is_set),
        ("fg", "stats", "timed", "Rush", "bundle", "floors", abort.is_set),
    ]
    assert prep_calls == [song]
    assert fg_calls == [(song, "selection", "dual", "payload")]


def test_fg_bundle_prep_skips_reload_when_already_loaded_or_retried(monkeypatch):
    from gear_optimizer.frontier import timeline_cache
    from gear_optimizer.pipeline import fg as fg_stage
    from gear_optimizer.solver import exact_bnb

    prep_calls = []

    def prepare_fg_static(song):
        prep_calls.append(song)
        song.runtime.fg.fg_response_scoring_bundle = "bundle"

    def solve_base(_inputs, _payload, _eff, _eval, *, limit, on_submitted=None, callbacks=None):
        if on_submitted is not None:
            on_submitted()
            on_submitted()  # e.g. Vulkan semaphore retry after bundle already loaded
        return SimpleNamespace(selection="selection", dual="dual")

    monkeypatch.setattr(timeline_cache, "build_or_load_timeline_frontier_payload", lambda _s, _c: SimpleNamespace(payload="p"))
    monkeypatch.setattr(exact_bnb, "solve_base_exact", solve_base)
    monkeypatch.setattr(fg_stage, "prepare_fg_static", prepare_fg_static)
    monkeypatch.setattr(fg_stage, "fg_turn", lambda song, sel, **_kw: (song.runtime.fg.fg_response_scoring_bundle, sel))

    song = _mock_song()
    assert solve_module.run_exact_search(song, SimpleNamespace(call=lambda fn, *a, **kw: fn(*a, **kw)))[0] == ("bundle", "selection")
    assert len(prep_calls) == 1

    seen_cb = []

    def check_solve(_inputs, _payload, _eff, _eval, *, limit, on_submitted=None, callbacks=None):
        seen_cb.append(on_submitted)
        return SimpleNamespace(selection="selection", dual="dual")

    monkeypatch.setattr(exact_bnb, "solve_base_exact", check_solve)
    assert solve_module.run_exact_search(song, SimpleNamespace(call=lambda fn, *a, **kw: fn(*a, **kw)))[0] == ("bundle", "selection")
    assert seen_cb == [None] and len(prep_calls) == 1


def test_only_an_executor_abort_counts_as_a_stop_abort():
    from gear_optimizer.gpu.executor import is_stop_abort_exception

    assert is_stop_abort_exception(RuntimeError("GpuExecutor aborted: hotkey stop")) is True
    assert is_stop_abort_exception(RuntimeError("other failure")) is False
