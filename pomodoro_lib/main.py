"""CLI entry point — main menu loop, subcommands, and UI flow."""

import logging
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from pomodoro_lib.commands import (
    EVENT_BELL_30,
    EVENT_BELL_BEGIN,
    EVENT_BELL_END,
    CommandRunner,
    commands_enabled,
    set_commands_enabled,
)
from pomodoro_lib.config import CHAINS, EVENT_COMMANDS, STARTUP_PRESETS
from pomodoro_lib.constants import (
    ARC_DIR_SEP,
    ARC_ENERGYZING,
    ARC_ENERGYZING_PAST,
    ARC_SILENCE_SECONDS,
    ARC_SOUNDTRACK,
    ARC_SOUNDTRACKS_PAST,
    BACK_LABEL,
    BELL_30_FILE,
    BELL_30_PLAYED,
    BELL_BEGIN_FILE,
    BELL_BEGIN_PLAYED,
    BELL_END_FILE,
    BLOCK_SESSION_TOTAL,
    BLOCK_SIZE,
    CLIAMP_LOFI_URL,
    CLIAMP_PLAYLIST,
    CMD_LOG_FILE,
    COMMANDS,
    COUNT_OPTIONS,
    CUSTOM_LABEL,
    DATA_DIR,
    DURATION_PRESETS,
    EXTRA_WORK_SECS,
    INCLUDE_DURATION_FILES,
    MPV_SOCKET,
    MUSIC_ENERGYZING,
    PAST_ARC_FILE,
    PAUSE_FILE,
    PAUSE_TS,
    POMO_DIR,
    POMODORO_DEFAULTS,
    QUOTES_DIR,
    QUOTES_SILENCE_SECS,
    QUOTES_STATE_FILE,
    SKIP_RANDOM_FILE,
    SOUNDS_DIR,
    STATE_FILE,
    TDH_SILENCE_SECS,
    TEST_PHASE_SECS,
    WORK_BELL_PLAYED,
    print_preset_times,
)
from pomodoro_lib.rofi import (
    pick_video,
    rofi_menu,
)
from pomodoro_lib.state import PomodoroState
from pomodoro_lib.timer import (
    ARC_AUDIO_EXTS,
    TimerController,
    arc_tracks,
    build_track_playlist,
    fade_arc_volume,
    fit_silence_secs,
    kill_mpv,
    mpv_alive,
    notify,
    play_bell,
    schedule_audio_secs,
    start_mpv,
)

_LOGGER = logging.getLogger(__name__)

# ── Shared command runner (wired from EVENT_COMMANDS) ────────────────────────
_cmd_runner = CommandRunner(EVENT_COMMANDS, log_path=CMD_LOG_FILE)


def _runner_for_active_session() -> CommandRunner:
    """Return the command runner for the currently active session.

    Preset sessions persist their merged event commands in STATE_FILE so that
    OTHER processes (polybar's ``pomodoro status``, ``pomodoro next``) can
    rebuild the correct preset-aware runner when they handle phase transitions.
    Falls back to the global EVENT_COMMANDS runner.
    """
    if STATE_FILE.exists():
        state = PomodoroState.load(STATE_FILE)
        if state.commands:
            return CommandRunner(state.commands, log_path=CMD_LOG_FILE)
    return _cmd_runner


# ── Polybar status line ─────────────────────────────────────────────────────


