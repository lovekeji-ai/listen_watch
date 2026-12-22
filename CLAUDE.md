# listen_watch — Claude 项目指南

## 项目概述
macOS 后台守护进程：监听 Voice Memos iCloud 同步目录 → 豆包语音转写 → AI 结构化处理 → 追加写入 Obsidian 日记

GitHub: https://github.com/lovekeji-ai/listen_watch

## 技术栈
- Python 3.9，虚拟环境在 `.venv/`
- 文件监听：watchdog
- 语音转写：火山引擎豆包语音 API（`/api/v3/auc/bigmodel`）
  - 本地文件先上传阿里云 OSS，取签名 URL 传给豆包，转写完删除
- 长录音整理与分类：通过已登录的 Codex CLI 调用 `codex exec`，按 JSON Schema 返回结构化结果
- Obsidian 写入：直接操作 Markdown 文件
- 已处理追踪：SQLite（`~/.listen_watch/processed.db`）
- 运行方式：手动（`python main.py`）或 launchd（`install.sh`）

## 关键文件
- `listen_watch/transcript.py` — 结构化分句、时间戳、说话人编号，库外原稿缓存
- `listen_watch/meeting.py` — 长录音分段会议整理、证据校验、独立入库和日记摘要
- `listen_watch/work_queue.py` — 短录音/会议独立队列，云端任务未完成时让出线程
- `recordings.py` — 真实接口 probe、库外 preview、历史 report、显式单条 process
- `main.py` — 入口，含日志配置、重试逻辑、启动补处理
- `listen_watch/watcher.py` — watchdog 文件监听，等待文件写入稳定
- `listen_watch/transcriber.py` — OSS 上传 + 豆包转写 + OSS 清理
- `listen_watch/processor.py` — AI 处理，返回 `ProcessedMemo` dataclass
- `listen_watch/obsidian.py` — 写入日记，插入 `## 语音记录` 章节
- `listen_watch/db.py` — SQLite 追踪，含转写/AI 结果缓存
- `.env.example` — 所有配置项模板（含中文注释）
- `com.keji.listen-watch.plist.example` — launchd 配置模板
- `install.sh` — 生成 plist 并安装 launchd 服务

## ProcessedMemo 结构
```python
@dataclass
class ProcessedMemo:
    title: str          # AI 生成标题（≤10字）
    summary: str        # 摘要（1-3句）
    todos: List[str]    # 待办事项（无则空列表）
    cleaned_text: str   # 整理后内容（不写入 Obsidian）
    original_text: str  # 原始转写文本（由调用方填入）
    memo_title: str     # iOS 录音标题如"录音 53"（由调用方填入）
```

## Obsidian 写入规则
- 目标：`OBSIDIAN_JOURNAL_DIR` 下以当天日期命名的 `.md` 文件
- 日记文件不存在：调用 `ensure_journal_exists()` 自动创建（见下）
- 写入位置：`## 语音记录` 章节内，`---` 分隔线之前
- 章节不存在：自动在文件末尾创建
- 每条记录格式：
  ```
  ### HH:MM · {iOS录音标题} · {AI生成标题}
  > 摘要
  **待办事项**（无则省略）
  - [ ] ...
  **原始转写**
  {原始转写文字}
  ```

## 自动创建日记（ensure_journal_exists）
日记文件不存在时，`obsidian.py` 的 `ensure_journal_exists()` 按以下顺序处理：
1. 调用 `open "obsidian://daily-notes?vault=<VaultName>"` 触发 Obsidian 内置 Daily Notes 插件
   - Vault 名称从 `OBSIDIAN_VAULT_DIR` 路径末段自动推导，无需额外配置
2. 轮询等待最多 10 秒（每 0.5s 检查一次）让 Obsidian 创建文件
3. 超时或 URI 失败 → 兜底创建最简 `# YYYY-MM-DD\n\n` 格式文件
- 前提：Obsidian 处于运行状态时优先走插件路径（保留模板等设置）；未运行时直接走兜底

## 数据库 Schema
`~/.listen_watch/processed.db` 表 `processed_files`：
- `file_path` — 文件绝对路径（唯一键）
- `file_size` — 文件大小（字节）
- `status` — `success` / `failed` / `pending`
- `processed_at` — 处理时间
- `transcription_text` — 豆包转写结果缓存
- `ai_result_json` — ProcessedMemo JSON 缓存
- `memo_title` — iOS 语音备忘录显示标题
- `duration_seconds` — 录音时长（秒）

## 错误处理
- 重试：最多 3 次，指数退避（5s / 15s / 45s）
- 重试时复用缓存：转写和 AI 结果已缓存则跳过，只重试写 Obsidian
- 日志：`~/.listen_watch/listen_watch.log` 和 `error.log`（各保留 15 天）

## 注意事项
- 会议日记标题与原语音条目对齐：`HH:MM · 录音 xxx · 内容标题`，保留原始录音名，时长放正文；没有显示标题时使用源文件名。
- 后台启动以项目 `.env` 为准，覆盖从 macOS 启动环境继承的旧值；启动日志记录实际日记目录。服务明确返回静音终态时停止兜底和重复提交，保留终态缓存。
- 当前本机语音资源为录音文件识别 1.0（`VOLCENGINE_RESOURCE_ID=volc.bigasr.auc`），用户因 2.0 配额用尽要求切换；不自动切回 2.0。提交/查询地址相同，长会议说话人参数仍保留。
- 当前流程：不足 3 秒跳过；3 秒至 10 分钟写日记原文；超过 10 分钟将整理稿与完整逐字稿写进同一篇笔记，并在录音当日日记留摘要和链接。`MEETING_THRESHOLD_MINUTES` 是分流阈值，旧 `MAX_TRANSCRIBE_MINUTES` 不再用于跳过。
- 家庭长录音统一写入 `4 家庭/5 对话录音`。配置 `OBSIDIAN_FAMILY_DIR` 时使用该家庭根目录下的 `5 对话录音`。
- 长会议请求 `enable_speaker_info=true`、`show_utterances=true`、`ssd_version="300"`。正式说话人字段为 `utterances[].additions.speaker`。分离编号不等于已确认真人身份，匿名第一人称不能认领为本人。
- 云端任务 ID 持久化到 `~/.listen_watch/jobs/`，排队/处理中不重新上传、不启用本地兜底。原始响应和分句备份在 `~/.listen_watch/transcripts/`。
- 历史 skipped 不自动补录；先用 `recordings.py report` 核对已有会议。后台服务、单条补录和文件写入使用跨进程锁与来源标记去重。
- 用 `MEETING_CODEX_BIN` 配置后台可执行文件路径，用 `MEETING_CODEX_MODEL` 覆盖 Codex CLI 自带的默认模型。方向/人/项目等缺少依据时留空；行动项暂存正文，不自动写滴答。
- `.env` 含 API Key，已在 `.gitignore` 中，不得提交
- `com.keji.listen-watch.plist` 含本机路径，已在 `.gitignore` 中，用 `install.sh` 生成
- launchd 运行时需要给 `/usr/bin/python3` 授予「完全磁盘访问权限」
- 豆包 API submit 接口正常返回空 `{}`，不是错误
- Python 3.9 不支持 `X | Y` 类型注解，需用 `Optional[X]`
