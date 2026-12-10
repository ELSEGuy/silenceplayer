import os
import time

import pytest
from conftest import State, wait_until


def _wait_loaded(mp, n, player=None):
    def ready():
        if not (len(mp.loads) >= n and mp.is_playing()):
            return False
        if player is None:
            return True
        sess = player._session
        return sess is not None and sess.track_started.is_set()
    assert wait_until(ready), f"expected {n} loads, got {mp.loads}"


def _wait_finished(player):
    assert wait_until(lambda: player._session is None), "session did not finish"


# ── Priority 2: playlist resume ──────────────────────────────────────────────

def test_playlist_resume_restores_track_and_position(player_factory, make_config,
                                                     audio_files, fast_timing):
    folder, (rain, forest, fireplace) = audio_files(
        "01_rain.mp3", "02_forest.mp3", "03_fireplace.mp3")
    cfg = make_config(mode="playlist", playlist_folder=folder,
                      playlist_loop_mode="loop_playlist", fade_enabled=False)
    app, player, mp = player_factory(cfg)

    assert player.play(cfg)
    _wait_loaded(mp, 1, player)
    mp.finish()
    _wait_loaded(mp, 2, player)
    mp.finish()
    _wait_loaded(mp, 3, player)
    assert mp.current_path() == fireplace

    mp.position_ms = 440_000            # fireplace.mp3 @ 07:20
    player.stop()
    _wait_finished(player)
    assert player.resume_state.path == fireplace
    assert player.resume_state.index == 2

    assert player.play(cfg)
    _wait_loaded(mp, 4, player)
    assert mp.loads[-1] == fireplace, "resumed the wrong track"
    assert mp.seeks[-1] == 440_000, "resumed at the wrong position"


def test_playlist_resume_saved_track_deleted(player_factory, make_config,
                                             audio_files, fast_timing):
    folder, (rain, forest, fireplace) = audio_files(
        "01_rain.mp3", "02_forest.mp3", "03_fireplace.mp3")
    cfg = make_config(mode="playlist", playlist_folder=folder, fade_enabled=False)
    app, player, mp = player_factory(cfg)

    player.play(cfg)
    _wait_loaded(mp, 1, player)
    mp.finish()
    _wait_loaded(mp, 2, player)                 # forest
    mp.position_ms = 50_000
    player.stop()
    _wait_finished(player)

    os.remove(forest)
    seeks_before = len(mp.seeks)
    player.play(cfg)
    _wait_loaded(mp, 3, player)
    # The next track in order, from its beginning: never forest's timestamp.
    assert mp.loads[-1] == fireplace
    assert len(mp.seeks) == seeks_before


def test_playlist_resume_ignored_for_other_folder(player_factory, make_config,
                                                  audio_files, fast_timing):
    folder_a, (a1, a2) = audio_files("a1.mp3", "a2.mp3", folder="A")
    folder_b, (b1, b2) = audio_files("b1.mp3", "b2.mp3", folder="B")
    cfg = make_config(mode="playlist", playlist_folder=folder_a, fade_enabled=False)
    app, player, mp = player_factory(cfg)

    player.play(cfg)
    _wait_loaded(mp, 1, player)
    mp.finish()
    _wait_loaded(mp, 2, player)
    mp.position_ms = 30_000
    player.stop()
    _wait_finished(player)

    cfg["playlist_folder"] = folder_b
    player.play(cfg)
    _wait_loaded(mp, 3, player)
    assert mp.loads[-1] == b1
    assert mp.seeks == []


def test_single_resume_only_for_same_file(player_factory, make_config,
                                          audio_files, fast_timing):
    folder, (rain, forest) = audio_files("rain.mp3", "forest.mp3")
    cfg = make_config(mode="single", mp3_path=rain, fade_enabled=False)
    app, player, mp = player_factory(cfg)

    player.play(cfg)
    _wait_loaded(mp, 1, player)
    mp.position_ms = 763_000            # rain.mp3 @ 12:43
    mp.length_ms = 900_000
    player.stop()
    _wait_finished(player)

    player.play(cfg)                    # same file → resume
    _wait_loaded(mp, 2, player)
    assert mp.seeks[-1] == 763_000

    mp.position_ms = 100_000
    player.stop()
    _wait_finished(player)
    cfg["mp3_path"] = forest            # user picked another file
    n_seeks = len(mp.seeks)
    player.play(cfg)
    _wait_loaded(mp, 3, player)
    assert mp.loads[-1] == forest
    assert len(mp.seeks) == n_seeks, "another file's timestamp was applied"


def test_resume_past_end_starts_from_zero(player_factory, make_config,
                                          audio_files, fast_timing):
    folder, (rain,) = audio_files("rain.mp3")
    cfg = make_config(mode="single", mp3_path=rain, fade_enabled=False)
    app, player, mp = player_factory(cfg)
    player.play(cfg)
    _wait_loaded(mp, 1, player)
    mp.position_ms = 599_800
    player.stop()
    _wait_finished(player)
    mp.length_ms = 300_000              # file was replaced by a shorter one
    player.play(cfg)
    _wait_loaded(mp, 2, player)
    assert mp.seeks == []


# ── Priority 3: Loop Song ────────────────────────────────────────────────────

def test_loop_song_loads_once_per_repeat(player_factory, make_config,
                                         audio_files, fast_timing):
    folder, (rain, forest) = audio_files("rain.mp3", "forest.mp3")
    cfg = make_config(mode="playlist", playlist_folder=folder,
                      playlist_loop_mode="loop_song", fade_enabled=False)
    app, player, mp = player_factory(cfg)

    player.play(cfg)
    _wait_loaded(mp, 1, player)
    for repeat in range(3):
        mp.finish()
        _wait_loaded(mp, repeat + 2, player)
        time.sleep(0.05)                # give a redundant reload time to show up
        assert len(mp.loads) == repeat + 2, f"redundant restart: {mp.loads}"
    assert set(mp.loads) == {forest}    # sorted: forest.mp3 before rain.mp3


def test_stop_mode_ends_after_track(player_factory, make_config, audio_files, fast_timing):
    folder, files = audio_files("a.mp3", "b.mp3")
    cfg = make_config(mode="playlist", playlist_folder=folder,
                      playlist_loop_mode="stop", fade_enabled=False)
    app, player, mp = player_factory(cfg)
    player.play(cfg)
    _wait_loaded(mp, 1, player)
    mp.finish()
    _wait_finished(player)
    assert not player.playing
    assert len(mp.loads) == 1
    assert player.resume_state is None   # natural end: next start is from the top


