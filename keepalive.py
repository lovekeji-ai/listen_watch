#!/usr/bin/env python3
"""
listen_watch keepalive 脚本
launchd 每小时调用，做三件事：
  1. 重启 voicememod，强制 VoiceMemos 走一次真正的 iCloud 同步
  2. 检查主进程是否存活，未运行则拉起 listen_watch.app
  3. 长时间没有新录音时发系统通知（多半是 iPhone 端 iCloud 开关被关了）
注意：文件名不能叫 watchdog.py，否则会遮蔽同名 pip 库导致 main.py 启动失败。
"""
import json
import logging
import os
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).parent.resolve()
APP_PATH = PROJECT_DIR / "listen_watch.app"
LOG_DIR = Path.home() / ".listen_watch"
STATE_FILE = LOG_DIR / "keepalive_state.json"

LOG_DIR.mkdir(exist_ok=True)
load_dotenv(PROJECT_DIR / ".env")

VOICE_MEMOS_DIR = Path(
    os.getenv(
        "VOICE_MEMOS_DIR",
        str(Path.home() / "Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings"),
    )
)
# 超过这么多天没有新录音就发通知；0 表示关闭该提醒
STALE_ALERT_DAYS = float(os.getenv("STALE_ALERT_DAYS", "3"))
# 最近这段时间内刚同步下来过新文件，就不重启 voicememod，避免打断正在进行的传输
RECENT_SYNC_GRACE_SECONDS = 600

# launchd 已将 stdout 重定向到 watchdog.log，只用 StreamHandler 避免重复写入
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] watchdog: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger(__name__)


def newest_recording_age_seconds():
    """最新一条录音文件距今多少秒；目录为空或不可读时返回 None。

    这里用文件 mtime 而不是录音时间：mtime 是文件从 iCloud 落到本地的时刻，
    正好等于"上一次成功同步到新东西是什么时候"。
    """
    try:
        mtimes = [p.stat().st_mtime for p in VOICE_MEMOS_DIR.glob("*.m4a")]
    except OSError as e:
        log.warning(f"无法读取录音目录: {e}")
        return None
    if not mtimes:
        return None
    return time.time() - max(mtimes)


def trigger_sync(age_seconds):
    """重启 voicememod 后唤起 VoiceMemos，强制 CloudKit 重新拉取。

    不能只 open App。CloudKit 同步是 voicememod 守护进程在做的：
      - App 已在运行时，open 是空操作，不会产生任何同步请求
      - 即使把 App 退出重开，只要 voicememod 没重启，也不会发起新的 fetch
    只有杀掉 voicememod、再由 App 启动时的 XPC 连接把它拉起来，
    才会触发一次真正的往返请求（实测：CloudKit 事件表会出现新的 import 事件）。
    """
    if age_seconds is not None and age_seconds < RECENT_SYNC_GRACE_SECONDS:
        log.info(f"{int(age_seconds)}s 前刚同步到新录音，跳过重启 voicememod")
    elif subprocess.run(["killall", "voicememod"], capture_output=True).returncode == 0:
        log.info("已终止 voicememod")
        time.sleep(2)
    else:
        log.info("voicememod 未在运行，无需终止")

    # -g 后台唤起即可：App 启动时会通过 XPC 连上 voicememod.datastore.Cloud，
    # 足以把守护进程重新拉起并触发同步，不用抢占前台打扰用户
    subprocess.Popen(["open", "-g", "-b", "com.apple.VoiceMemos"])
    log.info("已唤起 VoiceMemos，触发 iCloud 同步")


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state):
    try:
        STATE_FILE.write_text(json.dumps(state))
    except OSError as e:
        log.warning(f"无法写入状态文件: {e}")


def notify(title, message):
    """发 macOS 系统通知"""
    def esc(s):
        return s.replace("\\", "\\\\").replace('"', '\\"')

    subprocess.run(
        [
            "osascript",
            "-e",
            f'display notification "{esc(message)}" with title "{esc(title)}" sound name "Ping"',
        ],
        capture_output=True,
    )


def check_stale(age_seconds):
    """太久没有新录音就提醒，每天最多提醒一次"""
    if STALE_ALERT_DAYS <= 0 or age_seconds is None:
        return

    age_days = age_seconds / 86400
    if age_days < STALE_ALERT_DAYS:
        return

    today = date.today().isoformat()
    state = load_state()
    if state.get("last_stale_alert") == today:
        log.info(f"已 {age_days:.1f} 天没有新录音，今天提醒过了，跳过")
        return

    log.warning(f"已 {age_days:.1f} 天没有新录音，发送提醒")
    notify(
        "listen_watch 同步异常",
        f"已 {int(age_days)} 天没有新的语音备忘录。检查 iPhone：设置 → iCloud → 全部显示 → 语音备忘录 是否开启。",
    )
    state["last_stale_alert"] = today
    save_state(state)


def is_running() -> bool:
    result = subprocess.run(
        ["pgrep", "-f", "listen_watch/main.py"],
        capture_output=True,
    )
    return result.returncode == 0


def ensure_running():
    if is_running():
        log.info("进程存活，无需操作")
        return

    log.warning("进程未运行，正在拉起...")
    if not APP_PATH.exists():
        log.error(f"App 不存在: {APP_PATH}，请先运行 install.sh")
        sys.exit(1)

    subprocess.Popen(["open", str(APP_PATH)])
    log.info("已发送启动指令")


def main():
    age_seconds = newest_recording_age_seconds()
    trigger_sync(age_seconds)
    check_stale(age_seconds)
    ensure_running()


if __name__ == "__main__":
    main()
