"""豆包 AUC：持久化任务 ID，保留完整分句和说话人信息。"""
import json
import logging
import os
import time
import uuid
from pathlib import Path

import oss2
import requests

from listen_watch.transcript import (
    Transcript, atomic_write, load_transcript, parse_result, save_transcript, source_id,
)

logger = logging.getLogger(__name__)
VOLCENGINE_APP_ID = os.getenv("VOLCENGINE_APP_ID", "")
VOLCENGINE_API_KEY = os.getenv("VOLCENGINE_API_KEY", "")
VOLCENGINE_RESOURCE_ID = os.getenv("VOLCENGINE_RESOURCE_ID", "volc.bigasr.auc")
SUBMIT_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/submit"
QUERY_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/query"
CODE_SUCCESS = 20000000
CODE_PROCESSING = 20000001
CODE_QUEUED = 20000002
CODE_SILENT_AUDIO = 20000003
POLL_INTERVAL = 3
POLL_MAX_WAIT = 300
OSS_URL_EXPIRES = 24 * 3600
OSS_ACCESS_KEY_ID = os.getenv("OSS_ACCESS_KEY_ID", "")
OSS_ACCESS_KEY_SECRET = os.getenv("OSS_ACCESS_KEY_SECRET", "")
OSS_BUCKET_NAME = os.getenv("OSS_BUCKET_NAME", "")
OSS_ENDPOINT = os.getenv("OSS_ENDPOINT", "")
OSS_TEMP_PREFIX = os.getenv("OSS_TEMP_PREFIX", "listen_watch_tmp/")


class TranscriptionPending(Exception):
    def __init__(self, retry_after=30):
        super().__init__("豆包任务仍在处理，已保存任务 ID，稍后查询")
        self.retry_after = retry_after


class SilentAudioError(Exception):
    pass


class ASRError(RuntimeError):
    pass


def _oss_bucket():
    return oss2.Bucket(oss2.Auth(OSS_ACCESS_KEY_ID, OSS_ACCESS_KEY_SECRET), OSS_ENDPOINT, OSS_BUCKET_NAME)


def _upload_to_oss(path: Path):
    key = f"{OSS_TEMP_PREFIX}{uuid.uuid4().hex}{path.suffix}"
    bucket = _oss_bucket()
    bucket.put_object_from_file(key, str(path))
    return key, bucket.sign_url("GET", key, OSS_URL_EXPIRES)


def _delete_from_oss(key: str):
    try:
        _oss_bucket().delete_object(key)
    except Exception as exc:
        logger.warning("删除 OSS 临时文件失败 %s: %s", key, type(exc).__name__)


def _make_headers(request_id: str, resource_id=None):
    return {
        "X-Api-App-Key": VOLCENGINE_APP_ID,
        "X-Api-Access-Key": VOLCENGINE_API_KEY,
        "X-Api-Resource-Id": resource_id or VOLCENGINE_RESOURCE_ID,
        "X-Api-Request-Id": request_id,
        "X-Api-Sequence": "-1",
        "Content-Type": "application/json",
    }


def _submit(audio_url: str, request_id: str, meeting=False, audio_format="m4a"):
    # 官方长会议配置：300；短音频：200。不要混入 200 专用的 ssd_mode。
    version = os.getenv("VOLCENGINE_MEETING_SSD_VERSION", "300") if meeting else "200"
    payload = {
        "user": {"uid": "listen_watch"},
        "audio": {"url": audio_url, "format": audio_format},
        "request": {
            "model_name": "bigmodel", "enable_itn": True, "enable_punc": True,
            "enable_speaker_info": True, "show_utterances": True, "ssd_version": version,
        },
    }
    resp = requests.post(SUBMIT_URL, json=payload, headers=_make_headers(request_id), timeout=30)
    _check_http(resp)
    status = resp.headers.get("X-Api-Status-Code")
    if status is not None and status not in {str(CODE_SUCCESS), str(CODE_PROCESSING), str(CODE_QUEUED)}:
        raise ASRError(f"豆包提交拒绝: code={status}, message={resp.headers.get('X-Api-Message')}")
    data = resp.json()
    code = int((data.get("resp") or {}).get("code", CODE_SUCCESS))
    if code not in (CODE_SUCCESS, CODE_PROCESSING, CODE_QUEUED):
        raise ASRError(f"豆包提交拒绝: code={code}")
    logger.info("豆包任务提交成功: resource=%s, ssd=%s, speaker_info=true, utterances=true, request_id=%s",
                VOLCENGINE_RESOURCE_ID, version, request_id)
    return version