# ── Priority 5: non-blocking stop, no fighting fades ─────────────────────────

def test_stop_does_not_block_during_fade(player_factory, make_config, audio_files,
                                         fast_timing, monkeypatch, appmod):
    monkeypatch.setattr(appmod, "FADE_SECONDS", 1.0)
    folder, (rain,) = audio_files("rain.mp3")
    cfg = make_config(mode="single", mp3_path=rain, fade_enabled=True)
    app, player, mp = player_factory(cfg)
    player.play(cfg)
    _wait_loaded(mp, 1, player)
    assert wait_until(lambda: mp.volume == 80, timeout=3)   # fade-in finished

    t0 = time.monotonic()
    player.stop()
    assert time.monotonic() - t0 < 0.1, "stop() blocked the caller"
    assert not player.playing
    # The fade-out still happens, on the playback thread.
    assert wait_until(lambda: ("stop",) in mp.events, timeout=3)
    fade_out = [v for v in mp.volumes[-60:] if v < 80]
    assert fade_out, "no fade-out volume steps"


def test_play_during_fade_out_waits_for_it(player_factory, make_config, audio_files,
                                           fast_timing, monkeypatch, appmod):
    monkeypatch.setattr(appmod, "FADE_SECONDS", 0.4)
    folder, (rain,) = audio_files("rain.mp3")
    cfg = make_config(mode="single", mp3_path=rain, fade_enabled=True)
    app, player, mp = player_factory(cfg)
    player.play(cfg)
    _wait_loaded(mp, 1, player)
    assert wait_until(lambda: mp.volume == 80)

    player.stop()
    assert player.play(cfg)             # supersedes while the fade-out is running
    _wait_loaded(mp, 2, player)
    kinds = [e[0] for e in mp.events if e[0] in ("load", "stop")]
    # The old session stops VLC before the new one loads: never two owners.
    assert kinds[-2:] == ["stop", "load"], mp.events


def test_rapid_play_stop_never_two_sessions(player_factory, make_config, audio_files,
                                            fast_timing, appmod):
    import threading
    folder, (rain,) = audio_files("rain.mp3")
    cfg = make_config(mode="single", mp3_path=rain, fade_enabled=False)
    app, player, mp = player_factory(cfg)
    for _ in range(30):
        player.play(cfg)
        player.stop()
    player.play(cfg)
    _wait_loaded(mp, 1, player)
    time.sleep(0.2)
    alive = [t for t in threading.enumerate() if t.name == "AmbientPlayback" and t.is_alive()]
    assert len(alive) == 1
    assert player.playing


def test_duck_survives_track_change(player_factory, make_config, audio_files, fast_timing):
    folder, files = audio_files("a.mp3", "b.mp3")
    cfg = make_config(mode="playlist", playlist_folder=folder, fade_enabled=False,
                      max_volume=80)
    app, player, mp = player_factory(cfg)
    player.play(cfg)
    _wait_loaded(mp, 1, player)
    player.duck(20)
    assert wait_until(lambda: mp.volume == 20)
    mp.finish()
    _wait_loaded(mp, 2, player)
    time.sleep(0.1)
    assert mp.volume == 20, "next track ignored the duck and played at full volume"
    player.unduck(80)
    assert wait_until(lambda: mp.volume == 80)


def test_duck_then_unduck_last_one_wins(player_factory, make_config, audio_files,
                                        fast_timing):
    folder, (rain,) = audio_files("rain.mp3")
    cfg = make_config(mode="single", mp3_path=rain, fade_enabled=False, max_volume=80)
    app, player, mp = player_factory(cfg)
    player.play(cfg)
    _wait_loaded(mp, 1, player)
    player.duck(10)
    player.unduck(80)
    time.sleep(0.4)
    assert mp.volume == 80


# ── robustness ───────────────────────────────────────────────────────────────

def test_deleted_file_in_loop_mode_stops_cleanly(player_factory, make_config,
                                                 audio_files, fast_timing):
    folder, (rain,) = audio_files("rain.mp3")
    cfg = make_config(mode="single", mp3_path=rain, single_loop_mode="loop",
                      fade_enabled=False)
    app, player, mp = player_factory(cfg)
    player.play(cfg)
    _wait_loaded(mp, 1, player)
    os.remove(rain)
    mp.finish()
    _wait_finished(player)
    assert not player.playing
    assert "could not play" in (player.last_error or "").lower()


def test_unplayable_playlist_does_not_spin(player_factory, make_config, audio_files,
                                           fast_timing):
    folder, files = audio_files("a.mp3", "b.mp3")
    cfg = make_config(mode="playlist", playlist_folder=folder, fade_enabled=False)
    app, player, mp = player_factory(cfg)
    mp.fail_paths.update(files)
    player.play(cfg)
    _wait_finished(player)
    assert "none of the files" in player.last_error.lower()
    assert len(mp.loads) == 2


def test_play_rejects_missing_source(player_factory, make_config):
    cfg = make_config(mode="single", mp3_path="")
    app, player, mp = player_factory(cfg)
    assert player.play(cfg) is False
    assert player.last_error
    assert not player.playing


def test_shutdown_releases_and_refuses_new_play(player_factory, make_config,
                                                audio_files, fast_timing):
    folder, (rain,) = audio_files("rain.mp3")
    cfg = make_config(mode="single", mp3_path=rain, fade_enabled=False)
    app, player, mp = player_factory(cfg)
    player.play(cfg)
    _wait_loaded(mp, 1, player)
    player.shutdown(timeout=3)
    assert player._session is None
    assert player.play(cfg) is False


# ── GitHub issue #2: fade-in on the first play of .opus files ────────────────

