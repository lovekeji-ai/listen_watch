# listen_watch

macOS 后台守护进程监听 Voice Memos iCloud 同步目录并自动转写。10 分钟以内写入 Obsidian 日记。超过 10 分钟按主要议题归档，并在录音当天的日记保留摘要与链接。

## 工作流程

```text
iPhone / Watch 录音 → iCloud 同步 → 检测到稳定的新音频
    ↓ 豆包语音 API（分句、时间戳、说话人编号）
    ├─ 不足 3 秒：跳过
    ├─ 3 秒至 10 分钟：完整转写按句末标点分段，写入当天日记「语音记录」
    └─ 超过 10 分钟：Codex CLI 整理与分类 → 整理稿和逐字稿入库 → 日记摘要与链接
```

短录音的日记条目在标题显示录制时间，正文直接显示完整转写。长录音在同一篇笔记中先放整理稿，再放完整逐字稿。逐字稿保留接口返回的分句、时间戳和说话人编号。两类录音的原始响应与转写也备份在库外 `~/.listen_watch/transcripts/`。短录音和会议分别排队，云端任务未完成时保存任务 ID 并在稍后查询，避免重复上传和阻塞短录音。

长会议启用 `enable_speaker_info=true`、`show_utterances=true`、`ssd_version="300"`，短音频使用 `200`。正式响应的说话人编号在 `result.utterances[].additions.speaker`，不是顶层姓名。编号只对当前录音有效；姓名未知时保持匿名，不能把某个说话人的“我来做”自动认领给本人。本地 Whisper 兜底没有说话人信息，会明确标注。

普通会议一场一篇；原始录音标题命中已有例会名称时，追加到 `例会/<例会名>.md` 的日期章节。整理稿复用现有会议字段，行动项暂存正文，`行动项已落滴答: false`。方向、人物、项目等缺少可靠依据的字段保留空列表，身份仍需确认。

家庭长录音统一归入 `4 家庭/5 对话录音`。

## 环境要求

- macOS
- Python 3.9+
- 长录音整理需要安装 Codex CLI 并完成 `codex login`

## 安装

```bash
# 克隆项目
git clone https://github.com/lovekeji-ai/listen_watch.git
cd listen_watch

# 创建虚拟环境并安装依赖
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 配置环境变量
cp .env.example .env
# 编辑 .env，填入各项 API Key 和路径
```

## 配置

复制 `.env.example` 为 `.env` 并填写以下内容：

| 变量 | 说明 |
|------|------|
| `VOICE_MEMOS_DIR` | Voice Memos iCloud 同步目录 |
| `OBSIDIAN_JOURNAL_DIR` | Obsidian 日记文件夹绝对路径 |
| `VOLCENGINE_APP_ID` | 豆包语音 App ID |
| `VOLCENGINE_API_KEY` | 豆包语音 Access Token |
| `VOLCENGINE_RESOURCE_ID` | 当前使用录音文件识别 1.0：`volc.bigasr.auc`；2.0 对应 `volc.seedasr.auc` |
| `OSS_ACCESS_KEY_ID` | 阿里云 OSS AccessKey ID |
| `OSS_ACCESS_KEY_SECRET` | 阿里云 OSS AccessKey Secret |
| `OSS_BUCKET_NAME` | OSS Bucket 名称 |
| `OSS_ENDPOINT` | OSS Endpoint（如 `oss-cn-hangzhou.aliyuncs.com`）|
| `MEETING_THRESHOLD_MINUTES` | 会议处理分界线，默认 10 分钟；严格超过才进会议流程 |
| `MIN_TRANSCRIBE_SECONDS` | 低于此秒数跳过，默认 3 |
| `OBSIDIAN_MEETING_DIR` | 会议目录；留空时由知识库根目录推导 `10 工作/2 会议` |
| `OBSIDIAN_FAMILY_DIR` | 家庭记录根目录，默认为 `4 家庭`，长录音写入其下的 `5 对话录音` |
| `MEETING_CODEX_BIN` | Codex CLI 路径，默认 `codex`。后台启动时可填写 `command -v codex` 输出的绝对路径 |
| `MEETING_CODEX_MODEL` | 长录音整理模型，留空使用 Codex CLI 自带的默认模型 |
| `VOLCENGINE_MEETING_SSD_VERSION` | 长会议说话人分离版本，默认 `300` |
| `ASR_TASK_MAX_SECONDS` | 云端任务等待上限，默认 10800 秒 |
| `TRANSCRIPT_DIR` | 库外原稿目录，默认 `~/.listen_watch/transcripts` |
| `MEETING_SELF_NAMES` | 本人姓名，逗号分隔；仅用于原话明确按姓名指派的行动 |

旧 `MAX_TRANSCRIBE_MINUTES` 只在未配置新阈值时提供兼容默认值，不再跳过长录音。单文件须小于 5 小时、512MB，超过服务限制会保留失败记录并提示拆分。

## 手动运行

```bash
source .venv/bin/activate
python main.py
```

## 开机自启（launchd）

```bash
chmod +x install.sh
./install.sh
```

查看服务状态：

```bash
launchctl list | grep keji
```

停止服务：

```bash
launchctl unload ~/Library/LaunchAgents/com.keji.listen-watch.plist
```

## 日志与数据

| 路径 | 说明 |
|------|------|
| `~/.listen_watch/listen_watch.log` | 运行日志（15 天滚动） |
| `~/.listen_watch/error.log` | 错误日志（15 天滚动） |
| `~/.listen_watch/processed.db` | 已处理文件记录（SQLite） |

## 会议记录与预览

普通会议命名为 `YYYY-MM-DD 会议主题.md`，正文包含结论、背景、讨论、本人行动、其他行动及待确认归属、原话要求、待确认、逐字稿和来源。关键条目附原始分句时间和说话人编号。重试保留已有会议稿中的手工修改，日记通过录音唯一标记去重。补录日记会查找月份子目录，按录音日期写入。

长文本按分句交给 `codex exec` 分块整理并缓存。所有分段完成后，Codex CLI 汇总标题、摘要和整条录音的归档类别。语音任务状态在 `~/.listen_watch/jobs/`，会议整理缓存及输出位置在 `~/.listen_watch/meetings/`。

验证真实语音接口（会上传指定音频并产生正常转写用量，不写知识库）：

```bash
.venv/bin/python recordings.py probe '/absolute/path/to/recording.m4a'
```

如果显示处理中，稍后重复同一命令，会查询已有任务。输出包括实际返回的说话人编号、分句数量、缺失编号句数和原始响应路径。

生成库外会议和日记预览（调用已配置的会议 AI 服务，默认保存到 `~/.listen_watch/previews/<录音ID>/`）：

```bash
.venv/bin/python recordings.py preview '/absolute/path/to/recording.m4a'
```

历史跳过的长录音不会自动补录。只读生成清单、检查源文件是否存在及同日已有会议候选：

```bash
.venv/bin/python recordings.py report
```

报告默认写入 `~/.listen_watch/backfill-report.md` 和同名 JSON，未改变数据库处理状态。确定需要补录后，可显式执行单条入库：

```bash
.venv/bin/python recordings.py process '/absolute/path/to/recording.m4a'
```

## 验证

```bash
.venv/bin/python -m unittest discover -s tests -v
```
