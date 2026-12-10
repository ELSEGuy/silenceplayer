"""Ambient playback with VLC: fades, ducking, playlists and resume.
"""
from __future__ import annotations

import logging
import math
import os
import threading
import time
from typing import NamedTuple

from .config import NO_FADE_SECONDS, fade_seconds, runtime_settings
from .logs import log, log_throttled
from .paths import BUNDLE_DIR
from .sources import (
    SUPPORTED_LABEL,
    PlaylistOrder,
    ResumeState,
    collect_playlist,
    plan_playlist_start,
    plan_single_start,
    validate_ambient_source,
)
from .winaudio import list_sessions

# Use the VLC that ships with Silence Player, never one installed on the PC.
# python-vlc reads these two settings when it is imported, so they come first.
os.environ["PYTHON_VLC_LIB_PATH"] = os.path.join(BUNDLE_DIR, "libvlc.dll")
os.environ["PYTHON_VLC_MODULE_PATH"] = os.path.join(BUNDLE_DIR, "plugins")

import vlc  # noqa: E402

# ── fade curve ───────────────────────────────────────────────────────────────
#
# Every volume change follows an S-curve in decibels (a raised cosine in the
# log domain): hearing is roughly logarithmic, so equal steps in dB sound like
# equal steps, and the S shape starts and arrives with zero slope (no jump at
# the start, no audible "landing" at the end). A fade to or from silence runs
# to FADE_RANGE_DB below the louder end (about the threshold of silence) and
# only then to exact 0.
#
# Volumes here are on VLC's 0-100 scale, which Windows (and VLC) turn into
# amplitude = (volume / 100) ** 3, i.e. 60 dB per decade of the volume value.

FADE_RANGE_DB = 60.0


def volume_to_db(vol):
    """dB (amplitude, 0 = full) of a 0-100 volume; None for silence."""
    return 60.0 * math.log10(vol / 100.0) if vol > 0 else None


def db_to_volume(db):
    return 100.0 * 10 ** (db / 60.0)


def fade_volume(begin, target, x):
    """Volume at fraction `x` (0-1) of a fade from `begin` to `target`."""
    if x >= 1.0:
        return float(target)
    if x <= 0.0 or begin == target:
        return float(begin)
    g0, g1 = volume_to_db(begin), volume_to_db(target)
    if g0 is None and g1 is None:
        return 0.0
    if g0 is None:
        g0 = g1 - FADE_RANGE_DB
    if g1 is None:
        g1 = g0 - FADE_RANGE_DB
    s = (1.0 - math.cos(math.pi * x)) / 2.0
    return db_to_volume(g0 + (g1 - g0) * s)


def end_fade_factor(remaining, secs):
    """End-of-file fade layer with `remaining` seconds left of a `secs` long
    fade: the same S-curve, from 1 (no effect) down to 0 at the end."""
    if secs <= 0 or remaining >= secs:
        return 1.0
    return fade_volume(100.0, 0.0, 1.0 - max(0.0, remaining) / secs) / 100.0