def test_fade_in_waits_until_sound_actually_starts(player_factory, make_config,
                                                   audio_files, fast_timing,
                                                   monkeypatch, appmod):
    """VLC says 'playing' ~830 ms before Opus audio is heard. The fade must
    start when the clock moves, and the volume must stay 0 until then."""
    monkeypatch.setattr(appmod, "FADE_SECONDS", 0.3)
    monkeypatch.setattr(appmod.AmbientPlayer, "AUDIO_START_TIMEOUT", 3.0)
    folder, (song,) = audio_files("office.opus")
    cfg = make_config(mode="single", mp3_path=song, fade_enabled=True)
    app, player, mp = player_factory(cfg)

    mp.volume = 100                       # a fresh VLC player starts at 100 %
    audio_delay = 0.4
    started = {}
    real_play, real_get_time = mp.play, mp.get_time

    def play():
        started["t"] = time.monotonic()
        real_play()

    def get_time():
        if "t" in started and time.monotonic() - started["t"] >= audio_delay:
            return real_get_time() + 1     # clock running → sound is coming out
        return real_get_time()

    mp.play, mp.get_time = play, get_time
    player.play(cfg)

    time.sleep(audio_delay * 0.75)        # VLC "playing", but no sound yet
    assert mp.is_playing()
    assert mp.volume == 0, "volume must stay at 0 until sound starts"
    assert wait_until(lambda: mp.volume == 80, timeout=3)
    first_nonzero = next(i for i, v in enumerate(mp.volumes) if v > 0)
    assert all(v == 0 for v in mp.volumes[:first_nonzero])
    ramp = mp.volumes[first_nonzero:]
    assert ramp == sorted(ramp) and ramp[0] <= 10, "fade-in must start from 0"


class FakeSimpleVolume:
    def __init__(self):
        self.levels = []

    def SetMasterVolume(self, level, ctx):
        self.levels.append(level)


class FakeSession:
    def __init__(self, pid, control, instance=None):
        self.ProcessId = pid
        self.SimpleAudioVolume = control
        if instance is not None:
            self.InstanceIdentifier = instance      # one per output device, like pycaw's


def test_fades_use_windows_mixer_volume_when_available(player_factory, make_config,
                                                       audio_files, fast_timing,
                                                       monkeypatch, appmod):
    """Issue #2: VLC defers volume changes while its output holds a lock, so a
    fade turns into jumps. Fades go to the Windows mixer session instead."""
    import os
    control = FakeSimpleVolume()
    sessions = [FakeSession(os.getpid() + 1, FakeSimpleVolume()),
                FakeSession(os.getpid(), control)]
    monkeypatch.setattr(appmod, "list_sessions", lambda: list(sessions))
    folder, (song,) = audio_files("office.opus")
    cfg = make_config(mode="single", mp3_path=song, fade_enabled=True, max_volume=80)
    app, player, mp = player_factory(cfg)
    player.play(cfg)
    assert wait_until(lambda: control.levels and abs(control.levels[-1] - 0.8 ** 3) < 1e-9)
    assert mp.volumes == [], "VLC volume must not be used when the mixer session works"
    rising = control.levels[control.levels.index(0.0, -60):]
    assert rising == sorted(rising)
    # Many small steps, as many as the fade's length gives (15 with the short
    # test fade), not the few jumps of a deferred VLC volume. (The zeros held
    # while waiting for the sound to start vary with the machine's speed.)
    steps = [level for level in rising if level > 0]
    assert len(steps) >= round(appmod.FADE_SECONDS / player.STEP_SECONDS) - 1, steps
    player.stop()
    assert wait_until(lambda: control.levels[-1] == 0.0)


def test_session_volume_falls_back_to_vlc(appmod):
    calls = []

    class Broken:
        def SetMasterVolume(self, level, ctx):
            calls.append(level)
            raise OSError("device gone")

    sv = appmod._SessionVolume(pid=42, sessions_source=lambda: [FakeSession(42, Broken())])
    assert sv.set(50) is False           # failure → caller uses VLC volume
    assert calls == [0.125]              # VLC's mapping: (50 %)³
    none = appmod._SessionVolume(pid=42, sessions_source=lambda: [])
    assert none.set(50) is False


def test_session_volume_follows_the_output_device(appmod, monkeypatch):
    """Switching Windows' output device gives VLC a new mixer session. The old
    control still accepts changes without an error, so the volume must be
    looked up again, or a duck would change a session nobody hears."""
    old, new = FakeSimpleVolume(), FakeSimpleVolume()
    sessions = [FakeSession(42, old, "speakers")]
    monkeypatch.setattr(appmod._SessionVolume, "REFRESH_SECONDS", 0.0)
    monkeypatch.setattr(appmod._SessionVolume, "LOOKUP_INTERVAL", 0.0)
    sv = appmod._SessionVolume(pid=42, sessions_source=lambda: list(sessions))
    assert sv.set(100) is True
    sessions[:] = [FakeSession(42, new, "headset")]          # output switched
    assert sv.set(50) is True
    assert new.levels[-1] == 0.125 and old.levels == [1.0]   # only the new one is ducked


def test_session_volume_sync_gives_a_new_session_the_current_level(appmod, monkeypatch):
    """Output switched while ducked and nothing is changing the volume: the new
    session must not stay at its own (full) volume."""
    old, new = FakeSimpleVolume(), FakeSimpleVolume()
    sessions = [FakeSession(42, old, "speakers")]
    monkeypatch.setattr(appmod._SessionVolume, "SYNC_SECONDS", 0.0)
    monkeypatch.setattr(appmod._SessionVolume, "LOOKUP_INTERVAL", 0.0)
    sv = appmod._SessionVolume(pid=42, sessions_source=lambda: list(sessions))
    sv.set(50)
    sv.sync()
    assert old.levels == [0.125]                  # nothing new: left alone
    sessions[:] = [FakeSession(42, new, "headset")]
    sv.sync()
    assert new.levels == [0.125]
    sv.sync()
    assert new.levels == [0.125]                  # not applied again and again


def test_session_volume_keeps_working_controls_when_the_lookup_fails(appmod, monkeypatch):
    control = FakeSimpleVolume()
    broken = []

    def source():
        if broken:
            raise OSError("COM error")
        return [FakeSession(42, control, "speakers")]

    monkeypatch.setattr(appmod._SessionVolume, "REFRESH_SECONDS", 0.0)
    monkeypatch.setattr(appmod._SessionVolume, "LOOKUP_INTERVAL", 0.0)
    sv = appmod._SessionVolume(pid=42, sessions_source=source)
    assert sv.set(100) is True
    broken.append(True)
    assert sv.set(50) is True                     # a failed lookup is not "no session"
    assert control.levels[-1] == 0.125


