"""显式执行接口验证/预览，或只读列出历史长录音。不会批量补录。"""
import argparse
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")


def report(output):
    from listen_watch.db import DB_PATH
    from listen_watch.meeting import family_directory, meeting_directory
    threshold = float(os.getenv("MEETING_THRESHOLD_MINUTES", "10")) * 60
    work, family = meeting_directory(), family_directory()
    with sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True) as con:
        rows = con.execute(
            "SELECT file_path, memo_title, duration_seconds, status FROM processed_files "
            "WHERE duration_seconds > ? AND status IN ('skipped', 'pending', 'failed') ORDER BY file_path DESC",
            (threshold,),
        ).fetchall()
    lines = ["# 历史长录音核对清单", "", "只读清单，未改处理状态，未转写或入库。同日整理稿仅作查重候选。", ""]
    records = []
    for filename, title, duration, status in rows:
        path = Path(filename)
        try:
            date = datetime.strptime(path.name[:8], "%Y%m%d").strftime("%Y-%m-%d")
        except ValueError:
            date = "日期未知"
        candidates = sorted({p.stem for p in work.glob(date + "*.md")} |
                            {p.stem for p in family.rglob(date + "*.md")})
        record = {"path": filename, "title": title, "minutes": round(duration / 60, 1),
                  "status": status, "source_exists": path.exists(), "same_day_candidates": candidates}
        records.append(record)
        lines += [f"## {date} · {title or path.stem} · {duration / 60:.1f} 分钟", "",
                  f"- 状态：{status}；源文件{'存在' if path.exists() else '缺失'}",
                  f"- [录音文件]({path.as_uri()})",
                  "- 同日已有整理稿：" + ("、".join(candidates) if candidates else "无"), ""]
    target = Path(output).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines), encoding="utf-8")
    target.with_suffix(".json").write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已生成只读清单：{target}；共 {len(rows)} 条")


def probe(path, preview=False, output=None):
    from main import get_audio_duration_seconds, get_memo_title, parse_recorded_at
    from listen_watch.transcriber import transcribe_detailed, TranscriptionPending
    from listen_watch.transcript import source_id, transcript_path
    path = Path(path).expanduser().resolve()
    duration = get_audio_duration_seconds(path)
    if duration is None:
        raise ValueError("无法确认录音时长")
    threshold = float(os.getenv("MEETING_THRESHOLD_MINUTES", "10")) * 60
    try:
        transcript = transcribe_detailed(path, meeting=duration > threshold, deferred=True)
    except TranscriptionPending:
        print("任务仍在处理中。稍后再次运行同一命令，会继续查询原任务，不重复提交。")
        return
    metrics = {"file": path.name, "duration_minutes": round(duration / 60, 1),
               "provider": transcript.provider, "request_id": transcript.request_id,
               "ssd_version": transcript.ssd_version, "sentences": len(transcript.utterances),
               "speaker_ids": sorted({u.speaker for u in transcript.utterances if u.speaker is not None}),
               "sentences_without_speaker": sum(u.speaker is None for u in transcript.utterances),
               "complete_speaker_annotations": transcript.speaker_separated,
               "utterances_cover_whole_text": transcript.utterances_cover_text,
               "raw_response": str(transcript_path(path))}
    print(json.dumps(metrics, ensure_ascii=False, indent=2))
    if not preview:
        return
    from listen_watch import obsidian
    from listen_watch.meeting import vault_root, write_meeting
    original_vault = vault_root()
    root = Path(output).expanduser().resolve() if output else Path.home() / ".listen_watch/previews" / source_id(path)
    os.environ["MEETING_GLOSSARY_PATH"] = str(original_vault / "10 工作/0 人物与术语.md")
    os.environ["OBSIDIAN_MEETING_DIR"] = str(root / "10 工作/2 会议")
    os.environ["OBSIDIAN_FAMILY_DIR"] = str(root / "4 家庭")
    os.environ["MEETING_STATE_DIR"] = str(root / "state")
    obsidian.VAULT_DIR = str(root)
    obsidian.JOURNAL_DIR = str(root / "日记")
    recorded_at = parse_recorded_at(path) or datetime.fromtimestamp(path.stat().st_mtime)
    note, entry = write_meeting(path, transcript, recorded_at, duration, get_memo_title(path) or "")
    obsidian.append_entry(entry, recorded_at, source_id(path))
    print(f"会议预览：{note}\n日记预览：{obsidian._journal_path(recorded_at)}\n正式知识库和数据库状态未修改。")


def process(path):
    from listen_watch.db import init_db, mark_pending
    from listen_watch.transcriber import TranscriptionPending
    from main import on_new_memo
    path = Path(path).expanduser().resolve(strict=True)
    init_db()
    mark_pending(path)
    try:
        on_new_memo(path)
    except TranscriptionPending:
        print("任务处理中；后台服务或再次运行此命令会继续处理同一录音。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("report", help="只读历史长录音清单")
    listing.add_argument("--output", default=str(Path.home() / ".listen_watch/backfill-report.md"))
    for name in ("probe", "preview", "process"):
        command = sub.add_parser(name, help="调用真实语音接口" if name == "probe" else "生成库外会议/日记预览")
        command.add_argument("path")
        command.add_argument("--output")
    args = parser.parse_args()
    if args.command == "report":
        report(args.output)
    elif args.command == "process":
        process(args.path)
    else:
        probe(args.path, preview=args.command == "preview", output=args.output)