class _SessionVolume:
    """Sets this process's own volume in the Windows mixer (ISimpleAudioVolume).

    Why not VLC's audio_set_volume()? VLC 3.0 doesn't apply a volume change
    immediately: it needs the audio output lock (aout_VolumeSet), and while
    the WASAPI output waits for buffer space it holds that lock and sleeps for
    half the buffer length (wasapi.c). Requests made meanwhile pile up and
    only the last one is applied when the lock is released. A 2 s fade then
    plays as a few big jumps (GitHub issue #2: seen with .opus files).

    VLC's Windows output ends up changing this same control (mmdevice.c,
    with level = volume³), so calling it directly gives identical loudness,
    applied instantly. Falls back to VLC when the session can't be found
    (before the first stream exists, or if pycaw fails).

    The control belongs to the audio session on one output device. When
    Windows' output device is switched, VLC moves its stream to the new device
    and that is a new session, while the old control still accepts volume
    changes without an error. So the sessions are looked up again regularly
    (set() and sync()) and a session that shows up is given the current level.
    """

    LOOKUP_INTERVAL = 0.1       # never look up more often than this
    REFRESH_SECONDS = 1.0       # set() looks the sessions up again after this long
    SYNC_SECONDS = 2.0          # sync() looks them up this often

    def __init__(self, pid=None, sessions_source=None):
        self._pid = pid or os.getpid()
        self._sessions_source = sessions_source or (lambda: list_sessions())
        self._controls = []
        self._known = set()               # identifiers of the sessions in _controls
        self._level = None                # last level given (0-1), None before the first
        self._last_lookup = float("-inf")
        self._last_sync = float("-inf")
        self._lock = threading.Lock()

    def refresh(self):
        """The audio stream was (re)opened: look the sessions up again now."""
        with self._lock:
            self._last_lookup = float("-inf")
            self._lookup_locked()

    def sync(self):
        """Called regularly while playing: if the sound moved to another output
        device (a new session), give that session the current volume, so a
        ducked or quiet level doesn't jump back to full when nothing is
        changing the volume."""
        now = time.monotonic()
        with self._lock:
            if now - self._last_sync < self.SYNC_SECONDS:
                return
            self._last_sync = now
            self._lookup_locked()

    @staticmethod
    def _session_key(session, index):
        try:
            return session.InstanceIdentifier       # includes the output device
        except Exception:
            return ("position", index)

    def _lookup_locked(self, apply_level=True):
        now = time.monotonic()
        if now - self._last_lookup < self.LOOKUP_INTERVAL:
            return
        self._last_lookup = now
        found = {}
        try:
            for session in self._sessions_source():
                try:
                    if session.ProcessId == self._pid:
                        found[self._session_key(session, len(found))] = session.SimpleAudioVolume
                except Exception:
                    continue
        except Exception:
            # Couldn't look: keep what we have rather than lose a working control.
            log_throttled("session_volume_lookup", logging.WARNING,
                          "Could not list audio sessions for volume control", exc_info=True)
            return
        if found and not self._controls:
            log.info("Using Windows mixer volume for fades (%d session%s)",
                     len(found), "s" if len(found) != 1 else "")
        elif set(found) - self._known and self._known:
            log.info("Audio output changed; mixer volume now follows %d session%s",
                     len(found), "s" if len(found) != 1 else "")
        for key, control in found.items():
            if apply_level and key not in self._known and self._level is not None:
                try:
                    control.SetMasterVolume(self._level, None)
                except Exception:
                    log_throttled("session_volume_set", logging.WARNING,
                                  "Setting Windows mixer volume failed", exc_info=True)
        self._known = set(found)
        self._controls = list(found.values())

    def set(self, percent):
        """Set volume (0-100, VLC scale). Returns False if not possible right now."""
        level = max(0.0, min(1.0, percent / 100.0)) ** 3
        with self._lock:
            self._level = level
            if not self._controls or time.monotonic() - self._last_lookup >= self.REFRESH_SECONDS:
                self._lookup_locked(apply_level=False)      # the loop below sets every control
            if not self._controls:
                return False
            try:
                for control in self._controls:
                    control.SetMasterVolume(level, None)
                return True
            except Exception:
                log_throttled("session_volume_set", logging.WARNING,
                              "Setting Windows mixer volume failed; using VLC volume",
                              exc_info=True)
                self._controls = []
                self._known = set()
                return False


class TrackInfo(NamedTuple):
    path: str
    position: float | None = None
    length: float | None = None
    paused: bool = False


class _PlaybackSession:
    """One play() call. Owns the VLC player from start until its thread exits."""

    def __init__(self, mode, source):
        self.mode = mode
        self.source = source
        self.stop_event = threading.Event()   # set by stop(); never cleared
        self.track_started = threading.Event()
        self.ever_started = False
        self.finished = False
        self.thread = None
        self.current_path = None
        self.current_index = 0
        self.pending_pos = 0.0                # start position of the track being loaded
        self.error = None
        self.paused = False                   # paused by the user (tray menu)
        self.switch_to = None                 # single mode: file picked while playing
        self.jumped_to = None                 # (ms, when) of a seek, for the end fade