def _status_line() -> str:
    """Polybar status line. Empty string when no session is active.

    Also handles expired phase transitions so that polybar's periodic
    polling keeps the session moving forward even if the background
    timer thread was killed when the UI process exited.
    """
    if not STATE_FILE.exists():
        return ""

    # Auto-unpause if paused for more than 5 minutes
    if PAUSE_FILE.exists() and PAUSE_TS.exists():
        try:
            paused_since = float(PAUSE_TS.read_text().strip())
            if time.time() - paused_since > 300:
                secs_left = int(PAUSE_FILE.read_text().strip())
                PAUSE_FILE.unlink()
                PAUSE_TS.unlink()
                state = PomodoroState.load(STATE_FILE)
                state.end_ts = time.time() + secs_left
                state.save(STATE_FILE)
                import subprocess  # send unpause to mpv socket

                if MPV_SOCKET.exists():
                    subprocess.run(
                        ["socat", "-", str(MPV_SOCKET)],
                        input=('{"command": ["set_property", "pause", false]}\n'),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
        except (ValueError, OSError):
            pass

    # Handle any expired phases BEFORE computing the status line.
    # This is the *reliable* transition mechanism – the daemon timer
    # threads started by the UI are only a best-effort optimisation.
    # Rebuild the preset-aware runner from state so preset commands fire
    # even when this transition is handled by a different process (polybar).
    runner = _runner_for_active_session()
    ctrl = TimerController(cmd_runner=runner)
    ctrl.handle_expired()
    # Quotes play once; when they end, go back to the music from before
    ctrl.restore_music_if_done()

    # Re-check after transition (e.g. the session may have completed)
    if not STATE_FILE.exists():
        return ""

    state = PomodoroState.load(STATE_FILE)
    if state.tdh:
        return "🧠 tdh" if mpv_alive() else ""
    # Effective work length includes the artificial extra seconds, so the
    # countdown displays 25:03 instead of 25:00 at phase start.
    work_total = state.work_min * 60 + EXTRA_WORK_SECS

    if PAUSE_FILE.exists():
        raw = int(PAUSE_FILE.read_text().strip())
        if state.phase == "work" and raw > work_total:
            secs = int(raw - work_total)  # remaining warm-up when paused
        else:
            secs = raw
        icon = "⏸"
    elif state.phase == "break":
        secs = state.remaining_seconds
        icon = "🏹☕" if state.arc_mode else "☕"
    elif state.phase == "reflect":
        secs = state.remaining_seconds
        icon = "🤔"
    else:
        raw = state.remaining_seconds
        if raw > work_total:
            secs = int(raw - work_total)  # still in warm-up
            icon = "🔥"
        else:
            secs = raw
            icon = "▶"

    mins = secs // 60
    secs_rem = secs % 60

    # Fade ARC music volume during the last 15 seconds of a work phase
    if (
        state.arc_mode
        and not state.continuous_audio
        and state.phase == "work"
        and not PAUSE_FILE.exists()
        and not (state.remaining_seconds > work_total)  # not in warm-up
    ):
        fade_arc_volume(secs)

    # Bell warnings during breaks
    if state.phase == "break" and not PAUSE_FILE.exists():
        rem = state.remaining_seconds
        if rem <= 30 and not BELL_30_PLAYED.exists():
            try:
                BELL_30_PLAYED.touch(exist_ok=False)
                if state.bell:
                    play_bell(BELL_30_FILE)
                runner.run(
                    EVENT_BELL_30,
                    session=state.current - 2,  # 0-based: break after session N
                    total=state.total,
                )
            except FileExistsError:
                pass
        if rem <= 3 and not BELL_BEGIN_PLAYED.exists():
            try:
                BELL_BEGIN_PLAYED.touch(exist_ok=False)
                if state.bell:
                    play_bell(BELL_BEGIN_FILE)
                runner.run(
                    EVENT_BELL_BEGIN,
                    session=state.current - 2,  # 0-based: break after session N
                    total=state.total,
                )
            except FileExistsError:
                pass

    # Bell 2 s before work ends (ARC mode and INCLUDE_DURATION_FILES only)
    if (
        state.phase == "work"
        and not PAUSE_FILE.exists()
        and not (state.remaining_seconds > work_total)  # not in warm-up
        and (state.arc_mode or Path(state.video).name in INCLUDE_DURATION_FILES)
        and state.remaining_seconds <= 2
        and not WORK_BELL_PLAYED.exists()
    ):
        try:
            WORK_BELL_PLAYED.touch(exist_ok=False)
            if state.bell:
                play_bell(BELL_END_FILE)
            runner.run(
                EVENT_BELL_END,
                session=state.current - 1,  # 0-based: work session N
                total=state.total,
            )
        except FileExistsError:
            pass  # another process already played it

    # Show schedule label if available, otherwise session count
    if state.phase == "reflect":
        return f"{icon} {mins:02d}:{secs_rem:02d}  reflect"
    if state.schedule_labels:
        if state.phase == "break":
            # current was already bumped to next session during transition
            label_idx = (state.current - 2) * 2 + 1
            if (
                label_idx < len(state.schedule_labels)
                and state.schedule_labels[label_idx]
            ):
                return (
                    f"{icon} {mins:02d}:{secs_rem:02d}  "
                    f"{state.schedule_labels[label_idx]}"
                )
        else:
            label_idx = (state.current - 1) * 2
            if (
                label_idx < len(state.schedule_labels)
                and state.schedule_labels[label_idx]
            ):
                return (
                    f"{icon} {mins:02d}:{secs_rem:02d}  "
                    f"{state.schedule_labels[label_idx]}"
                )
    if state.total == BLOCK_SESSION_TOTAL:
        # Two blocks of BLOCK_SIZE. In a break, `current` is already the
        # next session, so the one just finished is current - 1.
        done = state.current - 1 if state.phase == "break" else state.current
        if state.phase == "break" and done == BLOCK_SIZE:
            return f"{icon} {mins:02d}:{secs_rem:02d}  🎉 block 1 done!"
        shown = state.current
        block = (shown - 1) // BLOCK_SIZE + 1
        pos = (shown - 1) % BLOCK_SIZE + 1
        return f"{icon} {mins:02d}:{secs_rem:02d}  block {block} · {pos}/{BLOCK_SIZE}"
    return f"{icon} {mins:02d}:{secs_rem:02d}  {state.current}/{state.total}"


# ── Handlers ─────────────────────────────────────────────────────────────────


def _lookup_default_rhythm(
    video_name: str,
) -> tuple[int, int, int, int, list] | None:
    """Return (work_min, break_min, total, warm_up_secs, schedule) if video
    has a default rhythm.

    `schedule` is a list of [work, break] pairs for each pomodoro in order.
    For regular (uniform) entries the list is empty; the caller uses the
    scalar work_min/break_min instead.
    """
    for entry in POMODORO_DEFAULTS:
        if entry[0] == video_name:
            if isinstance(entry[1], list):
                # brain_fm style: list ends with warm_up int, rest are
                # (work, break) or (work, break, repetitions) tuples
                warm_up = entry[1][-1]  # last element is the warm-up seconds
                schedule_tuples = entry[1][:-1]
                schedule: list[list[int]] = []
                for tup in schedule_tuples:
                    work, break_ = tup[0], tup[1]
                    reps = tup[2] if len(tup) >= 3 else 1
                    for _ in range(reps):
                        schedule.append([work, break_])
                total = len(schedule)
                first_work, first_break = schedule[0]
                return (first_work, first_break, total, warm_up, schedule)
            warm_up = entry[4] if len(entry) >= 5 else 0
            return (entry[1], entry[2], entry[3], warm_up, [])
    return None


def _handle_new_session(ctrl: TimerController) -> bool:
    """New session flow: step-based loop with Back navigation.

    Returns True if a session was started, False if the user cancelled.
    """
    step = 1  # 1=video, 2=mode, 3=duration, 4=count
    video = ""
    video_name = ""
    work_min = break_min = total = 0
    warm_up_secs = 0
    audio_only = False
    arc_mode = False
    cliamp_mode = False

    while True:
        if step == 1:
            arc_thumb = _ensure_arc_thumb()
            past_arc_thumb = _ensure_past_arc_thumb()
            cliamp_thumb = _ensure_cliamp_thumb()
            choice = pick_video(
                POMO_DIR,
                arc_thumb=arc_thumb,
                past_arc_thumb=past_arc_thumb,
                cliamp_thumb=cliamp_thumb,
            )
            if choice is None:
                return False  # ESC → exit
            if choice == BACK_LABEL:
                return False

            if choice == "CURRENT_ARC":
                arc_mode = True
                video = str(ARC_SOUNDTRACK)
                video_name = "CURRENT_ARC"
                step = 3  # skip mode selection, go straight to duration
                continue

            if choice == "PAST_ARC":
                # PAST ARC mode — audio-only from ~/Videos/Music
                arc_mode = True
                video = str(PAST_ARC_FILE)
                video_name = "PAST_ARC"
                step = 3  # skip mode selection, go straight to duration
                continue

            if choice == "CLIAMP":
                # CLIAMP lofi radio — audio from the cliamp daemon, no mpv
                cliamp_mode = True
                video = "CLIAMP"
                video_name = "CLIAMP"
                step = 3  # skip mode selection, go straight to duration
                continue

            video_name = choice
            video = str(POMO_DIR / video_name)
            arc_mode = False
            step = 2

        elif step == 2:
            mode_choice = rofi_menu(
                "Mode",
                ["🎵  Audio only", "🖥  Play video (fullscreen)", BACK_LABEL],
                no_custom=True,
            )
            if mode_choice is None:
                return False  # ESC → exit
            if mode_choice == BACK_LABEL:
                step = 1
                continue
            audio_only = "Audio only" in mode_choice
            if audio_only:
                _ensure_mp3(Path(video))

            # Check if this video has a default rhythm in POMODORO_DEFAULTS
            rhythm = _lookup_default_rhythm(video_name)
            if rhythm is not None:
                work_min, break_min, total, warm_up_secs, schedule = rhythm
                rhythm_choice = rofi_menu(
                    "Rhythm",
                    [
                        "🎯  Default rhythm",
                        "✏️  Personalized rhythm",
                        BACK_LABEL,
                    ],
                    no_custom=True,
                )
                if rhythm_choice is None:
                    return False  # ESC → exit
                if rhythm_choice == BACK_LABEL:
                    step = 1  # back to video selection
                    continue
                if "Default" in rhythm_choice:
                    ctrl.start(
                        video,
                        work_min,
                        break_min,
                        total,
                        warm_up_secs,
                        schedule=schedule or None,
                        audio_only=audio_only,
                        arc_mode=arc_mode,
                        cliamp_mode=cliamp_mode,
                    )
                    return True
                # Personalized → continue to step 4 with warm_up_secs

            else:
                # No preset — reset warm_up_secs
                warm_up_secs = 0

            # For personalized or non-default videos, show duration picker.
            step = 3

        elif step == 3:
            labels = [label for label, _, _ in DURATION_PRESETS] + [
                CUSTOM_LABEL,
                BACK_LABEL,
            ]
            choice = rofi_menu("Pick duration", labels)
            if choice is None:
                return False  # ESC → exit
            if choice == BACK_LABEL:
                step = 2
                continue

            found = False
            for label, w, b in DURATION_PRESETS:
                if choice == label:
                    work_min, break_min = w, b
                    found = True
                    break

            if not found and choice == CUSTOM_LABEL:
                while True:
                    custom = rofi_menu("Work-break (e.g. 10-5)", [BACK_LABEL])
                    if custom is None:
                        return False  # ESC
                    if custom == BACK_LABEL:
                        break  # back to duration picker
                    try:
                        parts = custom.split("-")
                        if len(parts) != 2:
                            raise ValueError
                        w, b = int(parts[0]), int(parts[1])
                        if w <= 0 or b <= 0:
                            raise ValueError
                        work_min, break_min = w, b
                        found = True
                        break
                    except (ValueError, IndexError):
                        notify(
                            "Pomodoro",
                            "Invalid format. Use e.g. 10-5",
                            urgency="critical",
                        )
                if not found:
                    continue  # back to duration picker

            if found:
                step = 4

        elif step == 4:
            count_labels = [label for label, _ in COUNT_OPTIONS] + [BACK_LABEL]
            choice = rofi_menu("How many?", count_labels)
            if choice is None:
                return False  # ESC → exit
            if choice == BACK_LABEL:
                step = 3
                continue
            for label, c in COUNT_OPTIONS:
                if choice == label:
                    total = c
                    ctrl.start(
                        video,
                        work_min,
                        break_min,
                        total,
                        warm_up_secs,
                        audio_only=audio_only,
                        arc_mode=arc_mode,
                        cliamp_mode=cliamp_mode,
                    )
                    return True


# ── CLI start subcommand ────────────────────────────────────────────────────


def _resolve_video(name: str) -> Path | None:
    """Resolve a video name to a full path in POMO_DIR.

    Returns None for 'arc' / 'CURRENT_ARC' (handled by caller).
    If `name` already has an extension (.mp4, .webm), use it directly.
    Otherwise try .mp4 then .webm.
    """
    if name.lower() in (
        "arc",
        "current_arc",
        "past_arc",
        "cliamp",
        "lofi",
        "cliamp_lofi",
    ):
        return None  # sentinel: caller should use arc/cliamp mode
    p = Path(name)
    if p.suffix in (".mp4", ".webm"):
        full = POMO_DIR / p
        return full if full.exists() else None
    # Try with extension
    for ext in (".mp4", ".webm"):
        full = POMO_DIR / f"{name}{ext}"
        if full.exists():
            return full
    return None


def _list_videos() -> list[Path]:
    """List all video files in POMO_DIR."""
    if not POMO_DIR.is_dir():
        return []
    return sorted(f for f in POMO_DIR.iterdir() if f.suffix in (".mp4", ".webm"))


def _pick_random_video() -> Path | None:
    """Pick a random video from POMO_DIR.

    Returns None if no videos are found.
    """
    import random

    videos = _list_videos()
    if not videos:
        return None
    return random.choice(videos)


def _ensure_mp3(video_path: Path) -> Path:
    """Generate an mp3 from a video file if it doesn't exist yet.

    Returns the path to the mp3 file.
    """
    mp3_path = video_path.with_suffix(".mp3")
    if mp3_path.exists():
        return mp3_path

    print(
        f"\U0001f3b5 Generating {mp3_path.name} from {video_path.name}...",
        flush=True,
    )
    try:
        import subprocess

        result = subprocess.run(
            [
                "ffmpeg",
                "-i",
                str(video_path),
                "-vn",
                "-acodec",
                "libmp3lame",
                "-q:a",
                "2",
                "-y",
                str(mp3_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            print(
                f"Error generating mp3: {result.stderr.strip()}",
                file=sys.stderr,
            )
            sys.exit(1)
    except FileNotFoundError:
        print(
            "Error: ffmpeg not found. Install it to use audio-only mode.",
            file=sys.stderr,
        )
        sys.exit(1)

    return mp3_path


def _ensure_cliamp_thumb() -> str:
    """Return a cached square lofi-girl thumbnail for the CLIAMP picker entry.

    Downloads the Lofi Girl stream art and crops it to a 250x250 square,
    cached at data/cliamp_lofi.jpg. Falls back to a generated placeholder
    if the download fails.
    """
    thumb = DATA_DIR / "cliamp_lofi.jpg"
    if thumb.exists():
        return str(thumb)

    try:
        import urllib.request

        tmp = DATA_DIR / "cliamp_lofi_raw.jpg"
        with (
            urllib.request.urlopen(
                "https://i.ytimg.com/vi/jfKfPfyJRdk/hqdefault.jpg", timeout=15
            ) as resp,
            open(tmp, "wb") as fh,
        ):
            fh.write(resp.read())
        result = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-nostdin",
                "-loglevel",
                "error",
                "-i",
                str(tmp),
                "-vf",
                "crop=360:360,scale=250:250",
                "-frames:v",
                "1",
                str(thumb),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        tmp.unlink(missing_ok=True)
        if result.returncode == 0 and thumb.exists():
            return str(thumb)
    except OSError as exc:
        _LOGGER.debug("Could not download the CLIAMP thumbnail: %s", exc)

    # Fallback: dark 250x250 tile with "LOFI" text
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-nostdin",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=0x1e1e2e:s=250x250",
                "-vf",
                (
                    "drawtext=fontfile=/usr/share/fonts/TTF/"
                    "DejaVuSans-Bold.ttf"
                    ":text='LOFI':fontcolor=0xf9e2af:fontsize=48"
                    ":x=(w-text_w)/2:y=(h-text_h)/2"
                ),
                "-frames:v",
                "1",
                str(thumb),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0 and thumb.exists():
            return str(thumb)
    except OSError as exc:
        _LOGGER.debug("Could not generate the CLIAMP thumbnail: %s", exc)

    # Last resort: 1x1 dark pixel
    try:
        from PIL import Image

        img = Image.new("RGB", (1, 1), color=(30, 30, 46))
        img.save(thumb, "JPEG")
        return str(thumb)
    except (ImportError, OSError) as exc:
        _LOGGER.debug("Could not create the CLIAMP fallback thumbnail: %s", exc)

    return ""


def _ensure_arc_thumb() -> str:
    """Generate a thumbnail image for the CURRENT_ARC entry.

    Creates a simple 250x250 image with a musical note background
    at ~/Videos/current_arc/thumbnail.jpg if it doesn't exist.
    Returns the path to the thumbnail.
    """
    thumb = ARC_SOUNDTRACK / "current_arc.jpg"
    if thumb.exists():
        return str(thumb)

    # Generate with ffmpeg — draw a dark background with text
    try:
        import subprocess

        result = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-nostdin",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                (
                    "color=c=0x1e1e2e:s=250x250"
                    ":drawtext=fontfile=/usr/share/fonts/TTF/"
                    "DejaVuSans-Bold.ttf"
                    ":text='CURRENT ARC'"
                    ":fontcolor=0xcdd6f4:fontsize=24:"
                    "x=(w-text_w)/2:y=(h-text_h)/2-10"
                    ":drawtext=fontfile=/usr/share/fonts/TTF/DejaVuSans.ttf"
                    ":text='🎶':fontcolor=0xf9e2af:fontsize=48:"
                    "x=(w-text_w)/2:y=(h-text_h)/2+20"
                ),
                "-frames:v",
                "1",
                str(thumb),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0 and thumb.exists():
            return str(thumb)
    except OSError as exc:
        _LOGGER.debug("Could not generate the ARC thumbnail: %s", exc)

    # Fallback: create a minimal valid JPEG (1x1 red pixel)
    # Using Pillow if available, otherwise a raw minimal JPEG
    try:
        from PIL import Image

        img = Image.new("RGB", (1, 1), color=(30, 30, 46))
        img.save(thumb, "JPEG")
        return str(thumb)
    except (ImportError, OSError) as exc:
        _LOGGER.debug("Could not create the ARC fallback thumbnail: %s", exc)

    # Last resort: 1x1 blue JPEG as raw bytes
    minimal_jpg = bytes(
        [
            0xFF,
            0xD8,
            0xFF,
            0xE0,
            0x00,
            0x10,
            0x4A,
            0x46,
            0x49,
            0x46,
            0x00,
            0x01,
            0x01,
            0x00,
            0x00,
            0x01,
            0x00,
            0x01,
            0x00,
            0x00,
            0xFF,
            0xDB,
            0x00,
            0x43,
            0x00,
            0x08,
            0x06,
            0x06,
            0x07,
            0x06,
            0x05,
            0x08,
            0x07,
            0x07,
            0x07,
            0x09,
            0x09,
            0x08,
            0x0A,
            0x0C,
            0x14,
            0x0D,
            0x0C,
            0x0B,
            0x0B,
            0x0C,
            0x19,
            0x12,
            0x13,
            0x0F,
            0x14,
            0x1D,
            0x1A,
            0x1F,
            0x1E,
            0x1D,
            0x1A,
            0x1C,
            0x1C,
            0x20,
            0x24,
            0x2E,
            0x27,
            0x20,
            0x22,
            0x2C,
            0x23,
            0x1C,
            0x1C,
            0x28,
            0x37,
            0x29,
            0x2C,
            0x30,
            0x31,
            0x34,
            0x34,
            0x34,
            0x1F,
            0x27,
            0x39,
            0x3D,
            0x38,
            0x32,
            0x3C,
            0x2E,
            0x33,
            0x34,
            0x32,
            0xFF,
            0xDB,
            0x00,
            0x43,
            0x01,
            0x09,
            0x09,
            0x09,
            0x0C,
            0x0B,
            0x0C,
            0x18,
            0x0D,
            0x0D,
            0x18,
            0x32,
            0x21,
            0x1C,
            0x21,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0x32,
            0xFF,
            0xC0,
            0x00,
            0x11,
            0x08,
            0x00,
            0x01,
            0x00,
            0x01,
            0x03,
            0x01,
            0x22,
            0x00,
            0x02,
            0x11,
            0x01,
            0x03,
            0x11,
            0x01,
            0xFF,
            0xC4,
            0x00,
            0x1F,
            0x00,
            0x00,
            0x01,
            0x05,
            0x01,
            0x01,
            0x01,
            0x01,
            0x01,
            0x01,
            0x00,
            0x00,
            0x00,
            0x00,
            0x00,
            0x00,
            0x00,
            0x00,
            0x01,
            0x02,
            0x03,
            0x04,
            0x05,
            0x06,
            0x07,
            0x08,
            0x09,
            0x0A,
            0x0B,
            0xFF,
            0xC4,
            0x00,
            0xB5,
            0x10,
            0x00,
            0x02,
            0x01,
            0x03,
            0x03,
            0x02,
            0x04,
            0x03,
            0x05,
            0x05,
            0x04,
            0x04,
            0x00,
            0x00,
            0x01,
            0x7D,
            0x01,
            0x02,
            0x03,
            0x00,
            0x04,
            0x11,
            0x05,
            0x12,
            0x21,
            0x31,
            0x41,
            0x06,
            0x13,
            0x51,
            0x61,
            0x07,
            0x22,
            0x71,
            0x14,
            0x32,
            0x81,
            0x91,
            0xA1,
            0x08,
            0x23,
            0x42,
            0xB1,
            0xC1,
            0x15,
            0x52,
            0xD1,
            0xF0,
            0x24,
            0x33,
            0x62,
            0x72,
            0x82,
            0x09,
            0x0A,
            0x16,
            0x17,
            0x18,
            0x19,
            0x1A,
            0x25,
            0x26,
            0x27,
            0x28,
            0x29,
            0x2A,
            0x34,
            0x35,
            0x36,
            0x37,
            0x38,
            0x39,
            0x3A,
            0x43,
            0x44,
            0x45,
            0x46,
            0x47,
            0x48,
            0x49,
            0x4A,
            0x53,
            0x54,
            0x55,
            0x56,
            0x57,
            0x58,
            0x59,
            0x5A,
            0x63,
            0x64,
            0x65,
            0x66,
            0x67,
            0x68,
            0x69,
            0x6A,
            0x73,
            0x74,
            0x75,
            0x76,
            0x77,
            0x78,
            0x79,
            0x7A,
            0x83,
            0x84,
            0x85,
            0x86,
            0x87,
            0x88,
            0x89,
            0x8A,
            0x92,
            0x93,
            0x94,
            0x95,
            0x96,
            0x97,
            0x98,
            0x99,
            0x9A,
            0xA2,
            0xA3,
            0xA4,
            0xA5,
            0xA6,
            0xA7,
            0xA8,
            0xA9,
            0xAA,
            0xB2,
            0xB3,
            0xB4,
            0xB5,
            0xB6,
            0xB7,
            0xB8,
            0xB9,
            0xBA,
            0xC2,
            0xC3,
            0xC4,
            0xC5,
            0xC6,
            0xC7,
            0xC8,
            0xC9,
            0xCA,
            0xD2,
            0xD3,
            0xD4,
            0xD5,
            0xD6,
            0xD7,
            0xD8,
            0xD9,
            0xDA,
            0xE1,
            0xE2,
            0xE3,
            0xE4,
            0xE5,
            0xE6,
            0xE7,
            0xE8,
            0xE9,
            0xEA,
            0xF1,
            0xF2,
            0xF3,
            0xF4,
            0xF5,
            0xF6,
            0xF7,
            0xF8,
            0xF9,
            0xFA,
            0xFF,
            0xC4,
            0x00,
            0x1F,
            0x01,
            0x00,
            0x03,
            0x01,
            0x01,
            0x01,
            0x01,
            0x01,
            0x01,
            0x01,
            0x01,
            0x01,
            0x00,
            0x00,
            0x00,
            0x00,
            0x00,
            0x00,
            0x01,
            0x02,
            0x03,
            0x04,
            0x05,
            0x06,
            0x07,
            0x08,
            0x09,
            0x0A,
            0x0B,
            0xFF,
            0xC4,
            0x00,
            0xB5,
            0x11,
            0x00,
            0x02,
            0x01,
            0x02,
            0x04,
            0x04,
            0x03,
            0x04,
            0x07,
            0x05,
            0x04,
            0x04,
            0x00,
            0x01,
            0x02,
            0x77,
            0x00,
            0x01,
            0x02,
            0x03,
            0x11,
            0x04,
            0x05,
            0x21,
            0x31,
            0x06,
            0x12,
            0x41,
            0x51,
            0x07,
            0x61,
            0x71,
            0x13,
            0x22,
            0x32,
            0x81,
            0x08,
            0x14,
            0x42,
            0x91,
            0xA1,
            0xB1,
            0xC1,
            0x09,
            0x23,
            0x33,
            0x52,
            0xF0,
            0x15,
            0x62,
            0x72,
            0xD1,
            0x0A,
            0x16,
            0x24,
            0x34,
            0xE1,
            0x25,
            0xF1,
            0x17,
            0x18,
            0x19,
            0x1A,
            0x26,
            0x27,
            0x28,
            0x29,
            0x2A,
            0x35,
            0x36,
            0x37,
            0x38,
            0x39,
            0x3A,
            0x43,
            0x44,
            0x45,
            0x46,
            0x47,
            0x48,
            0x49,
            0x4A,
            0x53,
            0x54,
            0x55,
            0x56,
            0x57,
            0x58,
            0x59,
            0x5A,
            0x63,
            0x64,
            0x65,
            0x66,
            0x67,
            0x68,
            0x69,
            0x6A,
            0x73,
            0x74,
            0x75,
            0x76,
            0x77,
            0x78,
            0x79,
            0x7A,
            0x82,
            0x83,
            0x84,
            0x85,
            0x86,
            0x87,
            0x88,
            0x89,
            0x8A,
            0x92,
            0x93,
            0x94,
            0x95,
            0x96,
            0x97,
            0x98,
            0x99,
            0x9A,
            0xA2,
            0xA3,
            0xA4,
            0xA5,
            0xA6,
            0xA7,
            0xA8,
            0xA9,
            0xAA,
            0xB2,
            0xB3,
            0xB4,
            0xB5,
            0xB6,
            0xB7,
            0xB8,
            0xB9,
            0xBA,
            0xC2,
            0xC3,
            0xC4,
            0xC5,
            0xC6,
            0xC7,
            0xC8,
            0xC9,
            0xCA,
            0xD2,
            0xD3,
            0xD4,
            0xD5,
            0xD6,
            0xD7,
            0xD8,
            0xD9,
            0xDA,
            0xE2,
            0xE3,
            0xE4,
            0xE5,
            0xE6,
            0xE7,
            0xE8,
            0xE9,
            0xEA,
            0xF2,
            0xF3,
            0xF4,
            0xF5,
            0xF6,
            0xF7,
            0xF8,
            0xF9,
            0xFA,
            0xFF,
            0xDA,
            0x00,
            0x0C,
            0x03,
            0x01,
            0x00,
            0x02,
            0x11,
            0x03,
            0x11,
            0x00,
            0x3F,
            0x00,
            0xF2,
            0x40,
            0x00,
            0x04,
            0x0E,
            0x31,
            0xC0,
            0x00,
            0x7D,
            0x28,
            0xA2,
            0x8F,
            0xF5,
            0x7F,
            0x8D,
            0x7F,
            0xFF,
            0xD9,
        ]
    )
    try:
        with open(thumb, "wb") as f:
            f.write(minimal_jpg)
        return str(thumb)
    except OSError as exc:
        _LOGGER.debug("Could not write the ARC placeholder thumbnail: %s", exc)
        return ""


def _ensure_past_arc_thumb() -> str:
    """Return the path to the PAST_ARC thumbnail if it exists.

    Expected at ~/Videos/Music/Music.jpg (already placed by the user).
    """
    thumb = PAST_ARC_FILE / "music.jpg"
    return str(thumb) if thumb.exists() else ""


def _handle_start(args: list[str]) -> None:
    """Start a session directly from CLI arguments (no Rofi UI)."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="pomodoro start",
        description="Start a pomodoro session from the command line.",
    )
    parser.add_argument(
        "--video",
        "-v",
        required=True,
        help=(
            "Video filename (e.g. 'study.mp4'), 'random', or 'arc' for "
            "CURRENT_ARC soundtrack"
        ),
    )
    parser.add_argument(
        "--rhythm",
        "-r",
        default="default",
        help=(
            'Rhythm: "default" to use the video\'s preset, or "work-break" like "25-5"'
        ),
    )
    parser.add_argument(
        "--count",
        "-c",
        type=int,
        default=None,
        help="Number of pomodoros (default: from rhythm preset or 2)",
    )
    parser.add_argument(
        "--warmup",
        "-w",
        type=int,
        default=None,
        help="Warm-up seconds (default: from rhythm preset or 0)",
    )
    parser.add_argument(
        "--audio",
        "-a",
        action="store_true",
        help="Play audio only (no video window, generates mp3 from video)",
    )

    parsed = parser.parse_args(args)

    arc_mode = parsed.video.lower() in ("arc", "current_arc")
    past_arc_mode = parsed.video.lower() == "past_arc"
    cliamp_mode = parsed.video.lower() in ("cliamp", "lofi", "cliamp_lofi")
    random_picked = parsed.video.lower() == "random"

    # ── Resolve video path (or pick random / arc / cliamp) ────────────────
    if past_arc_mode:
        video_name = "PAST_ARC"
        video_path = PAST_ARC_FILE
        parsed.audio = True
        arc_mode = True
    elif cliamp_mode:
        # CLIAMP lofi radio — audio comes from the cliamp daemon, not mpv
        video_name = "CLIAMP"
        video_path = Path("CLIAMP")  # used as identifier in state
        parsed.audio = True
    elif arc_mode:
        # Current arc soundtrack — no video file needed
        video_name = "CURRENT_ARC"
        video_path = ARC_SOUNDTRACK  # used as identifier in state
        parsed.audio = True  # arc is always audio-only
    elif random_picked:
        video_path = _pick_random_video()
        if video_path is None:
            print(
                f"Error: No video files found in {POMO_DIR}",
                file=sys.stderr,
            )
            sys.exit(1)
    else:
        video_path = _resolve_video(parsed.video)
        if video_path is None:
            print(
                f"Error: Video '{parsed.video}' not found in {POMO_DIR}",
                file=sys.stderr,
            )
            sys.exit(1)

    video_name = video_path.name

    # ---- Generate mp3 for audio-only mode ----
    if parsed.audio and not arc_mode and not cliamp_mode:
        _ensure_mp3(video_path)

    # ── Determine work/break/count/warmup ─────────────────────────────────
    work_min = 50
    break_min = 10
    total = 2
    warm_up_secs = 0
    schedule = None

    # Look up video preset first (to get warm_up_secs regardless of mode)
    rhythm_data = _lookup_default_rhythm(video_name)
    if rhythm_data is not None:
        _preset_work, _preset_break, _preset_total, warm_up_secs, schedule = rhythm_data

    if parsed.rhythm and parsed.rhythm.lower() != "default":
        # User passed a custom rhythm like "25-5" or "50-10"
        try:
            parts = parsed.rhythm.split("-")
            work_min = int(parts[0])
            break_min = int(parts[1])
        except (ValueError, IndexError):
            print(
                f"Error: Invalid rhythm '{parsed.rhythm}'. "
                f"Use 'default' or 'work-break' (e.g. '25-5').",
                file=sys.stderr,
            )
            sys.exit(1)
        total = parsed.count or 2
        if parsed.warmup is not None:
            warm_up_secs = parsed.warmup
    else:
        if rhythm_data is not None:
            work_min, break_min, total, warm_up_secs, schedule = rhythm_data
        else:
            if random_picked or arc_mode or cliamp_mode:
                work_min, break_min, total, warm_up_secs = 50, 10, 2, 0
        if parsed.count is not None:
            total = parsed.count
        if parsed.warmup is not None:
            warm_up_secs = parsed.warmup

    # ── Check for existing active session ─────────────────────────────────
    if STATE_FILE.exists():
        print(
            "Error: A session is already active. Stop it first.",
            file=sys.stderr,
        )
        sys.exit(1)

    # ── Start the session ─────────────────────────────────────────────────
    ctrl = TimerController()

    ctrl.start(
        str(video_path),
        work_min,
        break_min,
        total,
        warm_up_secs,
        schedule=schedule or None,
        audio_only=parsed.audio,
        arc_mode=arc_mode,
        cliamp_mode=cliamp_mode,
    )

    rhythm_label = f"{work_min}/{break_min}"
    print(
        f"\U0001f345 Started: {video_name} | {rhythm_label} | "
        f"{total} pomodoro(s)"
        + (f" | {warm_up_secs}s warm-up" if warm_up_secs else "")
        + (" \U0001f3b2" if random_picked else "")
        + (" \U0001f3b5" if parsed.audio else "")
        + (" \U0001f3b6 ARC" if arc_mode else "")
        + (" \U0001f3a7 CLIAMP lofi" if cliamp_mode else "")
    )

    # ── Stay alive to handle transitions ──────────────────────────────────
    # The timer runs on a daemon thread, so we must keep this process alive
    # to allow phase transitions (work -> break -> work -> done).
    # We poll periodically, identical to what polybar's `pomodoro status` does.
    try:
        while STATE_FILE.exists():
            ctrl.handle_expired()
            # Print a compact status line (carriage-return to overwrite)
            line = _status_line()
            if not line:
                break
            print(f"\r{line}  ", end="", flush=True)
            time.sleep(1)
        print()  # newline after session ends
    except KeyboardInterrupt:
        print("\nInterrupted. Stopping session...")
        ctrl.clear_state()


# Startup preset handler


def _run_session_loop(ctrl: TimerController) -> bool:
    """Poll a running session until it finishes or Ctrl-C stops it.

    Returns True if the user interrupted the session.
    """
    try:
        while STATE_FILE.exists():
            ctrl.handle_expired()
            line = _status_line()
            if not line:
                break
            print(f"\r{line}  ", end="", flush=True)
            time.sleep(1)
        print()
        return False
    except KeyboardInterrupt:
        print("\nInterrupted. Stopping session...")
        ctrl.clear_state()
        return True


def _parse_preset_flags(extra: list[str]) -> tuple[int, bool]:
    """Parse '[--from N] [--test]' from trailing CLI args.

    Returns (from_schedule, test). *from_schedule* is 1-based and defaults
    to 1; *test* shrinks every phase to TEST_PHASE_SECS seconds.
    """
    from_schedule = 1
    test = False
    i = 0
    while i < len(extra):
        arg = extra[i]
        if arg == "--from" and i + 1 < len(extra):
            try:
                n = int(extra[i + 1])
            except ValueError:
                n = 0
            if n < 1:
                print(
                    "Error: --from needs a positive schedule index (1-based).",
                    file=sys.stderr,
                )
                sys.exit(1)
            from_schedule = n
            i += 2
        elif arg == "--test":
            test = True
            i += 1
        else:
            print(
                "usage: pomodoro <preset> [--from N] [--test]",
                file=sys.stderr,
            )
            sys.exit(1)
    return from_schedule, test


def _start_preset_session(
    preset_name: str, from_schedule: int = 1, test: bool = False
) -> TimerController:
    """Start a startup preset session, optionally at a later schedule entry.

    *from_schedule* is 1-based: 1 = normal start, N = begin at the Nth
    schedule entry, skipping the earlier ones. The session counter, labels,
    and event commands keep their absolute numbers.

    *test* replaces every phase with TEST_PHASE_SECS seconds and drops the
    warm-up, so event commands can be checked quickly.
    """
    preset = STARTUP_PRESETS[preset_name]

    schedule = preset.timing_schedule
    phase_labels = preset.phase_labels
    total = len(schedule)
    if not 1 <= from_schedule <= total:
        print(
            f"Error: --from must be between 1 and {total} "
            f"('{preset_name}' has {total} schedule entries).",
            file=sys.stderr,
        )
        sys.exit(1)

    if test:
        # Every phase becomes TEST_PHASE_SECS seconds. Work phases get
        # EXTRA_WORK_SECS added by the timer, so subtract it to land on the
        # target; breaks use the plain value.
        schedule = [
            [(TEST_PHASE_SECS - EXTRA_WORK_SECS) / 60, TEST_PHASE_SECS / 60]
            for _ in schedule
        ]

    # Merge global EVENT_COMMANDS with the preset's own commands
    preset_runner = CommandRunner.merge(
        EVENT_COMMANDS,
        getattr(preset, "commands", None),
        preset.schedule_commands,
        log_path=CMD_LOG_FILE,
    )

    ctrl = TimerController(cmd_runner=preset_runner)

    first_work, first_break = schedule[from_schedule - 1]

    # ── Determine start mode from start_dir ────────────────────────────────
    # "lofi"    → CLIAMP lofi radio, playing uninterrupted (never paused)
    # Directory → arc_mode (build shuffled playlist from directory contents)
    # File      → audio_only (play a single video's audio track)
    cliamp_mode = False
    continuous_audio = preset.continuous_audio
    start_path = Path(preset.start_dir) if preset.start_dir else None
    multi_dirs = bool(preset.start_dir) and ARC_DIR_SEP in preset.start_dir

    if preset.start_dir == CLIAMP_PLAYLIST:
        # CLIAMP lofi radio, played straight through all phases
        arc_mode = False
        audio_only = False
        cliamp_mode = True
        continuous_audio = True
        silence_secs = 0
        warm_up_secs = 0
    elif multi_dirs or (start_path is not None and start_path.is_dir()):
        arc_mode = True
        audio_only = True
        # Fit the gap between tracks to the phases that will actually run
        silence_secs = fit_silence_secs(
            preset.start_dir,
            schedule_audio_secs(schedule[from_schedule - 1 :], continuous_audio),
            preset.silence_secs,
            preset.music_cycles,
        )
        warm_up_secs = 0
    elif start_path is not None and start_path.is_file():
        arc_mode = False
        # A .mp3 start_dir is audio only (no fullscreen video window)
        audio_only = start_path.suffix.lower() == ".mp3"
        silence_secs = ARC_SILENCE_SECONDS
        # Look up warm-up from video presets
        rhythm_data = _lookup_default_rhythm(start_path.name)
        if rhythm_data is not None:
            *_, warm_up_secs, _ = rhythm_data
        else:
            warm_up_secs = 0
    else:
        # Empty or invalid — no audio
        arc_mode = False
        audio_only = False
        silence_secs = 0
        warm_up_secs = 0

    if test:
        warm_up_secs = 0  # no warm-up when testing commands

    ctrl.start(
        video=preset.start_dir or "",
        work_min=first_work,
        break_min=first_break,
        total=total,
        warm_up_secs=warm_up_secs,
        schedule=schedule,
        schedule_labels=phase_labels,
        audio_only=audio_only,
        arc_mode=arc_mode,
        cliamp_mode=cliamp_mode,
        continuous_audio=continuous_audio,
        silence_secs=silence_secs,
        notify_color=preset.notify_color,
        notify_title=preset.notify_title,
        notify_desc=preset.notify_desc,
        notify_timeout=preset.notify_timeout,
        notify_phases=preset.notify_phases or {},
        say_label=preset.say_label,
        say_dir=str(SOUNDS_DIR / preset_name) if preset.say_label else "",
        bell=preset.bell,
        start_session=from_schedule,
    )

    # Persist merged commands + audio switches into state so OTHER processes
    # (polybar status, pomodoro next) rebuild the same preset-aware runner.
    state = PomodoroState.load(STATE_FILE)
    state.commands = preset_runner._commands
    state.preset = preset_name
    if preset.switches:
        state.arc_switches = preset.switches
    state.save(STATE_FILE)

    if test:
        print(f"\U0001f9ea {preset_name} [test]: every phase is {TEST_PHASE_SECS}s")
    elif from_schedule > 1:
        print(
            f"\U0001f345 {preset_name} [{from_schedule}/{total}]: "
            f"{preset.description} (skipped {from_schedule - 1} earlier)"
        )
    else:
        print(f"\U0001f345 {preset_name}: {preset.description}")
    return ctrl


def _start_video_session(video_name: str) -> TimerController:
    """Start a session for a single video using its default rhythm.

    Falls back to 50-10 × 2 when the video has no POMODORO_DEFAULTS entry.
    """
    rhythm_data = _lookup_default_rhythm(video_name)
    if rhythm_data is None:
        work_min, break_min, total, warm_up_secs, schedule = 50, 10, 2, 0, None
    else:
        work_min, break_min, total, warm_up_secs, schedule = rhythm_data

    video_path = _resolve_video(video_name)
    if video_path is None:
        raise FileNotFoundError(f"Video '{video_name}' not found in {POMO_DIR}")

    ctrl = TimerController(cmd_runner=_cmd_runner)

    ctrl.start(
        video=str(video_path),
        work_min=work_min,
        break_min=break_min,
        total=total,
        warm_up_secs=warm_up_secs,
        schedule=schedule or None,
    )

    print(f"\U0001f345 {video_name}: {work_min}/{break_min} × {total}")
    return ctrl


def _resolve_chain_step(step) -> tuple[str, str | None]:
    """Resolve a video or preset, including day-cycled lists."""
    day = datetime.now().astimezone().day

    if isinstance(step, list):
        n = len(step)
        if n == 0:
            raise ValueError(f"empty day-cycle list: {step!r}")
        picked = step[day % n]
        item, _ = _resolve_chain_step(picked)
        return item, f"day {day} % {n} = {day % n} → {item}"

    return step, None


def _handle_chain(name: str) -> None:
    """Run a Chain: each step starts when the previous one completes."""
    chain = CHAINS[name]

    if STATE_FILE.exists():
        print(
            "Error: A session is already active. Stop it first.",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"⛓  Chain: {name}")
    if chain.description:
        print(f"   {chain.description}")

    steps = chain.steps
    if chain.random_pool:
        import random

        steps = random.sample(
            chain.random_pool, min(chain.random_count, len(chain.random_pool))
        )
        print(f"   🎲 drawn: {', '.join(steps)}")

    for i, step in enumerate(steps, 1):
        try:
            item, day_note = _resolve_chain_step(step)
        except ValueError as exc:
            raise ValueError(f"Chain '{name}' step {i}: {exc}") from exc
        if day_note:
            print(f"\n⛓  [{i}/{len(steps)}] {day_note}")

        if item in STARTUP_PRESETS:
            print(f"\n⛓  [{i}/{len(steps)}] Preset: {item}")
            ctrl = _start_preset_session(item)
        else:
            video_name = str(item)
            print(f"\n⛓  [{i}/{len(steps)}] Video: {video_name}")
            ctrl = _start_video_session(video_name)

        interrupted = _run_session_loop(ctrl)
        if interrupted:
            print(f"\n⛓  Chain '{name}' stopped at step {i}/{len(steps)}.")
            return

    print(f"\n⛓  Chain '{name}' complete! \U0001f389")


def _handle_startup_preset(
    name: str, from_schedule: int = 1, test: bool = False
) -> None:
    """Start a pre-configured startup pomodoro session.

    *from_schedule* (1-based) begins at a later schedule entry, skipping the
    earlier ones. *test* shrinks every phase to TEST_PHASE_SECS seconds.
    """
    if STATE_FILE.exists():
        print(
            "Error: A session is already active. Stop it first.",
            file=sys.stderr,
        )
        sys.exit(1)

    ctrl = _start_preset_session(name, from_schedule, test)
    _run_session_loop(ctrl)


# ── Subcommand dispatch ────────────────────────────────────────────────────


def _handle_random() -> None:
    """Play through all available videos randomly, one pomodoro each.

    Detaches into the background.  Run ``pomodoro skip_random`` to skip
    to the next video, or ``pomodoro stop`` to quit."""
    import os
    import random

    # ── Fork to background ─────────────────────────────────────────────────
    pid = os.fork()
    if pid > 0:
        print(f"🎲 Random pomodoro started (PID {pid})")
        print("   pomodoro skip_random  →  skip to next video")
        print("   pomodoro stop         →  stop completely")
        return  # parent exits, terminal is free

    os.setsid()  # detach from terminal

    # Redirect output to /dev/null (no terminal attached)
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, sys.stdin.fileno())
    os.dup2(devnull, sys.stdout.fileno())
    os.dup2(devnull, sys.stderr.fileno())
    os.close(devnull)

    # ── Main loop ──────────────────────────────────────────────────────────

    if STATE_FILE.exists():
        print(
            "Error: A session is already active. Stop it first.",
            file=sys.stderr,
        )
        sys.exit(1)

    videos = _list_videos()
    if not videos:
        print(f"Error: No video files found in {POMO_DIR}", file=sys.stderr)
        sys.exit(1)

    random.shuffle(videos)
    SKIP_RANDOM_FILE.unlink(missing_ok=True)  # clean from previous runs

    for v in videos:
        rhythm_data = _lookup_default_rhythm(v.name)
        if rhythm_data is None:
            work_min, break_min, total, warm_up_secs, schedule = (
                50,
                10,
                2,
                0,
                None,
            )
        else:
            work_min, break_min, total, warm_up_secs, schedule = rhythm_data

        print(
            f"\n🎲 {v.name}  —  {work_min}min × {total}  "
            "(pomodoro skip_random to skip)",
            flush=True,
        )

        ctrl = TimerController(cmd_runner=_cmd_runner)

        ctrl.start(
            video=str(v),
            work_min=work_min,
            break_min=break_min,
            total=total,
            warm_up_secs=warm_up_secs,
            schedule=schedule or None,
        )

        # Poll until session ends or skip_random is run
        try:
            while STATE_FILE.exists():
                ctrl.handle_expired()
                line = _status_line()
                if not line:
                    break
                print(f"\r{line}  ", end="", flush=True)

                if SKIP_RANDOM_FILE.exists():
                    SKIP_RANDOM_FILE.unlink()
                    print("\n⏭ Skipping…")
                    ctrl.clear_state()
                    break

                time.sleep(0.9)
        except KeyboardInterrupt:
            print("\nInterrupted.")
            ctrl.clear_state()
            sys.exit(0)

    notify("🎲 Random pomodoro", "All videos finished!")


def _tdh_tracks() -> list[Path]:
    """Collect every music track from presets, arc folders, and study videos.

    Tracks are deduplicated by filename so the same song in an arc subset and
    the full soundtrack is only played once per shuffled cycle.
    """
    tracks: dict[str, Path] = {}

    def add_track(path: Path) -> None:
        if path.is_file() and path.suffix.lower() in ARC_AUDIO_EXTS:
            tracks.setdefault(path.name, path)

    def add_source(source: str | None) -> None:
        if not source:
            return
        for part in str(source).split(ARC_DIR_SEP):
            p = Path(part)
            if p.is_dir():
                for track in arc_tracks(p):
                    add_track(track)
            elif p.is_file():
                if p.suffix.lower() in ARC_AUDIO_EXTS:
                    add_track(p)
                elif p.suffix.lower() in (".mp4", ".webm"):
                    mp3 = p.with_suffix(".mp3")
                    if mp3.exists():
                        add_track(mp3)

    # Everything referenced by a startup/hour preset
    for preset in STARTUP_PRESETS.values():
        if preset.start_dir != CLIAMP_PLAYLIST:
            add_source(preset.start_dir)
    # Past-arc soundtrack and all study-video audio tracks
    add_source(str(ARC_SOUNDTRACKS_PAST))
    if POMO_DIR.is_dir():
        for mp3 in sorted(POMO_DIR.glob("*.mp3")):
            if mp3.name != "dr_old.mp3":
                add_track(mp3)
    return list(tracks.values())


def _handle_tdh() -> None:
    """Endless shuffled music mode (`pomodoro -tdh`): no timer, no breaks."""
    if STATE_FILE.exists():
        existing = PomodoroState.load(STATE_FILE)
        if not existing.tdh:
            print(
                "Error: A session is already active. Stop it first.",
                file=sys.stderr,
            )
            sys.exit(1)
        kill_mpv()
        STATE_FILE.unlink(missing_ok=True)

    tracks = _tdh_tracks()
    if not tracks:
        print("Error: No music tracks found for -tdh.", file=sys.stderr)
        sys.exit(1)

    playlist = build_track_playlist(tracks, TDH_SILENCE_SECS)
    if playlist is None:
        print("Error: Could not build the -tdh playlist.", file=sys.stderr)
        sys.exit(1)

    if mpv_alive():
        kill_mpv()
    start_mpv(
        "",
        audio_only=True,
        arc_mode=True,
        silence_secs=TDH_SILENCE_SECS,
        playlist=playlist,
    )
    if not mpv_alive():
        print("Error: Could not start mpv for -tdh.", file=sys.stderr)
        sys.exit(1)

    state = PomodoroState(
        video="",
        audio_only=True,
        arc_mode=True,
        silence_secs=TDH_SILENCE_SECS,
        tdh=True,
    )
    state.save(STATE_FILE)
    print(
        f"🧠 TDH endless music: {len(tracks)} tracks shuffled "
        f"({TDH_SILENCE_SECS}s gaps, no timer, no breaks)"
    )
    print("   pomodoro stop  →  stop music")


def _handle_log() -> None:
    """Print today's command-execution logs."""
    today_str = time.strftime("%Y-%m-%d")

    if CMD_LOG_FILE.exists():
        cmd_lines = [
            log_line.strip()
            for log_line in CMD_LOG_FILE.read_text().splitlines()
            if log_line.strip() and log_line.startswith(f"[{today_str} ")
        ]
        if cmd_lines:
            print(f"── Commands run today ({today_str}) ──")
            for line in cmd_lines:
                print(line)
            print()

    else:
        print("No command history yet.")


def _handle_help() -> None:
    """Print the full CLI usage."""
    presets = "\n".join(f"    {name}" for name in STARTUP_PRESETS)
    chains = "\n".join(f"    {name}" for name in CHAINS)
    print(
        f"""\
Pomodoro timer — Rofi-powered with polybar integration.

Usage:
    pomodoro [command]

Commands:
    pomodoro                        Launch the rofi UI (thumbnail picker, or the
                                    New session / Reset menu when one is running)
    pomodoro status                 Print polybar status line
    pomodoro toggle                 Pause/resume current session
    pomodoro stop                   Stop current session
    pomodoro next                   Skip to the next phase
    pomodoro button                 Polybar feed (tail): shows ⚡ while the
                                    running preset's phase has a command
    pomodoro run-current            Run the running preset's current phase
                                    command (the ⚡ button's click action)
    pomodoro --toggle-sound         Toggle music without changing the timer
                                    (--toogle-sound is also accepted)
    pomodoro log                    Show today's command log
    pomodoro commands [on|off|toggle|status]
                                    Enable/disable event commands globally
                                    (takes effect immediately, even mid-session)
    pomodoro random                 Play all videos randomly (background)
    pomodoro skip_random            Skip to the next random video
    pomodoro -tdh                   Endless shuffled music from presets/videos
                                    (no timer, no breaks; stop with `pomodoro stop`)
    pomodoro start [options]        Start a session with CLI arguments
    pomodoro <preset> [--from N] [--test]
                                    Run a startup preset; --from N starts at the
                                    Nth schedule entry (1-based); --test makes
                                    every phase 7s to check event commands
    pomodoro <chain>                Run a chain of sessions back-to-back

Flags:
    -h, --help                      Show this help
    -list, --list                   List video presets, arc sources, startup
                                    presets, chains, and commands
    --preset-time                   Print total work and break time for each
                                    startup preset
    --command <name>                Run a named command (see --list)

Start options (start / direct flags):
    --video, -v <value>             (required) video filename, "random", "arc",
                                    "past_arc", or "cliamp"
    --rhythm, -r <rhythm>           "default" or work-break (e.g. "25-5")
    --count, -c <n>                 Number of pomodoros
    --warmup, -w <secs>             Warm-up seconds
    --audio, -a                     Play audio only (no video, uses mp3)

Presets ({len(STARTUP_PRESETS)}) — run pomodoro --list for details:
{presets}

Chains ({len(CHAINS)}):
{chains}

Examples:
    pomodoro                                  # UI: picker / session menu
    pomodoro night --from 4                   # preset from its 4th entry
    pomodoro --video random --rhythm 50-10 -c 4
    pomodoro --video arc --audio
    pomodoro --video cliamp                   # lofi radio
    pomodoro --list
    pomodoro --command nets"""
    )


def _handle_list() -> None:
    """Print the video presets, arc sources, startup presets, and chains."""
    # ── Video presets ──────────────────────────────────────────────────────
    print("🎬 Video presets (POMODORO_DEFAULTS)")
    print(f"  {'video':<28} {'rhythm':<34} {'warmup':>8}  file")
    print("-" * 72)
    for entry in POMODORO_DEFAULTS:
        video = entry[0]
        if isinstance(entry[1], list):
            # rhythm-list style: [(work, break[, reps]), ..., warm_up]
            warm_up = entry[1][-1]
            parts = []
            for tup in entry[1][:-1]:
                work, break_ = tup[0], tup[1]
                reps = tup[2] if len(tup) >= 3 else 1
                seg = f"{work}/{break_}"
                if reps > 1:
                    seg += f" ×{reps}"
                parts.append(seg)
            rhythm = " → ".join(parts)
        else:
            work, break_, reps = entry[1], entry[2], entry[3]
            warm_up = entry[4] if len(entry) >= 5 else 0
            rhythm = f"{work}/{break_} ×{reps}"
        status = "✓" if (POMO_DIR / video).exists() else "✗ missing"
        print(f"  {video:<28} {rhythm:<34} {f'{warm_up:g}s':>8}  {status}")

    # ── Special video sources ──────────────────────────────────────────────
    print()
    print("📀 Special video sources (--video <value>)")
    arc_status = "✓" if ARC_SOUNDTRACK.exists() else "✗ missing"
    print(f"  {'arc / CURRENT_ARC':<20} ARC soundtrack  {ARC_SOUNDTRACK}  {arc_status}")
    past_status = "✓" if PAST_ARC_FILE.exists() else "✗ missing"
    print(
        f"  {'past_arc / PAST_ARC':<20} music folder    {PAST_ARC_FILE}  {past_status}"
    )
    print(f"  {'cliamp / lofi':<20} CLIAMP lofi radio ({CLIAMP_LOFI_URL})")
    print(f"  {'random':<20} random video from {POMO_DIR}")

    # ── Startup presets ────────────────────────────────────────────────────
    print()
    print("🚀 Startup presets (pomodoro <preset>)")
    for name, preset in STARTUP_PRESETS.items():
        marker = " 🔊" if preset.say_label else ""
        print(f"  {name:<20} {preset.description}{marker}")

    # ── Chains ─────────────────────────────────────────────────────────────
    print()
    print("⛓  Chains (pomodoro <chain>)")
    for name, chain in CHAINS.items():
        print(f"  {name:<20} {chain.description or '—'}")

    # ── Commands ─────────────────────────────────────────────────────────────
    print()
    print("🖥  Commands (pomodoro --command <name>)")
    for name, cmd in COMMANDS.items():
        print(f"  {name:<20} {cmd}")


def _handle_commands(args: list[str]) -> None:
    """Enable, disable, or inspect global event-command execution."""
    action = args[0].lower() if args else "toggle"

    if action in ("on", "enable", "enabled", "true", "1"):
        set_commands_enabled(True)
        print("Event commands enabled.")
    elif action in ("off", "disable", "disabled", "false", "0"):
        set_commands_enabled(False)
        print("Event commands disabled.")
    elif action == "toggle":
        enabled = not commands_enabled()
        set_commands_enabled(enabled)
        print(f"Event commands {'enabled' if enabled else 'disabled'}.")
    elif action in ("status", "show"):
        status = "enabled" if commands_enabled() else "disabled"
        print(f"Event commands are {status}.")
    else:
        print(
            "usage: pomodoro commands [on|off|toggle|status]",
            file=sys.stderr,
        )
        sys.exit(1)


def _handle_command(name: str) -> None:
    """Run a named command from the COMMANDS registry (fire and forget)."""
    cmd = COMMANDS.get(name)
    if cmd is None:
        print(
            f"Unknown command: {name!r}. Available: {', '.join(COMMANDS)}",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"▶ Running '{name}'...")
    subprocess.Popen(
        cmd,
        shell=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _handle_toggle_sound() -> None:
    """Toggle the active session's music without changing the timer."""
    ctrl = TimerController(cmd_runner=_runner_for_active_session())
    if not ctrl.toggle_sound():
        print(
            "No active session or the session's music player is unavailable.",
            file=sys.stderr,
        )
        sys.exit(1)


PRESET_BUTTON_ICON = "⚡"


def _current_preset_command() -> str | None:
    """Return the command of the running preset's current schedule entry.

    None when no startup preset is running, or the current entry has no
    command attached (the optional third item of a ScheduleEntry).
    """
    if not STATE_FILE.exists():
        return None
    state = PomodoroState.load(STATE_FILE)
    preset = STARTUP_PRESETS.get(state.preset)
    if preset is None:
        return None
    # Breaks: `current` was already bumped to the next session. Work and
    # the final reflect still point at the entry being worked on.
    idx = state.current - (2 if state.phase == "break" else 1)
    if not 0 <= idx < len(preset.schedule):
        return None
    entry = preset.schedule[idx]
    if len(entry) < 3 or entry[2] is None:
        return None
    command = entry[2][0]
    return command if command and command.strip() else None


def _button_line() -> str:
    """Polybar button text: an icon while the current preset entry has a command."""
    return PRESET_BUTTON_ICON if _current_preset_command() else ""


def _handle_run_current() -> None:
    """Run the current preset schedule entry's command (fire and forget).

    A manual click, so it runs even when event commands are disabled.
    """
    command = _current_preset_command()
    if command is None:
        print("No startup preset command for the current phase.", file=sys.stderr)
        sys.exit(1)
    subprocess.Popen(
        command,
        shell=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _run_subcommand(args: list[str]) -> None:
    """Handle polybar subcommands: status, toggle, stop, next, start."""
    cmd = args[0] if args else ""
    ctrl = TimerController(cmd_runner=_runner_for_active_session())

    if cmd == "status":
        print(_status_line())
    elif cmd == "watch":
        # Long-lived polybar feed (module with `tail = true`): one process
        # instead of a fresh Python start-up every second. _status_line()
        # still runs the expired-phase handling on each tick.
        while True:
            try:
                print(_status_line(), flush=True)
            except BrokenPipeError:
                return
            except Exception:
                print("", flush=True)
            time.sleep(1)
    elif cmd == "button":
        # Long-lived polybar feed (`tail = true`) for the run-current button
        while True:
            try:
                print(_button_line(), flush=True)
            except BrokenPipeError:
                return
            except Exception:
                print("", flush=True)
            time.sleep(1)
    elif cmd == "run-current":
        _handle_run_current()
    elif cmd == "toggle":
        ctrl.toggle()
    elif cmd == "stop":
        ctrl.clear_state()
    elif cmd == "next":
        ctrl.skip_phase()
    elif cmd == "start":
        _handle_start(args[1:])
    elif cmd == "log":
        _handle_log()
    elif cmd == "commands":
        _handle_commands(args[1:])
    elif cmd == "random":
        _handle_random()
    elif cmd in ("tdh", "-tdh", "--tdh"):
        _handle_tdh()
    elif cmd == "skip_random":
        SKIP_RANDOM_FILE.touch()
    elif cmd in STARTUP_PRESETS:
        _handle_startup_preset(cmd, *_parse_preset_flags(args[1:]))
    elif cmd in CHAINS:
        _handle_chain(cmd)
    else:
        print(
            "usage: pomodoro {status|toggle|stop|next|start|log|commands|"
            "random|<preset>|<chain>}   (pomodoro --help for all options)",
            file=sys.stderr,
        )
        sys.exit(1)


# ── Main menu loop ─────────────────────────────────────────────────────────


def _quotes_heard_today() -> list[str]:
    """Quote arcs already heard today (shared with the quotes tool)."""
    import json
    from datetime import date

    try:
        data = json.loads(QUOTES_STATE_FILE.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict) or data.get("date") != date.today().isoformat():
        return []
    heard = data.get("heard", [])
    return heard if isinstance(heard, list) else []


def _mark_quote_heard(arc_name: str) -> None:
    """Record a quote arc as heard today, honouring the one-per-arc limit."""
    import json
    from datetime import date

    heard = _quotes_heard_today()
    if arc_name not in heard:
        heard.append(arc_name)
    QUOTES_STATE_FILE.write_text(
        json.dumps({"date": date.today().isoformat(), "heard": heard})
    )


def _music_choices() -> list[tuple[str, dict]]:
    """Music sources selectable mid-session: (label, switch_music kwargs)."""
    choices: list[tuple[str, dict]] = [
        ("lofi", {"video": "CLIAMP", "cliamp_mode": True}),
        (
            "current-arc",
            {"video": str(ARC_SOUNDTRACK), "arc_mode": True},
        ),
        (
            "current-arc-energyzed",
            {
                "video": str(ARC_ENERGYZING),
                "arc_mode": True,
                "silence_secs": 25,
            },
        ),
        (
            "past-arc-ost",
            {
                "video": str(ARC_SOUNDTRACKS_PAST),
                "arc_mode": True,
                "silence_secs": ARC_SILENCE_SECONDS,
            },
        ),
        (
            "past-arc-ost-energyzed",
            {
                "video": str(ARC_ENERGYZING_PAST),
                "arc_mode": True,
                "silence_secs": 30,
            },
        ),
        (
            "music-ost",
            {
                "video": str(PAST_ARC_FILE),
                "arc_mode": True,
                "silence_secs": 240,  # 4 min gaps
            },
        ),
    ]
    # Consolidated energyzed music from the local music/energyzing dir
    choices.append(
        (
            "music-ost-energyzed",
            {"video": str(MUSIC_ENERGYZING), "arc_mode": True, "silence_secs": 25},
        )
    )
    # The noon ritual's soundtrack, with the preset's own silence gap
    noon = STARTUP_PRESETS.get("noon_ritual_spring_thinker")
    if noon is not None and noon.start_dir:
        choices.append(
            (
                "noon-ritual",
                {
                    "video": noon.start_dir,
                    "arc_mode": ARC_DIR_SEP in noon.start_dir
                    or Path(noon.start_dir).is_dir(),
                    "audio_only": True,
                    "silence_secs": noon.silence_secs,
                },
            )
        )
    if QUOTES_DIR.is_dir():
        heard = set(_quotes_heard_today())
        for arc in sorted(d for d in QUOTES_DIR.iterdir() if d.is_dir()):
            if arc.name in heard:
                continue  # daily limit: each quote arc once per day
            choices.append(
                (
                    f"quotes-{arc.name.lower().replace('_', '-')}",
                    {
                        "video": str(arc),
                        "arc_mode": True,
                        "silence_secs": QUOTES_SILENCE_SECS,
                        "once": True,  # no loop; then back to prior music
                    },
                )
            )
    if POMO_DIR.is_dir():
        for mp3 in sorted(POMO_DIR.glob("*.mp3")):
            name = mp3.stem.lower().replace("_", "-")
            if name == "dr-old":
                continue
            # Prefer the sibling video path so per-video rules still match
            video = next(
                (
                    str(mp3.with_suffix(ext))
                    for ext in (".mp4", ".webm")
                    if mp3.with_suffix(ext).exists()
                ),
                str(mp3),
            )
            choices.append((name, {"video": video, "audio_only": True}))
    return choices


def _handle_change_music(ctrl: TimerController) -> bool:
    """Rofi menu to swap the music of a running session. True if switched."""
    choices = _music_choices()
    labels = [label for label, _ in choices] + [BACK_LABEL]
    picked = rofi_menu("Change music", labels, no_custom=True)
    if picked is None or picked == BACK_LABEL:
        return False
    for label, kwargs in choices:
        if label == picked:
            if ctrl.switch_music(**kwargs):
                if Path(kwargs["video"]).parent == QUOTES_DIR:
                    _mark_quote_heard(Path(kwargs["video"]).name)
                notify("🍅 Pomodoro", f"Music → {label} (timer unchanged)")
                return True
    return False


def _session_has_music(state: PomodoroState) -> bool:
    """Music sessions only — not fullscreen video pomodoros."""
    return state.cliamp_mode or state.arc_mode or state.audio_only


def _run_ui() -> None:
    """Launch the rofi UI.

    With no session: go straight to the regular video picker (thumbnails).
    With a session running: offer New session / Reset everything.
    """
    ctrl = TimerController(cmd_runner=_cmd_runner)

    while True:
        if STATE_FILE.exists():
            options = ["▶  New session"]
            if _session_has_music(PomodoroState.load(STATE_FILE)):
                options.append("🎵  Change music")
            options.append("🔄  Reset everything")
            action = rofi_menu("Pomodoro", options, no_custom=True)
            if action is None:
                sys.exit(0)
            if action.startswith("🎵"):
                if _handle_change_music(ctrl):
                    sys.exit(0)
            elif action.startswith("▶"):
                if _handle_new_session(ctrl):
                    sys.exit(0)
            elif action.startswith("🔄"):
                ctrl.clear_state()
                notify("🍅 Pomodoro", "All state cleared.")
        else:
            # No session → the regular video picker with thumbnails
            _handle_new_session(ctrl)
            sys.exit(0)


# ── Entry point ───────────────────────────────────────────────────────────


def main() -> None:
    args = sys.argv[1:]
    if args:
        # -h / --help  →  full usage
        if args[0] in ("-h", "--help", "help"):
            _handle_help()
        # -log / --log  →  show today's command log
        elif args[0] in ("-log", "--log"):
            _handle_log()
        # -list / --list  →  show video presets
        elif args[0] in ("-list", "--list"):
            _handle_list()
        elif args[0] in ("--preset-time", "--preset_time"):
            print_preset_times()
        elif args[0] in ("--toggle-sound", "--toogle-sound"):
            _handle_toggle_sound()
        elif args[0] in ("-tdh", "--tdh"):
            _handle_tdh()
        # --command <name>  →  run a named command
        elif args[0] in ("--command", "-command"):
            if len(args) < 2:
                print("usage: pomodoro --command <name>", file=sys.stderr)
                sys.exit(1)
            _handle_command(args[1])
        elif args[0].startswith("-"):
            _handle_start(args)
        else:
            _run_subcommand(args)
    else:
        _run_ui()


if __name__ == "__main__":
    main()
