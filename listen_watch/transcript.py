"""保留 ASR 原始结果、分句和说话人；编号仅在同一份录音内有效。"""
import hashlib
import json
import math
import os
import tempfile
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional


def source_id(path: Path) -> str:
    # 同一录音从 iCloud 再次落地时路径不变，不依赖下载时的 mtime。
    return hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:24]


def atomic_write(path: Path, content: str, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=".listen-watch-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if not private and path.exists():
            os.chmod(name, path.stat().st_mode & 0o777)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def timestamp(ms: Optional[int]) -> str:
    if ms is None:
        return "时间未知"
    seconds = max(0, int(ms)) // 1000
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes:02d}:{seconds:02d}"


@dataclass
class Utterance:
    text: str
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None
    speaker: Optional[str] = None


@dataclass
class Transcript:
    text: str
    utterances: List[Utterance] = field(default_factory=list)
    provider: str = "doubao"
    request_id: str = ""
    speaker_requested: bool = False
    ssd_version: str = ""
    raw: dict = field(default_factory=dict)
    source_size: int = 0
    terminal_reason: str = ""

    @property
    def speaker_separated(self) -> bool:
        return self.utterances_cover_text and all(u.speaker is not None for u in self.utterances)

    @property
    def utterances_cover_text(self) -> bool:
        normalize = lambda s: "".join(re.findall(r"\w", s))
        return bool(self.utterances) and normalize(self.text) == normalize("".join(u.text for u in self.utterances))

    @property
    def speaker_count(self) -> int:
        return len({u.speaker for u in self.utterances if u.speaker is not None})

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict):
        values = dict(data)
        values["utterances"] = [Utterance(**u) for u in values.get("utterances", [])]
        return cls(**values)

    def lines(self) -> List[str]:
        units = self.utterances or [Utterance(self.text)]
        return [
            f"[u{i:05d}] [{timestamp(u.start_ms)}–{timestamp(u.end_ms)}] "
            f"【{'说话人 ' + u.speaker if u.speaker is not None else '说话人未区分'}】{u.text}"
            for i, u in enumerate(units, 1)
        ]


def parse_result(data: dict, request_id: str = "", ssd_version: str = "") -> Transcript:
    result = data.get("result") or {}
    units = []

    def milliseconds(value):
        try:
            number = float(value)
            return int(number) if math.isfinite(number) and number >= 0 else None
        except (TypeError, ValueError, OverflowError):
            return None

    for item in result.get("utterances") or []:
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        additions = item.get("additions") or {}
        speaker = additions.get("speaker")
        # 正式字段是 additions.speaker；兼容部分链路返回的 speaker_id。
        if speaker is None:
            speaker = item.get("speaker_id", additions.get("speaker_id"))
        speaker = str(speaker).strip() if speaker is not None else None
        if speaker in ("", "-1", "unknown", "None"):
            speaker = None
        units.append(Utterance(text, milliseconds(item.get("start_time")),
                               milliseconds(item.get("end_time")), speaker))
    return Transcript(
        text=str(result.get("text") or "").strip() or "".join(u.text for u in units),
        utterances=units, request_id=request_id, speaker_requested=True,
        ssd_version=ssd_version, raw=data,
    )


def transcript_path(path: Path) -> Path:
    root = Path(os.getenv("TRANSCRIPT_DIR") or str(Path.home() / ".listen_watch/transcripts")).expanduser()
    return root / (source_id(path) + ".json")


def save_transcript(path: Path, transcript: Transcript) -> Path:
    transcript.source_size = path.stat().st_size
    target = transcript_path(path)
    atomic_write(target, json.dumps(transcript.to_dict(), ensure_ascii=False, indent=2), private=True)
    atomic_write(target.with_suffix(".txt"), "\n".join(transcript.lines()) + "\n", private=True)
    return target


def load_transcript(path: Path) -> Optional[Transcript]:
    target = transcript_path(path)
    if not target.exists():
        return None
    transcript = Transcript.from_dict(json.loads(target.read_text(encoding="utf-8")))
    if transcript.source_size and path.exists() and transcript.source_size != path.stat().st_size:
        return None
    return transcript
