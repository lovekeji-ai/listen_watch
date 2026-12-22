import logging
import logging.handlers
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Optional
from dotenv import load_dotenv
from mutagen.mp4 import MP4, MP4StreamInfoError
from listen_watch.watcher import VoiceMemoWatcher
from listen_watch.db import (
    init_db, is_processed, mark_success, mark_skipped, mark_failed, get_unprocessed,
    get_transcription, save_transcription,
    save_file_info,
)

# 后台以项目配置为准，避免 macOS 启动环境遗留乱码或过期目录。
# 被 CLI/测试导入时仍允许调用方提供临时环境覆盖。
load_dotenv(Path(__file__).resolve().parent / ".env", override=__name__ == "__main__")

# ── 日志配置 ──────────────────────────────────────────────────────
LOG_DIR = Path.home() / ".listen_watch"
LOG_DIR.mkdir(parents=True, exist_ok=True)

_formatter = logging.Formatter(
    "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# 控制台
_console = logging.StreamHandler()
_console.setFormatter(_formatter)

# 运行日志（按天滚动，保留 7 天）
_run_handler = logging.handlers.TimedRotatingFileHandler(
    LOG_DIR / "listen_watch.log", when="midnight", backupCount=15, encoding="utf-8"
)
_run_handler.setFormatter(_formatter)

# 错误日志（按天滚动，保留 15 天）
_err_handler = logging.handlers.TimedRotatingFileHandler(
    LOG_DIR / "error.log", when="midnight", backupCount=15, encoding="utf-8"
)
_err_handler.setLevel(logging.ERROR)
_err_handler.setFormatter(_formatter)

logging.basicConfig(level=logging.INFO, handlers=[_console, _run_handler, _err_handler])
logger = logging.getLogger(__name__)

# ── 配置 ──────────────────────────────────────────────────────────
VOICE_MEMOS_DIR = os.getenv(
    "VOICE_MEMOS_DIR",
    str(Path.home() / "Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings"),
)
# MAX_TRANSCRIBE_MINUTES 仅作为旧配置的兼容默认值，不再跳过长录音。
MEETING_THRESHOLD_MINUTES = float(os.getenv("MEETING_THRESHOLD_MINUTES", os.getenv("MAX_TRANSCRIBE_MINUTES", "10")))
if MEETING_THRESHOLD_MINUTES <= 0:
    MEETING_THRESHOLD_MINUTES = 10
MIN_TRANSCRIBE_SECONDS = float(os.getenv("MIN_TRANSCRIBE_SECONDS", "3"))

RETRY_DELAYS = [5, 15, 45]  # 指数退避间隔（秒）


class EmptyTranscriptionError(Exception):
    """音频转写结果为空，应主动跳过而非重试。"""


# ── 工具函数 ──────────────────────────────────────────────────────
def ensure_directory_readable(path: Path, label: str) -> None:
    """校验目录存在且可读，失败时抛出带指引的异常。"""
    expanded = path.expanduser()
    if not expanded.exists():
        raise FileNotFoundError(f"{label}不存在: {expanded}")
    try:
        next(expanded.iterdir(), None)
    except PermissionError as e:
        raise PermissionError(
            f"{label}无读取权限: {expanded}。"
            "请在 macOS 系统设置 -> 隐私与安全性 中为运行该程序的 Python/终端/启动代理授予 Full Disk Access，"
            "并确认该目录已允许访问。"
        ) from e


def ensure_file_read_write(path: Path, label: str) -> None:
    """校验目标文件可读写，失败时抛出带指引的异常。"""
    expanded = path.expanduser()
    if not expanded.exists():
        raise FileNotFoundError(f"{label}不存在: {expanded}")
    try:
        with expanded.open("r+", encoding="utf-8"):
            pass
    except PermissionError as e:
        raise PermissionError(
            f"{label}无读写权限: {expanded}。"
            "请在 macOS 系统设置 -> 隐私与安全性 中为运行该程序的 Python/终端/启动代理授予 Documents/Full Disk Access 权限，"
            "或将 Obsidian 仓库移动到无额外权限限制的位置。"
        ) from e


def parse_recorded_at(path: Path) -> Optional[datetime]:
    """从文件名解析录制时间，格式 YYYYMMDD HHMMSS-...，失败返回 None。"""
    m = re.match(r"(\d{8})\s(\d{6})", path.stem)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return None


def get_audio_duration_seconds(path: Path) -> Optional[float]:
    """返回音频时长（秒），读取失败返回 None。"""
    try:
        audio = MP4(path)
        return audio.info.length
    except (MP4StreamInfoError, Exception) as e:
        logger.warning("无法读取音频时长 %s: %s", path.name, e)
        return None


def _title_from_voice_memos_db(path: Path) -> Optional[str]:
    """从录音同目录的 CloudRecordings.db 只读查询标题，查不到返回 None。"""
    db_path = path.parent / "CloudRecordings.db"
    if not db_path.exists():
        return None
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
            # 列名虽叫 ENCRYPTED，实际是明文标题；ZCUSTOMLABEL 在新版里只是时间戳。
            row = conn.execute(
                "SELECT ZENCRYPTEDTITLE FROM ZCLOUDRECORDING WHERE ZPATH = ?", (path.name,)
            ).fetchone()
    except sqlite3.Error as e:
        logger.warning("无法从语音备忘录数据库读取标题 %s: %s", path.name, e)
        return None
    return (row[0] or None) if row else None


def get_memo_title(path: Path) -> Optional[str]:
    """读取录音标题：优先 m4a 元数据（©nam），新版系统不再写入该字段时查语音备忘录数据库。"""
    try:
        titles = (MP4(path).tags or {}).get("©nam")
        if titles and titles[0]:
            return titles[0]
    except Exception as e:
        logger.warning("无法读取录音标题 %s: %s", path.name, e)
    return _title_from_voice_memos_db(path)


# ── 核心处理 ──────────────────────────────────────────────────────
def _transcribe_with_fallback(path: Path, meeting: bool = False):
    """主路：豆包；豆包抛异常或返回空 → 用本地 whisper 兜底（若已配置）。"""
    from listen_watch.transcriber import transcribe_detailed, TranscriptionPending
    from listen_watch.transcript import Transcript, save_transcript
    from listen_watch import local_whisper

    primary_error: Optional[Exception] = None
    result = Transcript(text="")
    try:
        result = transcribe_detailed(path, meeting=meeting, deferred=True)
    except TranscriptionPending:
        raise  # 等待中的任务不是失败，不触发无说话人的本地兜底。
    except Exception as e:
        primary_error = e
        logger.warning("豆包转写异常: %s", e)

    if result.text.strip():
        return result
    if result.terminal_reason == "silent_audio":
        return result  # 服务已明确判为无有效语音，不进入会失败/重复收费的兜底重试。

    if not local_whisper.is_enabled():
        if primary_error is not None:
            raise primary_error
        return result

    logger.info("豆包结果不可用，启用本地 whisper 兜底: %s", path.name)
    try:
        result = Transcript(text=local_whisper.transcribe(path), provider="local_whisper")
        if result.text.strip():
            save_transcript(path, result)
            logger.warning("使用本地兜底结果，未提供说话人信息: %s", path.name)
        return result
    except Exception as e:
        logger.error("本地 whisper 兜底也失败: %s", e)
        if primary_error is not None:
            raise primary_error
        raise


def _process_once(path: Path, duration: Optional[float] = None) -> None:
    from listen_watch.locking import file_lock
    from listen_watch.transcriber import TranscriptionPending
    try:
        with file_lock("recording:" + str(path.resolve()), blocking=False):
            _process_once_locked(path, duration)
    except BlockingIOError as exc:
        raise TranscriptionPending(retry_after=5) from exc


def _process_once_locked(path: Path, duration: Optional[float] = None) -> None:
    """短录音写日记原文，长录音合并归档整理稿与逐字稿。"""
    from listen_watch.processor import ProcessedMemo
    from listen_watch.obsidian import append_memo, append_entry
    from listen_watch.transcript import Transcript, load_transcript, save_transcript, source_id

    recorded_at = parse_recorded_at(path) or datetime.fromtimestamp(path.stat().st_mtime)
    if duration is None:
        duration = get_audio_duration_seconds(path)
    if duration is None:
        raise ValueError("无法确认录音时长，保留待处理，避免误分流")
    meeting = duration > MEETING_THRESHOLD_MINUTES * 60

    transcript = load_transcript(path)
    if transcript is None:
        cached_text = get_transcription(path)
        if cached_text:
            logger.info("使用缓存转写结果: %s", path.name)
            transcript = Transcript(text=cached_text, provider="legacy_cache")
            save_transcript(path, transcript)
        else:
            transcript = _transcribe_with_fallback(path, meeting=meeting)
            save_transcription(path, transcript.text)
            logger.info("转写结果已保存: %s (%d 字)", path.name, len(transcript.text))

    if not transcript.text or not transcript.text.strip():
        raise EmptyTranscriptionError(f"转写结果为空: {path.name}")

    memo_title = get_memo_title(path) or ""
    if memo_title:
        logger.info("录音标题: %s", memo_title)
    if meeting:
        from listen_watch.meeting import write_meeting
        target, entry = write_meeting(path, transcript, recorded_at, duration, memo_title)
        append_entry(entry, recorded_at, source_id(path))
        logger.info("长录音整理稿和逐字稿已入库，已写入日记引用: %s", target.name)
        return
    memo = ProcessedMemo(
        title="",
        summary="",
        todos=[],
        cleaned_text="",
        original_text=transcript.text,
        memo_title=memo_title,
    )

    append_memo(memo, recorded_at=recorded_at, source_key=source_id(path))


def _get_today_unprocessed() -> list:
    """返回今天录制的、尚未成功处理的音频文件列表。"""
    today = datetime.now().date()
    result = []
    for p in get_unprocessed(Path(VOICE_MEMOS_DIR)):
        recorded_at = parse_recorded_at(p)
        if recorded_at:
            file_date = recorded_at.date()
        else:
            try:
                file_date = datetime.fromtimestamp(p.stat().st_mtime).date()
            except OSError:
                continue
        if file_date == today:
            result.append(p)
    return result


def on_new_memo(path: Path) -> None:
    """新录音文件就绪后的处理入口，含重复检测和指数退避重试。"""
    from listen_watch.transcriber import TranscriptionPending
    if is_processed(path):
        logger.info("已处理过，跳过: %s", path.name)
        return

    size_kb = path.stat().st_size / 1024
    recorded_at = parse_recorded_at(path)

    if recorded_at and recorded_at.date() != datetime.now().date():
        logger.info(
            "录音日期 %s 与今天 %s 不一致，将写入对应日期的日记",
            recorded_at.strftime("%Y-%m-%d"),
            datetime.now().date(),
        )
    elif not recorded_at:
        logger.warning("无法从文件名解析录制时间，将使用当前时间: %s", path.name)

    duration = get_audio_duration_seconds(path)
    if duration is not None:
        minutes, seconds = divmod(int(duration), 60)
        logger.info(">>> 新备忘录就绪: %s (%.1f KB, %d:%02d)", path.name, size_kb, minutes, seconds)
    else:
        logger.info(">>> 新备忘录就绪: %s (%.1f KB, 时长未知)", path.name, size_kb)

    save_file_info(path, get_memo_title(path), duration)

    if duration is None:
        mark_failed(path)
        raise ValueError(f"无法读取录音时长，稍后重试: {path.name}")
    if duration >= 5 * 3600:
        mark_failed(path)
        raise ValueError("录音达到豆包单文件 5 小时限制，请拆分后处理")

    if MIN_TRANSCRIBE_SECONDS > 0 and duration is not None and duration < MIN_TRANSCRIBE_SECONDS:
        logger.info(
            "文件时长 %.1fs 低于阈值 %.0fs，跳过转写: %s",
            duration, MIN_TRANSCRIBE_SECONDS, path.name,
        )
        mark_skipped(path)
        return

    last_error = None
    for attempt, delay in enumerate(RETRY_DELAYS, start=1):
        try:
            _process_once(path, duration)
            mark_success(path)
            return
        except TranscriptionPending:
            raise
        except EmptyTranscriptionError:
            mark_skipped(path)
            logger.info("转写为空，已跳过（不重试）: %s", path.name)
            return
        except Exception as e:
            last_error = e
            logger.warning("处理失败（第 %d 次），%d 秒后重试: %s", attempt, delay, e)
            time.sleep(delay)

    # 3 次均失败
    mark_failed(path)
    logger.error(
        "处理失败，已达最大重试次数，跳过文件 %s: %s",
        path.name, last_error, exc_info=True,
    )
    raise RuntimeError(f"录音处理失败，稍后重试: {path.name}") from last_error


# ── 入口 ──────────────────────────────────────────────────────────
def run():
    init_db()
    logger.info("listen_watch 启动")
    logger.info("运行配置: resource=%s, 日记目录=%s", os.getenv("VOLCENGINE_RESOURCE_ID", "volc.bigasr.auc"),
                os.getenv("OBSIDIAN_JOURNAL_DIR", ""))
    logger.info("长录音整理与分类: Codex CLI (%s)", os.getenv("MEETING_CODEX_MODEL") or "默认模型")
    try:
        ensure_directory_readable(Path(VOICE_MEMOS_DIR), "Voice Memos 监听目录")
        journal_probe_date = datetime.now()
        ensure_directory_readable(Path(os.getenv("OBSIDIAN_JOURNAL_DIR", "")).expanduser(), "Obsidian 日记目录")
        from listen_watch.obsidian import _journal_path
        ensure_file_read_write(_journal_path(journal_probe_date), "当天 Obsidian 日记文件")
    except (PermissionError, FileNotFoundError) as e:
        logger.warning("启动校验未通过（将在运行中重试）: %s", e)

    from listen_watch.work_queue import WorkQueue
    queue = WorkQueue(on_new_memo, lambda p: (get_audio_duration_seconds(p) or 0) > MEETING_THRESHOLD_MINUTES * 60)
    queue.start()

    # 补处理未成功的文件；历史 skipped 保持原样，由清单核对后单独补录。
    missed = get_unprocessed(Path(VOICE_MEMOS_DIR))
    if missed:
        logger.info("发现 %d 个未处理文件，开始补处理...", len(missed))
        for p in missed:
            queue.submit(p)

    watcher = VoiceMemoWatcher(VOICE_MEMOS_DIR, queue.submit)
    try:
        watcher.run_forever(on_tick=lambda: [queue.submit(p) for p in _get_today_unprocessed()])
    finally:
        queue.stop()
    logger.info("listen_watch 已退出")


if __name__ == "__main__":
    from listen_watch.locking import file_lock
    try:
        with file_lock("listen-watch-daemon", blocking=False):
            run()
    except BlockingIOError:
        logger.info("listen_watch 已在运行，退出重复实例")
