import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from listen_watch import db, meeting, obsidian, transcriber
from listen_watch.transcript import Transcript, Utterance, load_transcript, parse_result, save_transcript, source_id
from listen_watch.work_queue import WorkQueue


def response(status="20000000", data=None, http=200):
    return Mock(status_code=http, headers={"X-Api-Status-Code": status}, json=Mock(return_value=data or {}))


def asr_data():
    return {"audio_info": {"duration": 660000}, "result": {"text": "先核对指标。好的，我来核对。",
        "utterances": [
            {"text": "先核对指标。", "start_time": 1000, "end_time": 2500, "additions": {"speaker": "1"}},
            {"text": "好的，我来核对。", "start_time": 3000, "end_time": 5000, "additions": {"speaker": "2"}},
        ]}}


def part():
    return {"title": "指标核对", "summary": "讨论核对指标，负责人身份待确认。", "background": "核对指标。",
        "kind": "meeting", "sensitivity": "中", "category": "work",
        "conclusions": [{"text": "需要核对指标", "evidence": ["u00001"]}],
        "topics": [{"title": "指标", "text": "讨论核对指标。", "evidence": ["u00001"]}],
        "actions": [{"text": "核对指标", "owner": "柯基", "deadline": "", "evidence": ["u00002"]}],
        "quotes": [{"text": "先核对指标。", "evidence": ["u00001"]}], "uncertainties": ["本人声轨待确认"]}