def test_duck_after_the_output_device_changed(player_factory, make_config, audio_files,
                                              fast_timing, monkeypatch, appmod):
    """The reported bug: output switched in Windows, then external sound is
    detected. The app said "ducked" but the sound stayed loud."""
    import os
    monkeypatch.setattr(appmod._SessionVolume, "REFRESH_SECONDS", 0.0)
    monkeypatch.setattr(appmod._SessionVolume, "LOOKUP_INTERVAL", 0.0)
    speakers, headset = FakeSimpleVolume(), FakeSimpleVolume()
    sessions = [FakeSession(os.getpid(), speakers, "speakers")]
    monkeypatch.setattr(appmod, "list_sessions", lambda: list(sessions))
    folder, (song,) = audio_files("office.opus")
    cfg = make_config(mode="single", mp3_path=song, fade_enabled=True, max_volume=80)
    app, player, mp = player_factory(cfg)
    player.play(cfg)
    assert wait_until(lambda: speakers.levels and abs(speakers.levels[-1] - 0.8 ** 3) < 1e-9)
    sessions[:] = [FakeSession(os.getpid(), headset, "headset")]     # output switched
    player.duck(40)
    assert wait_until(lambda: headset.levels and abs(headset.levels[-1] - 0.4 ** 3) < 1e-9)
    player.stop()


def test_audible_until_fade_out_has_finished(player_factory, make_config, audio_files,
                                             fast_timing, monkeypatch, appmod):
    """The monitor keeps the Mirroring Fix on while our own sound can be heard."""
    monkeypatch.setattr(appmod, "FADE_SECONDS", 0.5)
    folder, (rain,) = audio_files("rain.mp3")
    cfg = make_config(mode="single", mp3_path=rain, fade_enabled=True)
    app, player, mp = player_factory(cfg)
    assert not player.audible
    player.play(cfg)
    _wait_loaded(mp, 1, player)
    assert player.audible
    player.stop()
    assert not player.playing and player.audible       # fading out
    _wait_finished(player)
    assert not player.audible


# ── user controls: pause / resume / seek / live level ────────────────────────

def _playing_single(player_factory, make_config, audio_files, **cfg):
    folder, (rain,) = audio_files("rain.mp3")
    c = make_config(mode="single", mp3_path=rain, fade_enabled=False, **cfg)
    app, player, mp = player_factory(c)
    player.play(c)
    _wait_loaded(mp, 1, player)
    return c, player, mp


def test_pause_fades_out_then_pauses_and_resume_fades_back(player_factory, make_config,
                                                           audio_files, fast_timing):
    c, player, mp = _playing_single(player_factory, make_config, audio_files, max_volume=80)
    assert wait_until(lambda: mp.volume == 80)
    assert player.pause()
    assert player.paused and not player.audible
    assert wait_until(lambda: ("pause", True) in mp.events)
    assert mp.volume == 0
    assert player.track_info().paused
    assert player.playing, "a paused track is still the current session"

    time.sleep(0.2)                       # the track must not be treated as ended
    assert player._session is not None and len(mp.loads) == 1

    assert player.resume()
    assert not player.paused and player.audible
    assert ("pause", False) in mp.events
    assert wait_until(lambda: mp.volume == 80)
    assert not player.track_info().paused
    player.stop(wait=True, timeout=3)


def test_toggle_pause_and_nothing_to_control(player_factory, make_config, audio_files,
                                             fast_timing):
    folder, (rain,) = audio_files("rain.mp3")
    c = make_config(mode="single", mp3_path=rain, fade_enabled=False)
    app, player, mp = player_factory(c)
    assert not player.pause() and not player.resume() and not player.seek(10)
    player.play(c)
    _wait_loaded(mp, 1, player)
    player.toggle_pause()
    assert player.paused
    player.toggle_pause()
    assert not player.paused
    player.stop(wait=True, timeout=3)


def test_stop_while_paused_ends_the_session(player_factory, make_config, audio_files,
                                            fast_timing):
    c, player, mp = _playing_single(player_factory, make_config, audio_files)
    player.pause()
    assert wait_until(lambda: ("pause", True) in mp.events)
    player.stop(wait=True, timeout=3)
    assert wait_until(lambda: player._session is None)
    assert not player.paused


def test_seek_is_clamped_to_the_track(player_factory, make_config, audio_files,
                                      fast_timing):
    c, player, mp = _playing_single(player_factory, make_config, audio_files)
    assert player.seek(42.5)
    assert wait_until(lambda: mp.position_ms == 42_500)
    player.seek(-30)
    assert wait_until(lambda: mp.position_ms == 0)
    player.seek(10_000)                   # past the end of the 600 s track
    assert wait_until(lambda: mp.position_ms == 600_000 - 500)
    player.stop(wait=True, timeout=3)


def test_seek_dips_out_jumps_in_silence_and_comes_back(player_factory, make_config,
                                                       audio_files, fast_timing):
    """Like Spotify: no hard cut from one spot to another."""
    c, player, mp = _playing_single(player_factory, make_config, audio_files, max_volume=80)
    assert wait_until(lambda: mp.volume == 80)
    at_jump = []
    real_set_time = mp.set_time
    mp.set_time = lambda ms: (at_jump.append(mp.volume), real_set_time(ms))
    mp.volumes.clear()
    assert player.seek(120)
    assert wait_until(lambda: mp.position_ms == 120_000)
    assert at_jump == [0], "the jump happens while silent"
    assert wait_until(lambda: mp.volume == 80)
    low = mp.volumes.index(0)
    assert all(a >= b for a, b in zip(mp.volumes[:low], mp.volumes[1:low + 1], strict=True))
    assert all(a <= b for a, b in zip(mp.volumes[low:], mp.volumes[low + 1:], strict=False))
    # quick seeks in a row: the last one wins and the sound comes back
    for secs in (10, 20, 30):
        player.seek(secs)
    assert wait_until(lambda: mp.position_ms == 30_000 and mp.volume == 80)
    player.pause()                        # paused: jumps straight away, stays silent
    assert wait_until(lambda: ("pause", True) in mp.events)
    player.seek(5)
    assert mp.position_ms == 5_000 and mp.volume == 0
    player.stop(wait=True, timeout=3)


# ── fade curve ───────────────────────────────────────────────────────────────

