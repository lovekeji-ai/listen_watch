import os
import re
import json
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)
_journal_lock = threading.RLock()

JOURNAL_DIR = os.getenv("OBSIDIAN_JOURNAL_DIR", "")
DATE_FORMAT = os.getenv("OBSIDIAN_DATE_FORMAT", "%Y-%m-%d")
SECTION_HEADING = "## 语音记录"
VAULT_DIR = os.getenv("OBSIDIAN_VAULT_DIR", "")
DIARY_PARAGRAPH_LENGTH = 150
SENTENCE_END = re.compile(r"""(?:[。！？!?]+|\.(?=["'”’」』）)]*(?:\s|$)))["'”’」』）)]*""")


def _vault_root(journal_dir: str) -> Optional[Path]:
    """从 journal_dir 向上查找包含 .obsidian 的 vault 根目录。"""
    path = Path(journal_dir).resolve()
    while path != path.parent:
        if (path / ".obsidian").exists():
            return path
        path = path.parent
    return None


def _apply_template(template_path: Path, date: datetime) -> str:
    """读取模板文件，替换 Templater 和 Templates 插件的日期变量，返回处理后内容。"""
    if not template_path.exists():
        return ""
    content = template_path.read_text(encoding="utf-8")

    def replace_tp_date(m: re.Match) -> str:
        fmt = (m.group(1)
               .replace("YYYY", "%Y").replace("MM", "%m").replace("DD", "%d")
               .replace("HH", "%H").replace("mm", "%M").replace("ss", "%S"))
        return date.strftime(fmt)

    # Templater: <% tp.date.now("YYYY-MM-DD") %>
    content = re.sub(r'<%[- ]?\s*tp\.date\.now\("([^"]+)"\)\s*[- ]?%>', replace_tp_date, content)
    # 内置 Templates 插件: {{date}} {{time}}
    content = content.replace("{{date}}", date.strftime("%Y-%m-%d"))
    content = content.replace("{{time}}", date.strftime("%H:%M"))
    return content


def _journal_path(date: Optional[datetime] = None) -> Path:
    """返回当天日记文件的路径。"""
    d = date or datetime.now()
    filename = d.strftime(DATE_FORMAT) + ".md"
    directory = Path(JOURNAL_DIR).expanduser()
    direct = directory / filename
    if direct.exists():
        return direct
    # 历史日记部分在月份子目录，补录时不要在根目录再建一份。
    matches = sorted(directory.rglob(filename)) if directory.exists() else []
    if len(matches) > 1:
        raise ValueError(f"同日期日记有多份，请先确认写入目标: {filename}")
    return matches[0] if matches else direct


def _format_transcript(text: str) -> str:
    """在完整转写的句末分段，保留原有段落和措辞。"""
    paragraphs = []
    for paragraph in re.split(r"\n[ \t\r]*\n", text.strip()):
        start = 0
        for match in SENTENCE_END.finditer(paragraph):
            end = match.end()
            if end - start >= DIARY_PARAGRAPH_LENGTH:
                paragraphs.append(paragraph[start:end].strip())
                start = end
        remaining = paragraph[start:].strip()
        if remaining:
            paragraphs.append(remaining)
    return "\n\n".join(paragraphs)


def _format_entry(memo, recorded_at: Optional[datetime] = None) -> str:
    """将 ProcessedMemo 格式化为 Markdown 条目。"""
    from listen_watch.processor import ProcessedMemo
    t = recorded_at or datetime.now()
    time_str = t.strftime("%H:%M")

    heading = f"### {time_str}"
    if memo.memo_title:
        heading += f" · {memo.memo_title}"
    if memo.title:
        heading += f" · {memo.title}"
    lines = [heading, ""]

    if memo.summary:
        lines += [f"> {memo.summary}", ""]

    if memo.todos:
        lines += ["**待办事项**"]
        for todo in memo.todos:
            lines.append(f"- [ ] {todo}")
        lines.append("")

    lines += [_format_transcript(memo.original_text), ""]

    return "\n".join(lines)