class Isolated(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.audio = self.root / "20261113 100000-test.m4a"
        self.audio.write_bytes(b"test audio")
        self.env = patch.dict(os.environ, {
            "TRANSCRIPT_DIR": str(self.root / "transcripts"), "ASR_JOB_DIR": str(self.root / "jobs"),
            "MEETING_STATE_DIR": str(self.root / "state"), "OBSIDIAN_MEETING_DIR": str(self.root / "vault/10 工作/2 会议"),
            "OBSIDIAN_FAMILY_DIR": "",
            "MEETING_SELF_NAMES": "柯基", "VOLCENGINE_MEETING_SSD_VERSION": "300",
            "LISTEN_LOCK_DIR": str(self.root / "locks"),
        })
        self.env.start()
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.config = patch.multiple(obsidian, VAULT_DIR=str(self.vault), JOURNAL_DIR=str(self.vault / "日记"))
        self.config.start()
        self.date = datetime(2026, 11, 13, 10)

    def tearDown(self):
        self.config.stop()
        self.env.stop()
        self.temp.cleanup()


class Speakers(Isolated):
    def test_official_response_preserves_speakers_and_raw(self):
        result = parse_result(asr_data(), "task", "300")
        self.assertEqual([u.speaker for u in result.utterances], ["1", "2"])
        self.assertEqual(result.utterances[1].start_ms, 3000)
        self.assertTrue(result.speaker_separated)
        self.assertEqual(result.raw, asr_data())
        self.assertEqual(result.speaker_count, 2)

    def test_zero_id_and_missing_speaker_are_not_confused(self):
        data = asr_data()
        data["result"]["utterances"][0]["additions"]["speaker"] = 0
        data["result"]["utterances"][1]["additions"] = {}
        result = parse_result(data)
        self.assertEqual(result.utterances[0].speaker, "0")
        self.assertIsNone(result.utterances[1].speaker)
        self.assertFalse(result.speaker_separated)

    def test_alternative_speaker_id_and_invalid_times(self):
        data = {"result": {"utterances": [{"text": "你好", "speaker_id": "7", "start_time": -1, "end_time": "NaN"}]}}
        result = parse_result(data)
        self.assertEqual(result.text, "你好")
        self.assertEqual(result.utterances[0].speaker, "7")
        self.assertIsNone(result.utterances[0].start_ms)
        self.assertIsNone(result.utterances[0].end_ms)

    def test_requested_but_no_utterances_is_not_successful_separation(self):
        result = parse_result({"result": {"text": "只有整段文本"}})
        self.assertFalse(result.speaker_separated)
        self.assertEqual(result.speaker_count, 0)

    def test_partial_utterances_do_not_claim_complete_annotation(self):
        data = asr_data()
        data["result"]["text"] += "还有未出现在分句中的内容。"
        result = parse_result(data)
        self.assertFalse(result.utterances_cover_text)
        self.assertFalse(result.speaker_separated)
        self.assertIn("未出现在分句中的内容", meeting._units(result)[-1].text)

    def test_submit_parameters_match_long_meeting_and_short_modes(self):
        with patch.object(transcriber.requests, "post", return_value=response()) as post:
            transcriber._submit("https://audio.test/file", "task", meeting=True)
            request = post.call_args.kwargs["json"]["request"]
            self.assertEqual(request["ssd_version"], "300")
            self.assertTrue(request["enable_speaker_info"])
            self.assertTrue(request["show_utterances"])
            self.assertNotIn("ssd_mode", request)
            transcriber._submit("https://audio.test/file", "task", meeting=False)
            self.assertEqual(post.call_args.kwargs["json"]["request"]["ssd_version"], "200")

    def test_submit_checks_error_header_even_with_empty_body(self):
        with patch.object(transcriber.requests, "post", return_value=response("45000001")):
            with self.assertRaises(transcriber.ASRError):
                transcriber._submit("https://audio.test/file", "task", meeting=True)

    def test_resume_same_task_without_reupload_or_deleting_pending_audio(self):
        with patch.object(transcriber, "_upload_to_oss", return_value=("key", "url")) as upload, \
             patch.object(transcriber, "_delete_from_oss") as delete, \
             patch.object(transcriber.requests, "post", side_effect=[response(), response("20000002"), response(data=asr_data())]) as post:
            with self.assertRaises(transcriber.TranscriptionPending):
                transcriber.transcribe_detailed(self.audio, meeting=True, deferred=True)
            job = json.loads(transcriber._job_path(self.audio).read_text())
            delete.assert_not_called()
            result = transcriber.transcribe_detailed(self.audio, meeting=True, deferred=True)
            self.assertTrue(result.speaker_separated)
            self.assertEqual(result.request_id, job["request_id"])
            upload.assert_called_once()
            delete.assert_called_once_with("key")
            self.assertEqual(post.call_count, 3)
            self.assertFalse(transcriber._job_path(self.audio).exists())
            self.assertEqual(load_transcript(self.audio).raw, asr_data())

    def test_query_network_failure_keeps_cloud_job(self):
        with patch.object(transcriber, "_upload_to_oss", return_value=("key", "url")), \
             patch.object(transcriber, "_delete_from_oss") as delete, \
             patch.object(transcriber.requests, "post", side_effect=[response(), transcriber.requests.Timeout()]):
            with self.assertRaises(transcriber.TranscriptionPending):
                transcriber.transcribe_detailed(self.audio, meeting=True, deferred=True)
            self.assertTrue(transcriber._job_path(self.audio).exists())
            delete.assert_not_called()

    def test_silent_terminal_does_not_resubmit(self):
        with patch.object(transcriber, "_upload_to_oss", return_value=("key", "url")), \
             patch.object(transcriber, "_delete_from_oss"), \
             patch.object(transcriber.requests, "post", side_effect=[response(), response("20000003")]) as post:
            result = transcriber.transcribe_detailed(self.audio, meeting=True, deferred=True)
            self.assertEqual(result.text, "")
            self.assertEqual(post.call_count, 2)
            self.assertFalse(transcriber._job_path(self.audio).exists())

    def test_empty_results_retry_bounded_across_worker_resumes(self):
        with patch.object(transcriber, "_upload_to_oss", return_value=("key", "url")) as upload, \
             patch.object(transcriber, "_delete_from_oss"), \
             patch.object(transcriber.requests, "post", return_value=response()):
            for _ in range(2):
                with self.assertRaises(transcriber.TranscriptionPending):
                    transcriber.transcribe_detailed(self.audio, meeting=True, deferred=True)
            self.assertEqual(transcriber.transcribe_detailed(self.audio, meeting=True, deferred=True).text, "")
            self.assertEqual(upload.call_count, 3)

    def test_silent_result_is_cached_across_process_retries(self):
        with patch.object(transcriber, "_upload_to_oss", return_value=("key", "url")) as upload, \
             patch.object(transcriber, "_delete_from_oss"), \
             patch.object(transcriber.requests, "post", side_effect=[response(), response("20000003")]) as post:
            first = transcriber.transcribe_detailed(self.audio, deferred=True)
            second = transcriber.transcribe_detailed(self.audio, deferred=True)
            self.assertEqual(first.terminal_reason, "silent_audio")
            self.assertEqual(second.terminal_reason, "silent_audio")
            upload.assert_called_once()
            self.assertEqual(post.call_count, 2)

    def test_submit_timeout_keeps_request_for_query(self):
        with patch.object(transcriber, "_upload_to_oss", return_value=("key", "url")) as upload, \
             patch.object(transcriber, "_delete_from_oss"), \
             patch.object(transcriber.requests, "post", side_effect=[transcriber.requests.Timeout(), response(data=asr_data())]):
            with self.assertRaises(transcriber.TranscriptionPending):
                transcriber.transcribe_detailed(self.audio, meeting=True, deferred=True)
            result = transcriber.transcribe_detailed(self.audio, meeting=True, deferred=True)
            self.assertEqual(result.speaker_count, 2)
            upload.assert_called_once()

    def test_cached_transcript_invalidated_after_source_size_change(self):
        save_transcript(self.audio, parse_result(asr_data()))
        self.audio.write_bytes(b"different longer recording")
        self.assertIsNone(load_transcript(self.audio))


class MeetingWrites(Isolated):
    def test_codex_receives_recording_on_stdin_and_returns_structured_output(self):
        executable = str(self.root / "codex")
        expected = part()
        text = "[u00001] 先核对指标。"

        def run(command, **options):
            self.assertEqual(command[:2], [executable, "exec"])
            self.assertEqual(command[-3:], ["--model", "example-model", "-"])
            self.assertEqual(text, options["input"])
            self.assertNotIn(text, command)
            instructions = next(arg for arg in command if arg.startswith("developer_instructions="))
            self.assertIn(meeting.SYSTEM_PROMPT, json.loads(instructions.split("=", 1)[1]))
            schema = Path(command[command.index("--output-schema") + 1])
            self.assertEqual(json.loads(schema.read_text())["properties"]["category"]["enum"],
                             list(meeting.CATEGORIES))
            output = Path(command[command.index("--output-last-message") + 1])
            output.write_text(json.dumps(expected), encoding="utf-8")
            return Mock(returncode=0)

        with patch.dict(os.environ, {"MEETING_CODEX_BIN": executable, "MEETING_CODEX_MODEL": "example-model"}), \
             patch.object(meeting.subprocess, "run", side_effect=run):
            result = meeting._complete(meeting.SYSTEM_PROMPT, text, meeting._PART_SCHEMA)
        self.assertEqual(result, expected)

    def test_chunking_keeps_every_source_character_and_reference(self):
        units = [Utterance("甲" * 17001, 0, 17000, "1"), Utterance("乙" * 7000, 17000, 24000, "2")]
        with patch.dict(os.environ, {"MEETING_CHUNK_CHARS": "4000"}):
            chunks = meeting._chunks(units)
        text = "".join(line for chunk in chunks for _, line in chunk)
        self.assertEqual(text.count("甲"), 17001)
        self.assertEqual(text.count("乙"), 7000)
        self.assertGreater(len(chunks), 2)

    def test_chunk_resume_reuses_finished_parts(self):
        units = [Utterance("甲" * 3000), Utterance("乙" * 3000)]
        result = Transcript("甲" * 3000 + "乙" * 3000, units)
        first = part()
        first["quotes"] = []
        first["actions"][0]["evidence"] = ["u00001"]
        second = json.loads(json.dumps(first))
        for key in ("conclusions", "topics", "actions"):
            second[key][0]["evidence"] = ["u00002"]
        with patch.dict(os.environ, {"MEETING_CHUNK_CHARS": "4000"}):
            with patch.object(meeting, "_complete", side_effect=[first, RuntimeError("temporary")]):
                with self.assertRaises(RuntimeError):
                    meeting.summarize(self.audio, result, self.date, 700, "测试")
            overview = {"title": "整场", "summary": "摘要", "background": "背景", "category": "family"}
            with patch.object(meeting, "_complete", side_effect=[second, overview]) as complete:
                state, _ = meeting.summarize(self.audio, result, self.date, 700, "测试")
            self.assertEqual(complete.call_count, 2)
            self.assertEqual(len(state["parts"]), 2)
            self.assertEqual(state["overview"]["category"], "family")

    def test_family_recording_is_filed_and_linked_without_matching_a_work_series(self):
        series = meeting.meeting_directory() / "例会/项目周会.md"
        series.parent.mkdir(parents=True)
        series.write_text("原有例会记录")
        draft = dict(part(), title="家庭照护安排", category="parenting")
        result = parse_result(asr_data())
        with patch.object(meeting, "_complete", return_value=draft) as complete:
            target, entry = meeting.write_meeting(self.audio, result, self.date, 660, "项目周会")
            obsidian.append_entry(entry, self.date, source_id(self.audio))
            retry_target, _ = meeting.write_meeting(self.audio, result, self.date, 660, "项目周会")
            complete.assert_called_once()
        self.assertEqual(target, self.vault / "4 家庭/5 对话录音/2026-11-13 家庭照护安排.md")
        self.assertEqual(retry_target, target)
        self.assertIn('type: "生活对话"', target.read_text())
        self.assertIn("## 逐字稿", target.read_text())
        self.assertIn("[00:03–00:05] 【说话人 2】好的，我来核对。", target.read_text())
        self.assertEqual(series.read_text(), "原有例会记录")
        self.assertIn("[[4 家庭/5 对话录音/2026-11-13 家庭照护安排|家庭照护安排]]",
                      obsidian._journal_path(self.date).read_text())

    def test_anonymous_first_person_is_not_mine(self):
        result = parse_result(asr_data())
        refs = {"u00001": result.utterances[0], "u00002": result.utterances[1]}
        body, mine, others = meeting.render_body({"parts": [part()], "overview": part()}, refs, result)
        self.assertEqual((mine, others), (0, 1))
        self.assertIn("说话人 2（身份及归属待确认）", body)
        self.assertNotIn("— 柯基", body)

    def test_quote_copies_source_verbatim_and_invalid_evidence_is_rejected(self):
        result = parse_result(asr_data())
        refs = {"u00001": result.utterances[0], "u00002": result.utterances[1]}
        bad = part()
        bad["quotes"][0]["text"] = "不存在的原话"
        checked = meeting._validate_part(bad, refs)
        self.assertEqual(checked["quotes"][0]["text"], "先核对指标。")
        bad = part()
        bad["actions"][0]["evidence"] = ["u99999"]
        with self.assertRaises(ValueError):
            meeting._validate_part(bad, refs)

    def test_meeting_and_diary_retry_preserve_manual_edits_and_no_duplicate(self):
        result = parse_result(asr_data())
        save_transcript(self.audio, result)
        with patch.object(meeting, "_complete", return_value=part()) as complete:
            target, entry = meeting.write_meeting(self.audio, result, self.date, 660, "录音测试")
            target.write_text(target.read_text() + "\n手工补充内容\n")
            obsidian.append_entry(entry, self.date, source_id(self.audio))
            target2, entry2 = meeting.write_meeting(self.audio, result, self.date, 660, "录音测试")
            obsidian.append_entry(entry2, self.date, source_id(self.audio))
            complete.assert_called_once()
        self.assertEqual(target, target2)
        self.assertIn("手工补充内容", target.read_text())
        self.assertEqual(target.read_text().count("<!-- listen-watch:"), 1)
        self.assertEqual(target.read_text().count("## 逐字稿"), 1)
        diary = obsidian._journal_path(self.date).read_text()
        self.assertEqual(diary.count("<!-- listen-watch:"), 1)
        self.assertIn("[[10 工作/2 会议/2026-11-13 指标核对|指标核对]]", diary)
        self.assertNotIn("先核对指标。", diary)

    def test_existing_note_with_same_title_is_not_overwritten(self):
        directory = meeting.meeting_directory()
        directory.mkdir(parents=True)
        existing = directory / "2026-11-13 指标核对.md"
        existing.write_text("原来的会议")
        with patch.object(meeting, "_complete", return_value=part()):
            target, _ = meeting.write_meeting(self.audio, parse_result(asr_data()), self.date, 660, "测试")
        self.assertNotEqual(target, existing)
        self.assertEqual(existing.read_text(), "原来的会议")

    def test_recurring_meeting_appends_to_date_and_links_to_section(self):
        series = meeting.meeting_directory() / "例会/图搜周会.md"
        series.parent.mkdir(parents=True)
        series.write_text("---\nupdated: 2026-11-01\n---\n# 图搜周会\n\n## 2026-11-06\n\n旧内容\n")
        with patch.object(meeting, "_complete", return_value=part()):
            target, entry = meeting.write_meeting(self.audio, parse_result(asr_data()), self.date, 660, "图搜周会")
            meeting.write_meeting(self.audio, parse_result(asr_data()), self.date, 660, "图搜周会")
        self.assertEqual(target, series)
        content = series.read_text()
        self.assertEqual(content.count("## 2026-11-13"), 1)
        self.assertIn("旧内容", content)
        self.assertIn("#### 会议结论", content)
        self.assertEqual(content.count("#### 逐字稿"), 1)
        self.assertIn("图搜周会#2026-11-13", entry)

    def test_backfill_keeps_transcript_inside_its_recurring_recording(self):
        key = source_id(self.audio)
        before = f"## 2026-11-13\n\n<!-- listen-watch:{key} -->\n### 10:00 · 第一场\n\n手工整理\n\n"
        after = "### 11:00 · 第二场\n\n第二场整理\n\n#### 来源\n\n第二场录音\n"
        content = before + after
        transcript = Transcript("分句之外的完整文字", [Utterance("保留原分句。", 1000, 2000, "1")])
        updated = meeting._include_transcript(content, key, transcript, series=True)
        self.assertTrue(updated.startswith(before + "#### 逐字稿"))
        self.assertTrue(updated.endswith(after))
        self.assertIn("[00:01–00:02] 【说话人 1】保留原分句。", updated)
        self.assertIn("分句之外的完整文字", updated)
        self.assertEqual(meeting._include_transcript(updated, key, transcript, series=True), updated)

    def test_transcript_without_utterances_preserves_raw_text_and_markdown(self):
        key = source_id(self.audio)
        content = f"<!-- listen-watch:{key} -->\n\n整理稿\n\n## 来源\n"
        original = "第一段。\n~~~\n## 录音原话"
        updated = meeting._include_transcript(content, key, Transcript(original))
        self.assertIn("> ~~~~text\n> 第一段。\n> ~~~\n> ## 录音原话\n> ~~~~", updated)
        self.assertLess(updated.index("整理稿"), updated.index("## 逐字稿"))
        self.assertLess(updated.index("## 逐字稿"), updated.index("## 来源"))

    def test_month_directory_diary_is_found(self):
        directory = Path(obsidian.JOURNAL_DIR) / "2026年11月"
        directory.mkdir(parents=True)
        nested = directory / "2026-11-13.md"
        nested.write_text("## 语音记录\n\n---\n## 其他\n")
        obsidian.append_entry("会议入口\n", self.date, "id")
        self.assertEqual(obsidian._journal_path(self.date), nested)
        self.assertFalse((directory.parent / nested.name).exists())
        self.assertLess(nested.read_text().index("会议入口"), nested.read_text().index("---"))

    def test_concurrent_diary_writes_do_not_lose_entries(self):
        threads = [threading.Thread(target=obsidian.append_entry, args=(f"条目{i}\n", self.date, str(i))) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        text = obsidian._journal_path(self.date).read_text()
        for i in range(8):
            self.assertIn(f"条目{i}", text)


class Routing(Isolated):
    def test_daemon_bootstrap_overrides_inherited_garbled_journal_path(self):
        import main
        import runpy
        script = self.root / "main.py"
        script.write_text(Path(main.__file__).read_text(encoding="utf-8"), encoding="utf-8")
        expected = str(self.root / "知识库/日记")
        (self.root / ".env").write_text("OBSIDIAN_JOURNAL_DIR=" + expected + "\n", encoding="utf-8")
        with patch.dict(os.environ, {"OBSIDIAN_JOURNAL_DIR": "inherited-garbled-path"}), \
             patch("listen_watch.locking.file_lock", side_effect=BlockingIOError):
            namespace = runpy.run_path(str(script), run_name="__main__")
            namespace["_run_handler"].close()
            namespace["_err_handler"].close()
            self.assertEqual(os.environ["OBSIDIAN_JOURNAL_DIR"], expected)

    def test_recording_in_another_process_is_deferred(self):
        import main
        from listen_watch.locking import file_lock
        with file_lock("recording:" + str(self.audio.resolve())):
            with patch.object(main, "_process_once_locked") as process:
                with self.assertRaises(transcriber.TranscriptionPending):
                    main._process_once(self.audio, 601)
                process.assert_not_called()

    def test_diary_failure_retries_without_ai_or_meeting_overwrite(self):
        import main
        data = asr_data()
        data["result"]["text"] += "这句话只在整段转写里。"
        result = parse_result(data)

        def cache_asr_result(path, **_):
            save_transcript(path, result)
            return result

        with patch.object(db, "DB_PATH", self.root / "processed.db"), \
             patch.object(transcriber, "transcribe_detailed", side_effect=cache_asr_result) as asr, \
             patch.object(main, "get_memo_title", return_value="测试"), \
             patch.object(meeting, "_complete", return_value=part()) as complete:
            db.init_db()
            with patch.object(obsidian, "append_entry", side_effect=OSError("disk temporarily unavailable")):
                with self.assertRaises(OSError):
                    main._process_once(self.audio, 601)
            note = next(meeting.meeting_directory().glob("*.md"))
            first_write = note.read_text()
            self.assertIn("- 需要核对指标", first_write)
            self.assertIn("[00:03–00:05] 【说话人 2】好的，我来核对。", first_write)
            self.assertIn(result.text, first_write)
            self.assertLess(first_write.index("## 会议结论"), first_write.index("## 逐字稿"))
            edited = first_write + "\n手工补充\n"
            note.write_text(edited)
            main._process_once(self.audio, 601)
            asr.assert_called_once_with(self.audio, meeting=True, deferred=True)
            complete.assert_called_once()
        self.assertEqual(note.read_text(), edited)
        self.assertEqual(obsidian._journal_path(self.date).read_text().count("<!-- listen-watch:"), 1)

    def test_exact_threshold_short_and_long_routes(self):
        import main
        transcript = parse_result(asr_data())
        with patch.object(main, "get_transcription", return_value=None), \
             patch("listen_watch.transcript.load_transcript", return_value=transcript), \
             patch.object(main, "get_memo_title", return_value="测试"), \
             patch.object(obsidian, "append_memo") as short, \
             patch.object(obsidian, "append_entry") as diary, \
             patch.object(meeting, "write_meeting", return_value=(self.root / "note.md", "会议入口")) as long:
            main._process_once(self.audio, 600)
            short.assert_called_once()
            long.assert_not_called()
            main._process_once(self.audio, 601)
            long.assert_called_once()
            diary.assert_called_once()

    def test_short_diary_uses_complete_text_and_retains_annotated_archive(self):
        import main

        data = asr_data()
        first_paragraph = '先核对指标。' + '接下来核对本月的各项数据，' * 12 + '最后说：“记下差异。”'
        last_paragraph = '好的，我来核对。'
        data["result"]["text"] = first_paragraph + last_paragraph
        result = parse_result(data)
        cache_path = save_transcript(self.audio, result)
        with patch.object(main, "get_transcription", return_value=None), \
             patch.object(main, "get_memo_title", return_value="测试"):
            main._process_once(self.audio, 600)

        journal = obsidian._journal_path(self.date).read_text(encoding="utf-8")
        self.assertIn(f"### 10:00 · 测试\n\n{first_paragraph}\n\n{last_paragraph}", journal)
        self.assertNotIn("说话人", journal)
        self.assertNotIn("00:01", journal)
        self.assertIn("[00:01–00:02] 【说话人 1】", cache_path.with_suffix(".txt").read_text(encoding="utf-8"))

    def test_pending_never_falls_back_to_whisper(self):
        import main
        from listen_watch import local_whisper
        with patch.object(transcriber, "transcribe_detailed", side_effect=transcriber.TranscriptionPending()), \
             patch.object(local_whisper, "transcribe") as local:
            with self.assertRaises(transcriber.TranscriptionPending):
                main._transcribe_with_fallback(self.audio, meeting=True)
            local.assert_not_called()

    def test_silent_terminal_never_falls_back_or_remains_failed(self):
        import main
        from listen_watch import local_whisper
        silent = Transcript(text="", terminal_reason="silent_audio")
        with patch.object(transcriber, "transcribe_detailed", return_value=silent), \
             patch.object(local_whisper, "is_enabled", return_value=True), \
             patch.object(local_whisper, "transcribe") as local:
            self.assertEqual(main._transcribe_with_fallback(self.audio).terminal_reason, "silent_audio")
            local.assert_not_called()
        with patch.object(main, "is_processed", return_value=False), \
             patch.object(main, "get_audio_duration_seconds", return_value=6), \
             patch.object(main, "get_memo_title", return_value="测试静音"), \
             patch.object(main, "save_file_info"), \
             patch.object(main, "_process_once", side_effect=main.EmptyTranscriptionError()), \
             patch.object(main, "mark_skipped") as skipped, \
             patch.object(main, "mark_failed") as failed:
            main.on_new_memo(self.audio)
            skipped.assert_called_once_with(self.audio)
            failed.assert_not_called()

    def test_queue_waiting_meeting_does_not_block_short_or_another_meeting(self):
        events = {name: threading.Event() for name in ("meeting", "short", "other")}
        attempts = []
        def callback(path):
            attempts.append(path.name)
            if path.name == "meeting" and attempts.count("meeting") == 1:
                raise transcriber.TranscriptionPending(retry_after=0.2)
            events[path.name].set()
        queue = WorkQueue(callback, lambda p: p.name != "short")
        queue.start()
        try:
            for name in ("meeting", "short", "other", "meeting"):
                queue.submit(self.root / name)
            self.assertTrue(events["short"].wait(1))
            self.assertTrue(events["other"].wait(1))
            self.assertTrue(events["meeting"].wait(1))
            self.assertEqual(attempts.count("meeting"), 2)
        finally:
            queue.stop()

    def test_historical_skipped_not_requeued(self):
        with patch.object(db, "DB_PATH", self.root / "test.db"):
            db.init_db()
            db.mark_skipped(self.audio)
            self.assertTrue(db.is_processed(self.audio))
            self.assertEqual(db.get_unprocessed(self.root), [])


if __name__ == "__main__":
    unittest.main()