def test_fade_curve_is_an_s_curve_in_decibels(appmod):
    import math
    f = appmod.fade_volume
    db = appmod.volume_to_db
    assert f(0, 80, 0) == 0 and f(0, 80, 1) == 80 and f(80, 0, 1) == 0
    assert f(50, 50, 0.5) == 50
    # halfway in time is halfway in dB (not in volume)
    assert db(f(80, 20, 0.5)) == pytest.approx((db(80) + db(20)) / 2)
    # from silence: starts 60 dB under the target
    assert db(f(0, 80, 1e-9)) == pytest.approx(db(80) - appmod.FADE_RANGE_DB, abs=1e-6)
    assert db(f(80, 0, 0.999999)) == pytest.approx(db(80) - appmod.FADE_RANGE_DB, abs=1e-3)
    # S shape: gentle at both ends, fastest in the middle (dB per step)
    xs = [i / 200 for i in range(201)]
    g = [db(f(10, 100, x)) for x in xs]
    steps = [b - a for a, b in zip(g, g[1:], strict=False)]
    assert all(s > 0 for s in steps)
    assert steps[0] < steps[100] / 50 and steps[-1] < steps[100] / 50
    assert max(steps) == pytest.approx(steps[99], rel=0.05)
    # volume <-> dB follows the Windows/VLC mapping: amplitude = (volume/100)^3
    assert db(50) == pytest.approx(20 * math.log10(0.5 ** 3))
    assert appmod.db_to_volume(db(37.0)) == pytest.approx(37.0)


def test_ramp_is_smooth_and_keeps_its_length(player_factory, make_config, audio_files,
                                            fast_timing):
    import time as _time
    c, player, mp = _playing_single(player_factory, make_config, audio_files, max_volume=80)
    assert wait_until(lambda: mp.volume == 80)
    gen = player._new_ramp()
    t0 = _time.monotonic()
    calls = []
    real = player._set_volume
    player._set_volume = lambda v: (calls.append(v), real(v))
    assert player._ramp(gen, 20, 0.4)
    took = _time.monotonic() - t0
    assert len(calls) == round(0.4 / player.STEP_SECONDS)      # 50 updates a second
    assert calls[-1] == 20 and 0.33 <= took <= 0.6
    assert all(isinstance(v, float) for v in calls)              # not whole percents
    player._set_volume = real
    player.stop(wait=True, timeout=3)


def test_each_situation_has_its_own_fade_length(player_factory, make_config, audio_files,
                                               fast_timing, monkeypatch, appmod):
    """Start 4 s (the Fade setting) and every next song the same, stop 1 s,
    duck 1 s down / 3 s up; with Fade off only the duck still fades."""
    P = appmod.AmbientPlayer
    assert (appmod.FADE_SECONDS, P.STOP_FADE_SECONDS, P.UNDUCK_SECONDS) == (0.3, 1.0, 3.0)
    assert not hasattr(P, "TRACK_FADE_SECONDS")     # no separate between-songs length
    monkeypatch.setattr(P, "STOP_FADE_SECONDS", 0.11)
    monkeypatch.setattr(P, "UNDUCK_SECONDS", 0.13)
    folder, songs = audio_files("01.mp3", "02.mp3")
    c = make_config(mode="playlist", playlist_folder=folder, fade_enabled=True, max_volume=80)
    app, player, mp = player_factory(c)
    lengths = []
    real = player._ramp

    def spy(gen, target, secs, **kw):
        lengths.append((target, round(secs, 2)))
        return real(gen, target, secs, **kw)

    player._ramp = spy
    player.play(c)
    _wait_loaded(mp, 1, player)
    assert wait_until(lambda: (80, 0.3) in lengths)              # start: the Fade setting
    player.duck(40)
    assert wait_until(lambda: (40, 0.1) in lengths)              # duck down (fast_timing: 0.1)
    player.unduck(80)
    assert wait_until(lambda: (80, 0.13) in lengths)             # back up: slower
    lengths.clear()
    mp.finish()
    _wait_loaded(mp, 2, player)
    assert wait_until(lambda: (80, 0.3) in lengths)              # next song: as the start
    player.stop(wait=True, timeout=3)
    assert (0, 0.11) in lengths                                  # stopping
    lengths.clear()
    c["fade_enabled"] = False
    player.play(c)
    _wait_loaded(mp, 3, player)
    player.unduck(80)
    player.stop(wait=True, timeout=3)
    assert all(secs <= 0.01 for _target, secs in lengths)


def test_set_level_moves_the_volume_while_playing(player_factory, make_config,
                                                  audio_files, fast_timing):
    c, player, mp = _playing_single(player_factory, make_config, audio_files, max_volume=80)
    assert wait_until(lambda: mp.volume == 80)
    player.set_level(35)
    assert wait_until(lambda: mp.volume == 35)
    player.duck(10)
    assert wait_until(lambda: mp.volume == 10)
    player.set_level(20)                  # the duck level changed while ducked
    assert wait_until(lambda: mp.volume == 20)
    player.stop(wait=True, timeout=3)


def test_set_level_while_paused_applies_on_resume(player_factory, make_config,
                                                  audio_files, fast_timing):
    c, player, mp = _playing_single(player_factory, make_config, audio_files, max_volume=80)
    player.pause()
    assert wait_until(lambda: ("pause", True) in mp.events)
    player.set_level(30)
    player.duck(15)                       # the monitor ducking while paused
    time.sleep(0.1)
    assert mp.volume == 0, "paused sound must stay silent"
    player.resume()
    assert wait_until(lambda: mp.volume == 15)
    player.stop(wait=True, timeout=3)


# ── single mode: changing the file while it plays ────────────────────────────

def _single_two_files(player_factory, make_config, audio_files, **cfg):
    folder, (rain, waves) = audio_files("rain.mp3", "waves.opus")
    c = make_config(mode="single", mp3_path=rain, fade_enabled=True, **cfg)
    app, player, mp = player_factory(c)
    player.play(c)
    _wait_loaded(mp, 1, player)
    return c, player, mp, rain, waves


def test_switch_while_playing_fades_to_the_new_file(player_factory, make_config,
                                                    audio_files, fast_timing):
    c, player, mp, rain, waves = _single_two_files(player_factory, make_config,
                                                   audio_files, max_volume=80)
    assert wait_until(lambda: mp.volume == 80)
    assert player.switch_single(waves)
    _wait_loaded(mp, 2, player)
    assert mp.loads == [rain, waves]
    assert ("stop",) not in mp.events, "the session keeps going: no stop between files"
    assert 0 in mp.volumes[mp.volumes.index(80):], "faded out before switching"
    assert wait_until(lambda: mp.volume == 80), "faded back in to the same level"
    assert player.track_info().path == waves
    assert player.playing
    player.stop(wait=True, timeout=3)


def test_switch_while_ducked_keeps_the_duck(player_factory, make_config, audio_files,
                                            fast_timing):
    c, player, mp, rain, waves = _single_two_files(player_factory, make_config,
                                                   audio_files, max_volume=80)
    player.duck(20)
    assert wait_until(lambda: mp.volume == 20)
    player.switch_single(waves)
    _wait_loaded(mp, 2, player)
    assert wait_until(lambda: mp.volume == 20)
    time.sleep(0.2)
    assert mp.volume == 20, "the new file must come in at the ducked level"
    player.unduck(80)
    assert wait_until(lambda: mp.volume == 80)
    player.stop(wait=True, timeout=3)