class AmbientPlayer:
    """VLC playback with fades, ducking and resume.

    Threading rules:
      - Each play() creates a session with its own stop Event and thread. A
        new session waits for the previous session's thread (and its fade-out)
        to finish before touching VLC, so two sessions never drive it at once.
      - stop() never blocks: it records the resume point and signals the
        session, whose own thread fades out and stops VLC.
      - Every volume change (fade in/out, duck, unduck) takes a new ramp
        generation; an older ramp sees the generation change and stops, so
        fades can't fight each other.
    """

    # Fade lengths. The start of the ambient sound uses the Fade setting
    # (config.FADE_SECONDS, 4 s); with Fade off these are all instant except
    # the duck, pause and seek, which never jump.
    STOP_FADE_SECONDS  = 1.0    # stopping: another app wants to be heard
    UNDUCK_SECONDS     = 3.0    # back up after a duck: slower than going down
    TRACK_FADE_SECONDS = 2.0    # the next song of a playlist
    STEP_SECONDS       = 0.02   # the volume is updated 50 times a second
    DUCK_STEPS        = 20
    DUCK_STEP_SECONDS = 0.05    # duck: DUCK_STEPS x DUCK_STEP_SECONDS = 1 s
    LOAD_TIMEOUT      = 5.0
    AUDIO_START_TIMEOUT = 3.0   # max wait for sound to actually begin before fading in
    POLL_SECONDS      = 0.3

    def __init__(self, app):
        self.app = app
        self._lock = threading.RLock()
        self._session = None
        self._ramp_gen = 0
        self._resume = None
        self._applied_vol = 0.0     # last volume we gave VLC
        self._seek_to = None        # where a seek jumps once its dip has faded out
        # End-of-file fade: a second volume layer, on top of every other fade,
        # that brings the sound down over the file's last seconds (see
        # _wait_for_track_end). 1.0 = no effect.
        self._end_factor = 1.0
        self._end_info = None       # (length ms, fade s) of the file now playing
        self._target_vol = 0        # where volume should settle (max or ducked)
        self._closed = False
        self.last_error = None
        self.vlc_instance = vlc.Instance("--quiet", "--no-video")
        if self.vlc_instance is None:
            raise RuntimeError("VLC could not be initialised. libvlc.dll or the "
                               "plugins folder may be missing or incomplete.")
        self.media_player = self.vlc_instance.media_player_new()
        self._session_volume = _SessionVolume()

    # ── state ──

    @property
    def playing(self):
        with self._lock:
            s = self._session
            return s is not None and not s.finished and not s.stop_event.is_set()

    def track_info(self):
        """(path, position_s, length_s) of what is playing, or None. Times are
        None until VLC knows them."""
        with self._lock:
            s = self._session
            if s is None:
                return None
            path, started = s.current_path, s.track_started.is_set()
        pos = length = None
        if started:
            try:
                ms = self.media_player.get_time()
                pos = ms / 1000.0 if ms is not None and ms >= 0 else None
                ms = self.media_player.get_length()
                length = ms / 1000.0 if ms is not None and ms > 0 else None
            except Exception:
                log_throttled("vlc_track_info", logging.DEBUG, "VLC time query failed",
                              exc_info=True, interval=300)
        return TrackInfo(path, pos, length, self.paused)

    @property
    def audible(self):
        """True while our sound may still be coming out, including the fade-out
        after stop() (the session ends only once the fade is over). Not while
        paused."""
        with self._lock:
            return self._session is not None and not self._session.paused

    @property
    def paused(self):
        with self._lock:
            return self._session is not None and self._session.paused

    # ── user controls (Now playing card) ──

    PAUSE_FADE_SECONDS = 0.2    # pause: quick but no click
    RESUME_FADE_SECONDS = 0.1
    SEEK_FADE_SECONDS = (0.15, 0.1)   # out before the jump, in after it
    LEVEL_SECONDS = 0.25

    def _controllable(self):
        """The session the controls act on, if a track is playing (or paused)."""
        s = self._session
        if s is None or s.finished or s.stop_event.is_set() or not s.track_started.is_set():
            return None
        return s

    def pause(self):
        """Fade out quickly and pause. Returns True if it paused."""
        with self._lock:
            s = self._controllable()
            if s is None or s.paused:
                return False
            s.paused = True
            gen = self._new_ramp()
        log.info("Paused by the user")

        def run():
            if self._ramp(gen, 0, self.PAUSE_FADE_SECONDS, abort_event=s.stop_event):
                with self._lock:
                    if s.paused and not s.stop_event.is_set():
                        try:
                            self.media_player.set_pause(1)
                        except Exception:
                            log.warning("VLC pause failed", exc_info=True)
        threading.Thread(target=run, daemon=True, name="Pause").start()
        return True

    def resume(self):
        """Resume after pause() and fade back to the current level."""
        with self._lock:
            s = self._controllable()
            if s is None or not s.paused:
                return False
            s.paused = False
            gen = self._new_ramp()
            self._set_volume(0)
            try:
                self.media_player.set_pause(0)
            except Exception:
                log.warning("VLC resume failed", exc_info=True)
            target = self._target_vol
        log.info("Resumed by the user")
        threading.Thread(target=self._ramp, args=(gen, target, self.RESUME_FADE_SECONDS),
                         kwargs={"abort_event": s.stop_event, "start": 0},
                         daemon=True, name="Resume").start()
        return True

    def toggle_pause(self):
        return self.resume() if self.paused else self.pause()

    def seek(self, seconds):
        """Jump to `seconds` in the current track (clamped). Returns True if it
        did. While audible, the sound dips out for a moment around the jump (as
        Spotify does) instead of cutting from one spot to the other."""
        with self._lock:
            s = self._controllable()
            if s is None:
                return False
            try:
                length_ms = self.media_player.get_length() or 0
                ms = max(0, int(seconds * 1000))
                if length_ms > 0:
                    ms = min(ms, max(0, length_ms - 500))
            except Exception:
                log.warning("VLC seek failed", exc_info=True)
                return False
            if s.paused or self._applied_vol <= 0:
                return self._jump(ms)
            self._seek_to = ms
            gen = self._new_ramp()
        threading.Thread(target=self._seek_with_dip, args=(s, gen),
                         daemon=True, name="Seek").start()
        return True

    def _jump(self, ms):
        try:
            self.media_player.set_time(ms)
        except Exception:
            log.warning("VLC seek failed", exc_info=True)
            return False
        # The end fade follows the new position at once (we're silent now).
        s = self._session
        if s is not None:
            s.jumped_to = (ms, time.monotonic())
        if self._end_info is not None:
            length, secs = self._end_info
            remaining = (length - ms) / 1000.0
            self._set_end_factor(end_fade_factor(remaining, secs)
                                 if secs > 0 and remaining <= secs else 1.0)
        return True

    def _seek_with_dip(self, s, gen):
        out_secs, in_secs = self.SEEK_FADE_SECONDS
        faded = self._ramp(gen, 0, out_secs, abort_event=s.stop_event)
        with self._lock:
            ms, self._seek_to = self._seek_to, None
            if s.stop_event.is_set():
                return
            if ms is not None:          # (a newer seek may already have jumped)
                self._jump(ms)
            if not faded or gen != self._ramp_gen:
                return                  # a newer seek, a pause or a duck took over
            gen = self._new_ramp()
            target = self._target_vol
        self._ramp(gen, target, in_secs, abort_event=s.stop_event, start=0)

    def set_level(self, target_vol):
        """Change the volume now (Max Volume or duck level changed while playing).
        While paused only the level to resume at changes."""
        with self._lock:
            s = self._controllable()
            if s is None:
                if self._session is not None:
                    self._target_vol = max(0, min(100, target_vol))
                return
            if s.paused:
                self._target_vol = max(0, min(100, target_vol))
                return
        self._start_level_ramp(target_vol, self.LEVEL_SECONDS, "level")

    SWITCH_FADE_SECONDS = 1.0   # fade out, then in, when the file is changed

    def switch_single(self, path):
        """Single File mode: the user picked another file while the sound is
        playing, ducked or paused. The current file fades out and the new one
        fades in to the level in use (paused stays paused). Returns True if a
        switch was started."""
        with self._lock:
            s = self._session
            if (s is None or s.mode != "single" or s.finished
                    or s.stop_event.is_set() or self._closed):
                return False
            if path == (s.switch_to or s.current_path):
                return False
            s.switch_to = path
            s.source = path          # the resume point now belongs to this file
        log.info("Switching ambient file to %s", os.path.basename(path))
        return True

    def _switch_fade_secs(self):
        return min(self._get_fade_secs(), self.SWITCH_FADE_SECONDS)

    @property
    def resume_state(self):
        with self._lock:
            return self._resume

    def _get_fade_secs(self):
        """Fade-in when the ambient sound starts (the Fade setting)."""
        return fade_seconds(self.app.config)

    def _fade_or_instant(self, secs):
        """`secs`, or no fade when the Fade setting is off."""
        return secs if self.app.config.get("fade_enabled", True) is not False else NO_FADE_SECONDS

    # ── VLC helpers ──

    def _set_volume(self, vol_percent):
        # Kept as a float for the Windows mixer, which takes any level: whole
        # percent steps would be up to 1 dB apart in the middle of a fade.
        vol = max(0.0, min(100.0, float(vol_percent)))
        self._applied_vol = vol
        self._output(vol * self._end_factor)

    def _set_end_factor(self, factor):
        """The end-of-file fade layer (0-1, on the volume scale: multiplying
        the volume adds the factor's dB). Caller holds the lock."""
        if factor != self._end_factor:
            self._end_factor = factor
            self._output(self._applied_vol * factor)

    def _output(self, vol):
        if self._session_volume.set(vol):
            return
        try:
            self.media_player.audio_set_volume(int(round(vol)))
        except Exception:
            log_throttled("vlc_volume", logging.WARNING, "VLC audio_set_volume failed",
                          exc_info=True)

    def _is_playing(self):
        try:
            return bool(self.media_player.is_playing())
        except Exception:
            log_throttled("vlc_is_playing", logging.WARNING, "VLC is_playing failed",
                          exc_info=True)
            return False

    def _media_stop(self):
        try:
            self.media_player.stop()
        except Exception:
            log.warning("VLC stop failed", exc_info=True)

    # ── volume ramps ──

    def _new_ramp(self):
        with self._lock:
            self._ramp_gen += 1
            return self._ramp_gen

    def _ramp(self, gen, target, secs, abort_event=None, start=None,
              stop_when_not_playing=False):
        """Move volume to `target` over `secs` along the fade curve
        (fade_volume), updating every STEP_SECONDS. Returns False if
        superseded/aborted."""
        with self._lock:
            begin = self._applied_vol if start is None else start
        steps = max(1, round(secs / self.STEP_SECONDS)) if secs > 0 else 1
        step_time = secs / steps if secs > 0 else 0.0
        t0 = time.monotonic()
        for i in range(1, steps + 1):
            with self._lock:
                if gen != self._ramp_gen:
                    return False
                if abort_event is not None and abort_event.is_set():
                    return False
                if stop_when_not_playing and not self._is_playing():
                    return True
                self._set_volume(fade_volume(begin, target, i / steps))
            if step_time > 0 and i < steps:
                # Step i+1 is due at t0 + i * step_time: timed on the clock, so
                # slow steps don't stretch the fade.
                time.sleep(max(0.0, t0 + i * step_time - time.monotonic()))
        return True

    def _start_level_ramp(self, target_vol, secs, what):
        with self._lock:
            s = self._session
            if s is None or s.finished or s.stop_event.is_set():
                return
            self._target_vol = max(0, min(100, target_vol))
            if not s.track_started.is_set():
                return   # the track's fade-in will go to the new target
            if s.paused:
                return   # resume() fades to the new target
            gen = self._new_ramp()
        threading.Thread(target=self._ramp,
                         args=(gen, target_vol, secs),
                         kwargs={"abort_event": s.stop_event},
                         daemon=True, name=f"Volume-{what}").start()

    def duck(self, target_vol):
        self._start_level_ramp(target_vol, self.DUCK_STEPS * self.DUCK_STEP_SECONDS, "duck")

    def unduck(self, target_vol):
        self._start_level_ramp(target_vol, self._fade_or_instant(self.UNDUCK_SECONDS), "unduck")

    # ── play / stop ──

    def play(self, config):
        """Start playback in the background. Returns False if nothing can be played."""
        with self._lock:
            if self._closed:
                return False
            if self.playing:
                return True

        # File-system checks happen outside the lock: a slow network folder
        # must not stall a stop() coming from the UI.
        mode = config.get("mode", "single")
        error = validate_ambient_source(config)
        files = []
        if error is None and mode == "playlist":
            files = collect_playlist(config["playlist_folder"])
            if not files:
                error = f"The playlist folder doesn't contain any supported audio files ({SUPPORTED_LABEL})."
        if error:
            self.last_error = error.replace("\n", " ")
            log.warning("Cannot start ambient: %s", self.last_error)
            self.app.set_status(self.last_error)
            return False

        with self._lock:
            if self._closed:
                return False
            if self.playing:
                return True
            resume, self._resume = self._resume, None
            max_vol = runtime_settings(config).max_vol
            if mode == "single":
                path = config["mp3_path"]
                s = _PlaybackSession("single", path)
                start_pos = plan_single_start(path, resume)
                s.current_path, s.current_index, s.pending_pos = path, 0, start_pos
                target, args = self._run_single, (s, path, max_vol)
            else:
                folder = config["playlist_folder"]
                s = _PlaybackSession("playlist", folder)
                index, start_pos = plan_playlist_start(
                    folder, files, resume, shuffle=config.get("playlist_shuffle") is True)
                s.current_path, s.current_index, s.pending_pos = files[index], index, start_pos
                target, args = self._run_playlist, (s, files, index, start_pos, max_vol)

            if resume is not None:
                log.info("Resume point %s @ %.1fs → starting %s @ %.1fs",
                         os.path.basename(resume.path or "?"), resume.position,
                         os.path.basename(s.current_path), s.pending_pos)

            previous = self._session.thread if self._session is not None else None
            self.last_error = None
            self._session = s
            s.thread = threading.Thread(target=self._run_session,
                                        args=(s, previous, target, args),
                                        daemon=True, name="AmbientPlayback")
            s.thread.start()
            return True

    def stop(self, wait=False, timeout=None):
        """Stop playback with a fade-out. Never blocks unless wait=True."""
        with self._lock:
            s = self._session
            if s is None:
                return
            if not s.finished and not s.stop_event.is_set():
                self._resume = self._capture_resume(s)
                log.info("Stopping ambient; resume point %s @ %.1fs",
                         os.path.basename(self._resume.path or "?"), self._resume.position)
                s.stop_event.set()
                if s.ever_started:
                    # Cancel this session's duck/unduck now. (If it never touched
                    # VLC, a previous session may still be fading out; leave it.)
                    self._new_ramp()
            thread = s.thread
        if wait and thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def shutdown(self, timeout=None):
        """Stop (with fade), wait for the playback thread, release VLC."""
        if timeout is None:
            timeout = self._get_fade_secs() + self.LOAD_TIMEOUT + 2.0
        self.stop(wait=True, timeout=timeout)
        with self._lock:
            self._closed = True
        try:
            self.media_player.stop()
            self.media_player.release()
            self.vlc_instance.release()
        except Exception:
            log.warning("Releasing VLC failed", exc_info=True)

    def _capture_resume(self, s):
        pos = s.pending_pos
        if s.track_started.is_set():
            try:
                ms = self.media_player.get_time()
                if ms is not None and ms >= 0:
                    pos = ms / 1000.0
            except Exception:
                log.warning("VLC get_time failed; resuming at track start", exc_info=True)
        return ResumeState(s.mode, s.source, s.current_path, s.current_index, float(pos))

    # ── session thread ──

    def _run_session(self, s, previous, target, args):
        try:
            if previous is not None and previous.is_alive():
                previous.join(self._get_fade_secs() + self.LOAD_TIMEOUT + 2.0)
                if previous.is_alive():
                    log.error("Previous playback thread is stuck; starting anyway")
            if not s.stop_event.is_set():
                target(*args)
        except Exception as e:
            log.exception("Playback error")
            s.error = f"Playback error: {e}"
            self.app.set_status(s.error)
        finally:
            try:
                if s.ever_started:
                    if s.stop_event.is_set():
                        gen = self._new_ramp()
                        self._ramp(gen, 0, self._fade_or_instant(self.STOP_FADE_SECONDS),
                                   stop_when_not_playing=True)
                    self._media_stop()
            except Exception:
                log.exception("Error while stopping playback")
                self._media_stop()
            with self._lock:
                s.finished = True
                if s.error:
                    self.last_error = s.error
                if self._session is s:
                    self._session = None

    def _load_and_play(self, s, path, start_pos=0.0, wait_for_audio=False):
        """Load `path` and wait until VLC is actually playing it.

        With wait_for_audio, also wait until sound really comes out (see
        _wait_for_audio_start) while holding the volume at 0.
        """
        if not os.path.isfile(path):
            log.warning("Audio file missing: %s", path)
            return False
        with self._lock:
            s.ever_started = True   # from here on this session must stop VLC on exit
        media = self.vlc_instance.media_new(path)
        self.media_player.set_media(media)
        try:
            media.release()   # the player keeps its own reference
        except Exception:
            pass
        t_play = time.monotonic()
        self.media_player.play()

        deadline = time.monotonic() + self.LOAD_TIMEOUT
        while not self._is_playing():
            if s.stop_event.wait(0.1):
                return False
            try:
                state = self.media_player.get_state()
            except Exception:
                state = None
            if state == vlc.State.Error:
                log.warning("VLC could not play %s", path)
                return False
            if time.monotonic() > deadline:
                log.warning("VLC did not start %s within %.0fs (state %s)",
                            path, self.LOAD_TIMEOUT, state)
                return False

        if start_pos > 0.5:
            try:
                length_ms = self.media_player.get_length()
            except Exception:
                length_ms = -1
            if length_ms and length_ms > 0 and start_pos * 1000 >= length_ms - 1000:
                log.info("Resume point %.1fs is past the end of %s; starting from 0",
                         start_pos, os.path.basename(path))
            else:
                self.media_player.set_time(int(start_pos * 1000))
        t_playing = time.monotonic()
        if wait_for_audio:
            if not self._wait_for_audio_start(s):
                return False
            log.info("Started %s: VLC 'playing' after %.0f ms, sound after %.0f ms",
                     os.path.basename(path), (t_playing - t_play) * 1000,
                     (time.monotonic() - t_play) * 1000)
        return True

    def _wait_for_audio_start(self, s):
        """Wait until VLC's playback clock starts moving, i.e. sound is coming out.

        VLC reports "playing" well before the first audio is heard: about
        270 ms for MP3 and about 830 ms for Opus (measured with VLC 3.0), plus
        the time Windows needs to open the audio device the first time. A
        fade-in started at "playing" is therefore partly spent in silence and
        the sound then jumps in at a high volume (GitHub issue #2). After a
        seek, get_time() reports the target at once and only counts up once
        audio really plays, so "moved past its first value" works for both.
        Holds the mixer volume at 0 meanwhile, in case VLC re-applies an older
        volume when it opens the audio output.
        """
        try:
            baseline = max(0, self.media_player.get_time() or 0)
        except Exception:
            return True
        deadline = time.monotonic() + self.AUDIO_START_TIMEOUT
        while time.monotonic() < deadline:
            if s.stop_event.wait(0.01):
                return False
            # Mixer session only: a VLC volume request made now could be
            # deferred by VLC and land in the middle of the fade (see
            # _SessionVolume). VLC itself was set to 0 before play().
            self._session_volume.set(0)
            try:
                if (self.media_player.get_time() or 0) > baseline:
                    # The audio stream (and its mixer session) exists now.
                    self._session_volume.refresh()
                    self._session_volume.set(0)
                    return True
            except Exception:
                return True
        log.info("Playback clock didn't start within %.1fs; fading in anyway",
                 self.AUDIO_START_TIMEOUT)
        return True

    def _start_track(self, s, path, start_pos, index, fade, fade_secs=None):
        with self._lock:
            if s.stop_event.is_set():
                return False
            s.track_started.clear()
            s.current_path, s.current_index, s.pending_pos = path, index, start_pos
            self._new_ramp()
            self._end_factor, self._end_info = 1.0, None     # a new file: no end fade yet
            # Start silent when fading in (no blip at the old volume).
            self._set_volume(0 if fade else self._target_vol)
        if not self._load_and_play(s, path, start_pos, wait_for_audio=fade):
            return False
        with self._lock:
            if s.stop_event.is_set():
                return False        # the session thread fades out and stops VLC
            s.track_started.set()
            if not fade:
                self._set_volume(self._target_vol)
                return True
            gen = self._new_ramp()
            target = self._target_vol
        self._ramp(gen, target, self._get_fade_secs() if fade_secs is None else fade_secs,
                   abort_event=s.stop_event, start=0)
        return not s.stop_event.is_set()

    def _wait_for_track_end(self, s, end_fade=None):
        """Wait for the file to finish, fading it out over its last seconds.

        `end_fade()` gives the fade length (0 = none); it is asked again as the
        end comes near, so a loop mode changed meanwhile counts. The position
        runs on a clock between VLC's position updates (which are coarse: every
        0.3 s, and only every second for Opus), so the fade is as smooth as the
        others. VLC is followed forward only: near the end of an Ogg file (Opus)
        it reports 0 while the last second still plays (measured, VLC 3.0), so
        a position going back is not believed. Our own seeks re-anchor it (_jump).
        A paused track is not finished: VLC reports "not playing" while paused.
        Also returns when the user picks another file (switch_single)."""
        pos = vlc_seen = secs = None
        at = time.monotonic()
        while (not s.stop_event.is_set() and s.switch_to is None
               and (self._is_playing() or s.paused)):
            self._session_volume.sync()
            now = time.monotonic()
            if s.paused or end_fade is None:
                at = now                       # paused: the position doesn't move
                s.stop_event.wait(self.SWITCH_POLL_SECONDS if s.paused else self.POLL_SECONDS)
                continue
            with self._lock:
                try:
                    length = self.media_player.get_length() or 0
                    vlc_ms = self.media_player.get_time()
                except Exception:
                    length, vlc_ms = 0, None
                jumped, s.jumped_to = s.jumped_to, None
            if length <= 0 or vlc_ms is None or vlc_ms < 0:
                s.stop_event.wait(self.POLL_SECONDS)       # length not known (yet)
                continue
            if jumped is not None:
                jump_ms, jump_at = jumped
                pos = jump_ms + (now - jump_at) * 1000.0  # VLC plays on from the seek
            elif pos is None:
                pos = vlc_ms
            else:
                pos += (now - at) * 1000.0
                if vlc_ms != vlc_seen and vlc_ms > pos:
                    pos = vlc_ms                           # VLC is ahead: follow it
            vlc_seen, at = vlc_ms, now
            remaining = (length - pos) / 1000.0
            if secs is None or remaining > secs + 1.0:
                # Decided as the end comes near; at most a third of the file.
                secs = min(max(0.0, end_fade()), length / 3000.0)
            in_window = secs > 0 and remaining <= secs
            with self._lock:
                self._end_info = (length, secs)
                self._set_end_factor(end_fade_factor(remaining, secs) if in_window else 1.0)
            if in_window:
                wait = self.STEP_SECONDS
            else:
                wait = max(self.STEP_SECONDS, min(self.POLL_SECONDS, remaining - secs - 0.05))
            s.stop_event.wait(wait)

    def _end_fade_secs(self, another_play_follows):
        """Length of the fade at the end of a file: between two plays (the next
        song, or the file starting over) the same as the next play's fade-in;
        when playback ends for good, the same as the fade-in at the start."""
        if self.app.config.get("fade_enabled", True) is False:
            return 0.0
        return self.TRACK_FADE_SECONDS if another_play_follows else self._get_fade_secs()

    SWITCH_POLL_SECONDS = 0.1

    def _switch_track(self, s, path):
        """Fade the current file out and start `path` (see switch_single)."""
        secs = self._switch_fade_secs()
        for _ in range(5):
            with self._lock:
                if s.paused or not s.track_started.is_set():
                    break
                gen = self._new_ramp()
            # A duck or a volume change during the fade takes over the ramp:
            # take it back and keep fading out (the new level is kept for later).
            if self._ramp(gen, 0, secs, abort_event=s.stop_event):
                break
            if s.stop_event.is_set():
                break
        if s.stop_event.is_set():
            return True              # stopped meanwhile: the session ends normally
        with self._lock:
            paused = s.paused        # the user may have paused during the fade
        if paused:
            return self._start_paused_track(s, path)
        return self._start_track(s, path, 0.0, 0, fade=True, fade_secs=secs)

    def _start_paused_track(self, s, path):
        """Load `path` silently and leave it paused at the start; resume() plays it."""
        with self._lock:
            s.track_started.clear()
            s.current_path, s.current_index, s.pending_pos = path, 0, 0.0
            self._new_ramp()
            self._set_volume(0)
        if not self._load_and_play(s, path, 0.0, wait_for_audio=False):
            return False
        with self._lock:
            if s.stop_event.is_set():
                return False
            try:
                self.media_player.set_pause(1)
            except Exception:
                log.warning("VLC pause failed", exc_info=True)
            # (resume() is ignored until track_started is set, so still paused)
            s.track_started.set()
        return True

    def _run_single(self, s, path, max_vol):
        def loops():
            """Loop or Stop, read live: switching it while playing applies to
            this play's end (the playlist's loop mode works the same way)."""
            return self.app.config.get("single_loop_mode", "loop") != "stop"

        with self._lock:
            self._target_vol = max_vol
        if not self._start_track(s, path, s.pending_pos, 0, fade=True):
            if not s.stop_event.is_set():
                s.error = f"Could not play {os.path.basename(path)}."
                self.app.set_status(s.error)
            return
        while not s.stop_event.is_set():
            self._wait_for_track_end(s, lambda: self._end_fade_secs(loops()))
            if s.stop_event.is_set():
                return
            with self._lock:
                new_path, s.switch_to = s.switch_to, None
            if new_path is not None:
                path = new_path
                if not self._switch_track(s, path):
                    if not s.stop_event.is_set():
                        s.error = f"Could not play {os.path.basename(path)}."
                        self.app.set_status(s.error)
                    return
                continue
            if not loops():
                return
            # Starting over: fades back in as long as the end faded out.
            with self._lock:
                info = self._end_info
            restart_fade = info[1] if info is not None else self._end_fade_secs(True)
            if not self._start_track(s, path, 0.0, 0, fade=restart_fade > 0,
                                     fade_secs=restart_fade or None):
                if not s.stop_event.is_set():
                    s.error = f"Could not play {os.path.basename(path)} — the file may have been moved or deleted."
                    self.app.set_status(s.error)
                return

    def _run_playlist(self, s, files, index, start_pos, max_vol):
        with self._lock:
            self._target_vol = max_vol
        order = PlaylistOrder(len(files))
        last = index
        failures = 0
        first = True                # the start of the ambient sound: the Fade setting
        while not s.stop_event.is_set():
            loop_mode = self.app.config.get("playlist_loop_mode", "loop_playlist")
            if index is None:                       # the end of the playlist
                if loop_mode == "loop_playlist":
                    index = order.new_round(last, self._shuffle())
                else:
                    return
            last = index
            path = files[index]
            self.app.set_status(f"Playing: {os.path.basename(path)}")
            fade_secs = None if first else self._fade_or_instant(self.TRACK_FADE_SECONDS)
            first = False
            if not self._start_track(s, path, start_pos, index, fade=True, fade_secs=fade_secs):
                if s.stop_event.is_set():
                    return
                failures += 1
                if failures >= len(files):
                    s.error = "None of the files in the playlist could be played."
                    self.app.set_status(s.error)
                    return
                index = order.next(index, self._shuffle())
                start_pos = 0.0
                continue
            failures = 0
            start_pos = 0.0
            self._wait_for_track_end(s, lambda: self._end_fade_secs(
                self.app.config.get("playlist_loop_mode", "loop_playlist") != "stop"))
            if s.stop_event.is_set():
                return
            current_mode = self.app.config.get("playlist_loop_mode", "loop_playlist")
            if current_mode == "loop_song":
                continue            # same index: the next iteration loads it once
            if current_mode == "stop":
                return
            index = order.next(index, self._shuffle())

    def _shuffle(self):
        """Shuffle is read before every track, so switching it applies to the next one."""
        return self.app.config.get("playlist_shuffle", False) is True