def _query(job: dict) -> Transcript:
    resp = requests.post(QUERY_URL, json={}, headers=_make_headers(job["request_id"], job["resource_id"]), timeout=30)
    _check_http(resp)
    status = resp.headers.get("X-Api-Status-Code", "")
    if status in (str(CODE_PROCESSING), str(CODE_QUEUED)):
        raise TranscriptionPending()
    if status == str(CODE_SILENT_AUDIO):
        raise SilentAudioError()
    if status != str(CODE_SUCCESS):
        raise ASRError(f"豆包查询失败: code={status}, message={resp.headers.get('X-Api-Message')}, "
                       f"logid={resp.headers.get('X-Tt-Logid')}")
    result = parse_result(resp.json(), job["request_id"], job["ssd_version"])
    logger.info("豆包转写完成: %d 字, %d 句, %d 个说话人编号, 完整分句标注=%s, request_id=%s",
                len(result.text), len(result.utterances), result.speaker_count,
                result.speaker_separated, result.request_id)
    if result.text and not result.speaker_separated:
        logger.warning("接口已请求说话人，但部分或全部分句没有编号；保留原始响应，不推测身份: %s", result.request_id)
    return result


def _job_path(path):
    root = Path(os.getenv("ASR_JOB_DIR") or str(Path.home() / ".listen_watch/jobs")).expanduser()
    return root / (source_id(path) + ".json")


def _check_http(resp):
    if resp.status_code == 429 or resp.status_code >= 500:
        raise TranscriptionPending(retry_after=60)
    if resp.status_code >= 400:
        raise ASRError(f"豆包 HTTP 错误: {resp.status_code}")


def _finish_job(job_path, job):
    _delete_from_oss(job["oss_key"])
    job_path.unlink(missing_ok=True)


def transcribe_detailed(path: Path, meeting=False, deferred=False) -> Transcript:
    cached = load_transcript(path)
    if cached:
        leftover = _job_path(path)
        if leftover.exists():
            _finish_job(leftover, json.loads(leftover.read_text()))
        return cached
    if path.stat().st_size >= 512 * 1024 * 1024:
        raise ASRError("录音超过豆包单文件 512MB 限制，请拆分后处理")
    job_path = _job_path(path)
    retry_path = job_path.with_suffix(".retry.json")
    job = json.loads(job_path.read_text()) if job_path.exists() else None
    if job and job.get("source_size") != path.stat().st_size:
        _finish_job(job_path, job)
        job = None
    if job is None:
        key, url = _upload_to_oss(path)
        job = {"request_id": str(uuid.uuid4()), "oss_key": key, "created_at": time.time(),
               "resource_id": VOLCENGINE_RESOURCE_ID, "source_size": path.stat().st_size,
               "ssd_version": os.getenv("VOLCENGINE_MEETING_SSD_VERSION", "300") if meeting else "200",
               "empty_attempt": json.loads(retry_path.read_text()).get("attempt", 0) if retry_path.exists() else 0}
        # 先落盘再提交。请求超时/进程退出后查询同一个 ID，不重复上传扣费。
        atomic_write(job_path, json.dumps(job), private=True)
        try:
            _submit(url, job["request_id"], meeting, path.suffix.lstrip(".").lower())
        except ASRError:
            _finish_job(job_path, job)
            raise
        except (requests.Timeout, requests.ConnectionError) as exc:
            raise TranscriptionPending(retry_after=30) from exc
    deadline = time.monotonic() + POLL_MAX_WAIT
    while True:
        if time.time() - job["created_at"] > int(os.getenv("ASR_TASK_MAX_SECONDS", "10800")):
            _finish_job(job_path, job)
            raise TimeoutError("豆包任务超过等待上限，已清理临时音频")
        try:
            result = _query(job)
        except TranscriptionPending:
            if deferred or time.monotonic() >= deadline:
                raise
            time.sleep(POLL_INTERVAL)
            continue
        except SilentAudioError:
            _finish_job(job_path, job)
            retry_path.unlink(missing_ok=True)
            result = Transcript(text="", speaker_requested=True, request_id=job["request_id"],
                                ssd_version=job["ssd_version"], terminal_reason="silent_audio")
            save_transcript(path, result)
            logger.info("豆包判定无有效语音，已缓存终态，停止重试: %s", path.name)
            return result
        except ASRError:
            _finish_job(job_path, job)
            raise
        except (requests.Timeout, requests.ConnectionError) as exc:
            raise TranscriptionPending(retry_after=30) from exc
        if result.text:
            save_transcript(path, result)
        _finish_job(job_path, job)
        if not result.text and job.get("empty_attempt", 0) < 2:
            atomic_write(retry_path, json.dumps({"attempt": job.get("empty_attempt", 0) + 1}), private=True)
            raise TranscriptionPending(retry_after=3)
        retry_path.unlink(missing_ok=True)
        return result


def transcribe(path: Path) -> str:
    """旧调用方兼容接口。新流程使用 transcribe_detailed 保留分句。"""
    return transcribe_detailed(path).text