def test_switch_while_paused_stays_paused(player_factory, make_config, audio_files,
                                          fast_timing):
    c, player, mp, rain, waves = _single_two_files(player_factory, make_config,
                                                   audio_files, max_volume=80)
    player.pause()
    assert wait_until(lambda: ("pause", True) in mp.events)
    player.switch_single(waves)
    assert wait_until(lambda: mp.loads == [rain, waves]
                      and player._session.track_started.is_set())
    assert wait_until(lambda: mp.state == State.Paused)
    assert player.paused and player.track_info().path == waves
    assert player.track_info().paused
    assert mp.volume == 0
    assert player.resume()
    assert wait_until(lambda: mp.volume == 80)
    assert mp.is_playing()
    player.stop(wait=True, timeout=3)


def test_switch_is_ignored_when_it_does_not_apply(player_factory, make_config,
                                                  audio_files, fast_timing):
    folder, (rain, waves) = audio_files("rain.mp3", "waves.opus")
    c = make_config(mode="single", mp3_path=rain, fade_enabled=False)
    app, player, mp = player_factory(c)
    assert not player.switch_single(waves), "nothing playing"
    player.play(c)
    _wait_loaded(mp, 1, player)
    assert not player.switch_single(rain), "same file"
    player.stop(wait=True, timeout=3)

    pl = make_config(mode="playlist", playlist_folder=folder, fade_enabled=False)
    app, player, mp = player_factory(pl)
    player.play(pl)
    _wait_loaded(mp, 1, player)
    assert not player.switch_single(waves), "playlist mode is left alone"
    player.stop(wait=True, timeout=3)


def test_switch_then_stop_resumes_the_new_file(player_factory, make_config, audio_files,
                                               fast_timing):
    c, player, mp, rain, waves = _single_two_files(player_factory, make_config,
                                                   audio_files)
    player.switch_single(waves)
    _wait_loaded(mp, 2, player)
    mp.position_ms = 42_000
    player.stop(wait=True, timeout=3)
    state = player.resume_state
    assert state.path == waves and state.source == waves
    assert state.position == pytest.approx(42)


def test_loop_after_switch_repeats_the_new_file(player_factory, make_config, audio_files,
                                                fast_timing):
    c, player, mp, rain, waves = _single_two_files(player_factory, make_config,
                                                   audio_files, single_loop_mode="loop")
    player.switch_single(waves)
    _wait_loaded(mp, 2, player)
    mp.finish()
    _wait_loaded(mp, 3, player)
    assert mp.loads == [rain, waves, waves]
    player.stop(wait=True, timeout=3)


def test_switch_to_a_missing_file_stops_with_a_message(player_factory, make_config,
                                                       audio_files, fast_timing):
    c, player, mp, rain, waves = _single_two_files(player_factory, make_config,
                                                   audio_files)
    os.remove(waves)
    player.switch_single(waves)
    _wait_finished(player)
    assert "waves.opus" in (player.last_error or "")


# ── shuffle ──────────────────────────────────────────────────────────────────

def test_playlist_order_shuffles_each_track_once_per_round(appmod):
    import random
    order = appmod.PlaylistOrder(5, rng=random.Random(7))
    first = 2
    seen = [first]
    nxt = order.next(first, shuffle=True)
    while nxt is not None:
        seen.append(nxt)
        nxt = order.next(nxt, shuffle=True)
    assert sorted(seen) == [0, 1, 2, 3, 4]              # every track once, then the round ends
    again = order.new_round(seen[-1], shuffle=True)
    assert again != seen[-1], "a new round doesn't repeat the track that just played"
    rounds = set()
    for seed in range(20):                              # and the order really changes
        o = appmod.PlaylistOrder(5, rng=random.Random(seed))
        run, i = [0], o.next(0, True)
        while i is not None:
            run.append(i)
            i = o.next(i, True)
        rounds.add(tuple(run))
    assert len(rounds) > 5


def test_playlist_order_in_folder_order_and_switching_mid_round(appmod):
    import random
    order = appmod.PlaylistOrder(4, rng=random.Random(1))
    assert [order.next(0, False), order.next(1, False), order.next(2, False),
            order.next(3, False)] == [1, 2, 3, None]
    assert order.new_round(3, shuffle=False) == 0
    mid = appmod.PlaylistOrder(4, rng=random.Random(1))
    assert mid.next(0, False) == 1
    rest = [mid.next(1, True)]                           # shuffle switched on
    while rest[-1] is not None:
        rest.append(mid.next(rest[-1], True))
    assert sorted(rest[:-1]) == [2, 3], "tracks already played this round aren't repeated"
    assert appmod.PlaylistOrder(1).new_round(0, shuffle=True) == 0


def test_shuffle_without_resume_starts_at_a_random_track(appmod):
    import random
    files = [f"/m/{i}.mp3" for i in range(6)]
    starts = {appmod.plan_playlist_start("/m", files, None, shuffle=True,
                                         rng=random.Random(s))[0] for s in range(30)}
    assert len(starts) > 1
    assert appmod.plan_playlist_start("/m", files, None) == (0, 0.0)
    resume = appmod.ResumeState("playlist", "/m", files[3], 3, 42.0)
    assert appmod.plan_playlist_start("/m", files, resume, shuffle=True) == (3, 42.0)


def test_shuffled_playlist_plays_every_song_once_then_reshuffles(player_factory, make_config,
                                                                 audio_files, fast_timing):
    folder, songs = audio_files("01.mp3", "02.mp3", "03.mp3", "04.mp3")
    cfg = make_config(mode="playlist", playlist_folder=folder, playlist_shuffle=True,
                      playlist_loop_mode="loop_playlist", fade_enabled=False)
    app, player, mp = player_factory(cfg)
    player.play(cfg)
    for n in range(1, 6):
        _wait_loaded(mp, n, player)
        mp.finish()
    _wait_loaded(mp, 6, player)
    first_round = mp.loads[:4]
    assert sorted(first_round) == sorted(songs)
    assert mp.loads[4] != mp.loads[3]                  # round 2 doesn't repeat the last song
    player.stop(wait=True, timeout=3)


