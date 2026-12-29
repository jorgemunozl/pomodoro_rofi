"""Pomodoro state — dataclass with JSON persistence."""

import json
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from pomodoro_lib.constants import ARC_SILENCE_SECONDS


@dataclass
class PomodoroState:
    end_ts: float = 0.0
    work_min: int = 25
    break_min: int = 5
    total: int = 1
    current: int = 1
    video: str = ""
    phase: str = "work"  # "work" | "break"
    warm_up_secs: int = 0  # video intro seconds before actual focus begins
    audio_only: bool = False  # play mp3 instead of video
    arc_mode: bool = False  # playlist from ARC_SOUNDTRACK with silence gaps
    silence_secs: int = ARC_SILENCE_SECONDS  # gap between ARC tracks
    return_to: dict = field(
        default_factory=dict
    )  # music to resume after a play-once source (quotes) ends; switch_music kwargs
    cliamp_mode: bool = False  # audio via the CLIAMP daemon (lofi radio) instead of mpv
    continuous_audio: bool = False  # keep audio playing through breaks (never pause)
    bell: bool = True  # play bell sounds (presets default to off)
    schedule: list = field(
        default_factory=list
    )  # [[work, break], ...] per pomodoro, empty if uniform
    schedule_labels: list = field(
        default_factory=list
    )  # per-phase labels shown in polybar status
    arc_switches: list = field(
        default_factory=list
    )  # [[at_pomodoro, dir_path], ...] — sequential ARC audio switches
    notify_color: str = "default"  # see NOTIFY_COLORS in constants.py
    notify_title: str = ""  # template: "{summary}" substituted, empty = no change
    notify_desc: str = ""  # template: "{body}" substituted, empty = no change
    notify_timeout: int = 0  # milliseconds (0 = dunst default)
    notify_phases: dict = field(
        default_factory=dict
    )  # per-phase overrides keyed by phase name
    commands: dict = field(
        default_factory=dict
    )  # merged event commands for this session
    say_label: bool = False  # announce each phase's label via gtts
    say_dir: str = ""  # cache dir for the preset's label mp3s (SOUNDS_DIR/<preset>)
    preset: str = ""  # startup preset name, empty for non-preset sessions
    tdh: bool = False  # endless randomized music mode (`pomodoro -tdh`), no timer

    @property
    def is_active(self) -> bool:
        return self.end_ts > 0

    @property
    def remaining_seconds(self) -> int:
        return max(0, int(self.end_ts - time.time()))

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self)))

    @classmethod
    def load(cls, path: Path) -> "PomodoroState":
        if path.exists():
            try:
                data = json.loads(path.read_text())
                # Only pass keys that exist on the dataclass
                valid_keys = {f.name for f in fields(cls)}
                filtered = {k: v for k, v in data.items() if k in valid_keys}
                return cls(**filtered)
            except (json.JSONDecodeError, TypeError, KeyError):
                pass
        return cls()

    def delete(self, path: Path) -> None:
        path.unlink(missing_ok=True)