def ensure_journal_exists(date: Optional[datetime] = None) -> Path:
    """
    确保当天日记文件存在。
    1. 从 vault 读取 daily-notes.json 获取模板路径
    2. 替换模板中的 Templater/Templates 日期变量后写入文件
    3. 模板不可用时降级为最简 # YYYY-MM-DD 文件
    返回日记文件路径（文件必然存在）。
    """
    path = _journal_path(date)
    if path.exists():
        return path

    d = date or datetime.now()
    path.parent.mkdir(parents=True, exist_ok=True)
    logger.info("当天日记文件不存在，正在创建: %s", path)

    content = ""
    vault = _vault_root(JOURNAL_DIR)
    if vault:
        cfg_path = vault / ".obsidian" / "daily-notes.json"
        if cfg_path.exists():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                template_rel = cfg.get("template", "")
                if template_rel:
                    template_path = vault / (template_rel + ".md")
                    content = _apply_template(template_path, d)
                    if content:
                        logger.info("已应用日记模板: %s", template_rel)
            except Exception as e:
                logger.warning("读取模板配置失败: %s", e)

    if not content:
        content = f"# {d.strftime(DATE_FORMAT)}\n\n"
        logger.info("模板不可用，已创建最简日记文件")

    path.write_text(content, encoding="utf-8")
    logger.info("日记文件已创建: %s", path.name)
    return path


def append_memo(memo, recorded_at: Optional[datetime] = None, source_key: str = "") -> None:
    append_entry(_format_entry(memo, recorded_at), recorded_at, source_key)


def append_entry(entry: str, recorded_at: Optional[datetime] = None, source_key: str = "") -> None:
    from listen_watch.locking import file_lock
    with _journal_lock:
        with file_lock("journal:" + str(_journal_path(recorded_at).resolve())):
            _append_entry_locked(entry, recorded_at, source_key)


def _append_entry_locked(entry: str, recorded_at: Optional[datetime], source_key: str) -> None:
    """
    将处理后的语音备忘录追加写入当天 Obsidian 日记。
    - 文件不存在：自动调用 ensure_journal_exists() 创建
    - 无 '## 语音记录' 章节：在文件末尾追加章节和条目
    - 章节已存在：在章节内末尾追加条目
    """
    path = _journal_path(recorded_at)
    if not path.exists():
        path = ensure_journal_exists(recorded_at)

    content = path.read_text(encoding="utf-8")
    if source_key:
        marker = f"<!-- listen-watch:{source_key} -->"
        if marker in content:
            logger.info("日记已包含此录音，跳过重复写入: %s", source_key)
            return
        entry = marker + "\n" + entry

    if SECTION_HEADING not in content:
        # 章节不存在，追加到文件末尾
        separator = "\n" if content.endswith("\n") else "\n\n"
        new_content = content + separator + SECTION_HEADING + "\n\n" + entry
        logger.info("未找到 '%s' 章节，已在文件末尾创建", SECTION_HEADING)
    else:
        # 章节存在，找到插入位置：--- 分隔线之前（或下一个 ## 标题之前）
        lines = content.splitlines(keepends=True)
        section_idx = None
        next_section_idx = len(lines)

        for i, line in enumerate(lines):
            if line.strip() == SECTION_HEADING:
                section_idx = i
            elif section_idx is not None and line.startswith("## "):
                next_section_idx = i
                break

        if section_idx is None:
            # 兜底：直接追加
            new_content = content.rstrip("\n") + "\n\n" + entry
        else:
            # 从下一个章节往前找 ---，在它之前插入
            insert_idx = next_section_idx
            for i in range(next_section_idx - 1, section_idx, -1):
                if lines[i].strip() == "---":
                    insert_idx = i
                    break

            before = "".join(lines[:insert_idx]).rstrip("\n")
            after = "".join(lines[insert_idx:])
            new_content = before + "\n\n" + entry + "\n" + after

    from listen_watch.transcript import atomic_write
    if new_content.startswith("---\n"):
        end = re.search(r"(?m)^---[ \t]*$", new_content[4:])
        if end:
            offset = end.start() + 4
            header = new_content[:offset]
            updated = f"updated: {datetime.now():%Y-%m-%d}"
            if re.search(r"(?m)^updated:", header):
                header = re.sub(r"(?m)^updated:.*$", updated, header, count=1)
            else:
                header = header.rstrip("\n") + "\n" + updated + "\n"
            new_content = header + new_content[offset:]
    atomic_write(path, new_content)
    logger.info("已写入日记: %s", path.name)