def test_without_shuffle_the_playlist_plays_in_folder_order(player_factory, make_config,
                                                            audio_files, fast_timing):
    folder, songs = audio_files("01.mp3", "02.mp3", "03.mp3")
    cfg = make_config(mode="playlist", playlist_folder=folder, playlist_shuffle=False,
                      fade_enabled=False)
    app, player, mp = player_factory(cfg)
    player.play(cfg)
    _wait_loaded(mp, 1, player)
    assert mp.loads[0] == songs[0]                      # no shuffle: first song first
    mp.finish()
    _wait_loaded(mp, 2, player)
    assert mp.loads[1] == songs[1]
    player.stop(wait=True, timeout=3)


# ── fading out at the end of a file ──────────────────────────────────────────

def test_end_fade_factor_is_the_same_s_curve(appmod):
    from silenceplayer.player import end_fade_factor as f
    assert f(5.0, 2.0) == 1.0 and f(2.0, 2.0) == 1.0          # before the window
    assert f(0.0, 2.0) == 0.0 and f(-0.3, 2.0) == 0.0          # at (or past) the end
    assert f(1.0, 0.0) == 1.0                                  # no fade
    values = [f(2.0 - i * 0.02, 2.0) for i in range(101)]
    assert all(a >= b for a, b in zip(values, values[1:], strict=False))      # only goes down
    # The same curve as the other fades: half way down is -30 dB (of -60).
    from silenceplayer.player import fade_volume
    assert f(1.0, 2.0) == pytest.approx(fade_volume(100.0, 0.0, 0.5) / 100.0)


def _near_the_end(mp, seconds_left):
    with mp.lock:
        mp.position_ms = mp.length_ms - int(seconds_left * 1000)


def _falls_to_silence_while_playing(mp, timeout=3.0):
    assert wait_until(lambda: mp.volume == 0, timeout=timeout), mp.volumes[-10:]
    assert mp.is_playing(), "the fade must finish before the file does"


def test_playlist_song_fades_out_at_its_end_then_the_next_fades_in(
        player_factory, make_config, audio_files, fast_timing, monkeypatch, appmod):
    monkeypatch.setattr(appmod, "FADE_SECONDS", 0.3)
    folder, songs = audio_files("01.mp3", "02.mp3")
    c = make_config(mode="playlist", playlist_folder=folder, fade_enabled=True,
                    max_volume=80, playlist_loop_mode="loop_playlist")
    app, player, mp = player_factory(c)
    player.play(c)
    _wait_loaded(mp, 1, player)
    assert wait_until(lambda: mp.volume == 80)
    mark = len(mp.volumes)
    _near_the_end(mp, 0.8)
    _falls_to_silence_while_playing(mp)
    ending = mp.volumes[mark:]
    assert all(a >= b for a, b in zip(ending, ending[1:], strict=False)), ending
    assert len({v for v in ending if 0 < v < 80}) >= 5, f"not a fade: {ending}"
    assert player._end_info[1] == pytest.approx(0.3)            # the Fade setting
    mark = len(mp.volumes)
    mp.finish()
    _wait_loaded(mp, 2, player)
    assert mp.loads[1] != mp.loads[0]
    assert wait_until(lambda: mp.volume == 80)
    rising = mp.volumes[mark:]
    assert rising[0] == 0 and all(a <= b for a, b in zip(rising, rising[1:], strict=False)), rising
    player.stop(wait=True, timeout=3)


def test_single_loop_fades_out_and_back_in_the_same_length(
        player_factory, make_config, audio_files, fast_timing, monkeypatch, appmod):
    monkeypatch.setattr(appmod, "FADE_SECONDS", 0.25)
    folder, (rain,) = audio_files("rain.mp3")
    c = make_config(mode="single", mp3_path=rain, fade_enabled=True, max_volume=80,
                    single_loop_mode="loop")
    app, player, mp = player_factory(c)
    lengths = []
    real = player._ramp

    def spy(gen, target, secs, **kw):
        lengths.append((target, round(secs, 2)))
        return real(gen, target, secs, **kw)

    player._ramp = spy
    player.play(c)
    _wait_loaded(mp, 1, player)
    assert wait_until(lambda: mp.volume == 80)
    _near_the_end(mp, 0.6)
    _falls_to_silence_while_playing(mp)
    assert player._end_info[1] == pytest.approx(0.25)
    lengths.clear()
    mp.finish()
    _wait_loaded(mp, 2, player)
    assert mp.loads == [rain, rain]
    assert wait_until(lambda: mp.volume == 80)
    assert (80, 0.25) in lengths, lengths                      # fades back in, same length
    player.stop(wait=True, timeout=3)


def test_a_final_end_fades_as_long_as_the_start(player_factory, make_config,
                                                 audio_files, fast_timing, appmod):
    # Single on Stop: nothing follows, so the fade mirrors the fade-in (Fade setting).
    folder, (rain,) = audio_files("rain.mp3")
    c = make_config(mode="single", mp3_path=rain, fade_enabled=True, max_volume=80,
                    single_loop_mode="stop")
    app, player, mp = player_factory(c)
    player.play(c)
    _wait_loaded(mp, 1, player)
    assert wait_until(lambda: mp.volume == 80)
    assert wait_until(lambda: player._end_info is not None)
    assert player._end_info[1] == pytest.approx(appmod.FADE_SECONDS)
    _near_the_end(mp, 0.6)
    _falls_to_silence_while_playing(mp)
    mp.finish()
    _wait_finished(player)
    assert mp.loads == [rain]


def test_every_end_fades_as_long_as_the_start_whatever_the_loop_mode(
        player_factory, make_config, audio_files, fast_timing, monkeypatch, appmod):
    folder, songs = audio_files("01.mp3", "02.mp3")
    c = make_config(mode="playlist", playlist_folder=folder, fade_enabled=True,
                    max_volume=80, playlist_loop_mode="loop_playlist")
    app, player, mp = player_factory(c)
    player.play(c)
    _wait_loaded(mp, 1, player)
    for mode in ("loop_playlist", "stop", "loop_song"):
        app.config["playlist_loop_mode"] = mode
        assert wait_until(lambda: player._end_info is not None
                          and player._end_info[1] == pytest.approx(appmod.FADE_SECONDS))
    monkeypatch.setattr(appmod, "FADE_SECONDS", 0.5)        # the Fade setting decides
    assert wait_until(lambda: player._end_info[1] == pytest.approx(0.5))
    player.stop(wait=True, timeout=3)


def test_short_files_fade_for_at_most_a_third_of_their_length(
        player_factory, make_config, audio_files, fast_timing, monkeypatch, appmod):
    monkeypatch.setattr(appmod, "FADE_SECONDS", 2.0)
    folder, (rain,) = audio_files("rain.mp3")
    c = make_config(mode="single", mp3_path=rain, fade_enabled=True, max_volume=80)
    app, player, mp = player_factory(c)
    mp.length_ms = 1_500
    player.play(c)
    _wait_loaded(mp, 1, player)
    assert wait_until(lambda: player._end_info is not None)
    assert player._end_info[1] == pytest.approx(0.5)
    player.stop(wait=True, timeout=3)


def test_no_end_fade_when_fade_is_off(player_factory, make_config, audio_files,
                                      fast_timing, monkeypatch, appmod):
    monkeypatch.setattr(appmod, "FADE_SECONDS", 0.2)
    c, player, mp = _playing_single(player_factory, make_config, audio_files,
                                    max_volume=80, single_loop_mode="loop")
    assert wait_until(lambda: mp.volume == 80)
    mark = len(mp.volumes)
    _near_the_end(mp, 0.3)
    time.sleep(0.6)
    assert mp.volume == 80 and all(v == 80 for v in mp.volumes[mark:])
    mp.finish()
    _wait_loaded(mp, 2, player)
    assert wait_until(lambda: mp.volume == 80)
    assert all(v in (0, 80) for v in mp.volumes[mark:]), "the restart stays instant"
    player.stop(wait=True, timeout=3)


def test_seeking_back_from_the_end_brings_the_sound_back(
        player_factory, make_config, audio_files, fast_timing, monkeypatch, appmod):
    monkeypatch.setattr(appmod, "FADE_SECONDS", 0.5)
    folder, (rain,) = audio_files("rain.mp3")
    c = make_config(mode="single", mp3_path=rain, fade_enabled=True, max_volume=80)
    app, player, mp = player_factory(c)
    player.play(c)
    _wait_loaded(mp, 1, player)
    assert wait_until(lambda: mp.volume == 80)
    _near_the_end(mp, 0.35)
    assert wait_until(lambda: 0 < mp.volume < 60), mp.volumes[-10:]
    assert player.seek(10)
    assert wait_until(lambda: mp.volume == 80, timeout=2)
    time.sleep(0.2)
    assert mp.volume == 80 and player._end_factor == 1.0
    assert player.seek(mp.length_ms / 1000)                  # to the very end: quiet
    assert wait_until(lambda: player._end_factor < 0.5)
    player.stop(wait=True, timeout=3)


def test_end_fade_ignores_vlc_reporting_zero_near_the_end(
        player_factory, make_config, audio_files, fast_timing, monkeypatch, appmod):
    """Near the end of an Ogg file (Opus) VLC 3.0 reports position 0 while the
    last second still plays (measured). That must not cancel the fade: before
    the fix the sound jumped back to full for that last second."""
    monkeypatch.setattr(appmod, "FADE_SECONDS", 0.6)
    folder, (rain,) = audio_files("rain.opus")
    c = make_config(mode="single", mp3_path=rain, fade_enabled=True, max_volume=80,
                    single_loop_mode="loop")
    app, player, mp = player_factory(c)
    player.play(c)
    _wait_loaded(mp, 1, player)
    assert wait_until(lambda: mp.volume == 80)
    _near_the_end(mp, 0.5)
    assert wait_until(lambda: 0 < mp.volume < 40), mp.volumes[-10:]
    mark = len(mp.volumes)
    with mp.lock:
        mp.position_ms = 0                  # what VLC reports in the last second
    _falls_to_silence_while_playing(mp)
    after = mp.volumes[mark:]
    assert all(a >= b for a, b in zip(after, after[1:], strict=False)), after
    player.stop(wait=True, timeout=3)


# ── Single File: Loop / Stop switched while playing ──────────────────────────

def test_single_loop_switched_to_stop_while_playing_stops_at_the_end(
        player_factory, make_config, audio_files, fast_timing, monkeypatch, appmod):
    monkeypatch.setattr(appmod, "FADE_SECONDS", 0.2)
    folder, (rain,) = audio_files("rain.opus")
    c = make_config(mode="single", mp3_path=rain, fade_enabled=True, max_volume=80,
                    single_loop_mode="loop")
    app, player, mp = player_factory(c)
    player.play(c)
    _wait_loaded(mp, 1, player)
    assert wait_until(lambda: player._end_info is not None)
    app.config["single_loop_mode"] = "stop"         # the switch in the window
    mp.finish()
    _wait_finished(player)                           # the file doesn't start over
    assert mp.loads == [rain]


def test_single_stop_switched_to_loop_while_playing_starts_over(
        player_factory, make_config, audio_files, fast_timing, monkeypatch, appmod):
    monkeypatch.setattr(appmod, "FADE_SECONDS", 0.2)
    folder, (rain,) = audio_files("rain.opus")
    c = make_config(mode="single", mp3_path=rain, fade_enabled=True, max_volume=80,
                    single_loop_mode="stop")
    app, player, mp = player_factory(c)
    player.play(c)
    _wait_loaded(mp, 1, player)
    assert wait_until(lambda: player._end_info is not None)
    app.config["single_loop_mode"] = "loop"
    mp.finish()
    _wait_loaded(mp, 2, player)
    assert mp.loads == [rain, rain]
    assert player.playing
    player.stop(wait=True, timeout=3)


def test_shuffle_only_applies_with_loop_playlist(appmod):
    from silenceplayer.player import shuffle_applies
    assert shuffle_applies({"playlist_shuffle": True, "playlist_loop_mode": "loop_playlist"})
    assert shuffle_applies({"playlist_shuffle": True})                 # the default mode
    for mode in ("loop_song", "stop"):
        assert not shuffle_applies({"playlist_shuffle": True, "playlist_loop_mode": mode})
    assert not shuffle_applies({"playlist_shuffle": False, "playlist_loop_mode": "loop_playlist"})


def test_playlist_on_stop_starts_at_the_first_song_even_with_shuffle_on(
        player_factory, make_config, audio_files, fast_timing):
    folder, songs = audio_files(*[f"{i:02d}.mp3" for i in range(8)])
    for _ in range(4):                                  # a random start would show up
        c = make_config(mode="playlist", playlist_folder=folder, playlist_shuffle=True,
                        playlist_loop_mode="stop")
        app, player, mp = player_factory(c)
        player.play(c)
        _wait_loaded(mp, 1, player)
        assert mp.loads[0] == songs[0]
        player.stop(wait=True, timeout=3)
