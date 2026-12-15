import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from hashlib import sha256
from unittest.mock import Mock, patch

import inbox
from capture import reference_marker, video_identity
from jobs import CaptureJobs

URL = 'https://www.bilibili.com/video/BV1234567890/'
PAYLOAD = (URL, '', '', False)


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / 'state' / 'jobs.sqlite'
        self.item = self.root / '手机分享收件箱' / '视频分享-123.md'
        self.note = self.root / '视频灵感' / '第一期 · 分享.md'
        self.item.parent.mkdir()
        self.note.parent.mkdir()
        self.archive = self.db.parent / 'archived-mobile-shares'
        self.status = {'status': 'finished', 'message': '已保存 ' + self.note.name}
        with patch('jobs.Thread'):
            self.jobs = CaptureJobs(self.db, Mock())

    def run_one(self):
        # Interrupt the single-worker loop as soon as it would idle.
        self.jobs.wake.wait = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.jobs.run_queue()
        self.assertLessEqual(self.jobs.wake.wait.call_args.args[0], 30)

    def test_retry_after_sleep_and_restart(self):
        self.item.write_text(URL)
        os.utime(self.item, (1, 1))
        self.jobs.save.return_value = ('needs_media', '暂未同步')
        for now in (100, 400, 1000, 2200):
            with patch('time.time', return_value=now):
                inbox.scan(self.item.parent, self.jobs, {}, {})
                self.run_one()
        self.assertEqual(self.jobs.save.call_count, 4)
        self.assertTrue(self.item.exists())
        with patch('jobs.Thread'):
            restarted = CaptureJobs(self.db, Mock(return_value=('finished', self.status['message'])))
        self.jobs = restarted
        with patch('time.time', return_value=2201):
            inbox.scan(self.item.parent, restarted, {}, {})
            self.run_one()
            restarted.save.assert_not_called()
        with patch('time.time', return_value=12000):
            inbox.scan(self.item.parent, restarted, {}, {})
            inbox.scan(self.item.parent, restarted, {}, {})
            self.run_one()
            restarted.save.assert_called_once_with(*PAYLOAD)
            self.write_note()
            inbox.scan(self.item.parent, restarted, {}, {})
        self.assertFalse(self.item.exists())
        self.assertEqual(next(self.archive.iterdir()).read_text(), URL)

    def test_reconnect_before_long_backoff_expires(self):
        key = 'icloud_1'
        job = self.jobs.submit(PAYLOAD, key)
        with self.jobs.connect() as db:
            db.execute("UPDATE jobs SET status='needs_media', payload='[]', attempts=8, retry_at=87400")
        with patch('time.time', return_value=2000):
            for restart in (None, 1010):
                self.jobs.submit(PAYLOAD, key, from_inbox=True, resumed_at=restart)
                self.assertEqual(self.jobs.status(job)['status'], 'needs_media')
            self.jobs.submit(PAYLOAD, key, from_inbox=True, resumed_at=1900)
            self.assertEqual(self.jobs.status(job)['status'], 'queued')

    def test_write_failure_requires_present_original(self):
        key = 'icloud_test'
        job = self.jobs.submit(PAYLOAD, key)
        self.jobs.save.side_effect = OSError()
        self.run_one()
        with patch('time.time', return_value=time.time() + 3600):
            self.assertEqual(self.jobs.submit(PAYLOAD, key), job)
            self.assertEqual(self.jobs.status(job)['status'], 'failed')
            with self.assertRaises(ValueError):
                self.jobs.submit((URL, '', '不同用途', False), key, from_inbox=True)
            self.assertEqual(self.jobs.submit(PAYLOAD, key, from_inbox=True), job)
            self.assertEqual(self.jobs.status(job)['status'], 'queued')

    def test_dedup_and_unfinished_job_restart(self):
        job = self.jobs.submit(PAYLOAD, 'icloud_1', 'alias')
        with patch('jobs.Thread'):
            self.jobs = CaptureJobs(self.db, Mock(return_value=('finished', '完成')))
        other = ('分享 ' + URL, '', '', False)
        self.assertEqual(self.jobs.submit(other, 'icloud_2', 'alias', from_inbox=True), job)
        self.run_one()
        self.jobs.save.assert_called_once_with(*PAYLOAD)
        self.assertEqual(self.jobs.status(job)['status'], 'finished')

    def test_worker_and_listener_recover(self):
        with patch.object(self.jobs, 'run_queue', side_effect=[sqlite3.OperationalError(), KeyboardInterrupt]), \
                patch('time.sleep') as sleep, self.assertRaises(KeyboardInterrupt):
            try:
                self.jobs.work()
            finally:
                sleep.assert_called_once_with(5)
        with patch('inbox.watch_changes', side_effect=[sqlite3.OperationalError(), KeyboardInterrupt]) as watch, \
                patch('time.sleep'), patch('inbox.select.kqueue', create=True), self.assertRaises(KeyboardInterrupt):
            try:
                inbox.watch_inbox(self.item.parent, self.jobs)
            finally:
                self.assertEqual(watch.call_count, 2)

    def test_placeholder_becomes_readable(self):
        self.item.write_text(URL)
        os.utime(self.item, (1, 1))
        requests = {}
        info = Mock(st_flags=inbox.SF_DATALESS)
        with patch('inbox.sys.platform', 'darwin'), patch('inbox.subprocess.run', return_value=Mock(returncode=0)) as run:
            for _ in range(2):
                self.assertTrue(inbox.waiting_for_download(self.item, info, requests))
            run.assert_called_once()
            self.assertFalse(inbox.waiting_for_download(self.item, Mock(st_flags=0), requests))
        self.assertFalse(requests)

    def write_note(self, source=URL, intent='', transcript='文字已保存'):
        text = '---\n来源: "' + source + '"\n---\n'
        if intent:
            text += '\n## 我想怎么用\n\n' + intent + '\n\n'
        self.note.write_text(text + '\n## 视频口播全文\n\n' + transcript + '\n')

    def archive_share(self, url=URL, intent=''):
        content = '灵感分享 v1\n' + intent + '\n---分享链接---\n' + url
        self.item.write_text(content)
        digest = sha256(content.encode()).hexdigest()
        inbox.archive_completed_share(self.item, content, digest, url, intent, self.status, self.archive, {})

    def test_bili_tracking_and_episode(self):
        self.write_note()
        self.archive_share(URL + '?p=2&share_source=copy_web')
        self.assertTrue(self.item.exists())
        self.archive_share(URL + '?share_source=copy_web')
        self.assertFalse(self.item.exists())

    def test_intent_and_visual_integrity(self):
        self.write_note()
        self.archive_share(intent='开头')
        self.assertTrue(self.item.exists())
        self.write_note(intent='开头')
        self.archive_share(intent='开头')
        self.assertFalse(self.item.exists())
        self.status['video_source'] = URL
        self.archive_share(intent='开头')
        self.assertTrue(self.item.exists())
        with self.note.open('a') as note:
            note.write('\n' + reference_marker('开头') + '\n\n## 画面参考（AI 初稿）\n\n片头\n')
        self.archive_share(intent='开头')
        self.assertFalse(self.item.exists())

    def test_ocr_with_intent(self):
        url = 'https://xhslink.cn/o/test'
        result = '## 发布文案\n\n标题\n\n## 图片文字（OCR）\n\n正文\n'
        self.status['image_result_digest'] = sha256(result.encode()).hexdigest()
        body = '---\n来源: "' + url + '"\n内容类型: "图文"\n---\n\n## 我想怎么用\n\n配色\n\n' + result
        self.note.write_text(body + '改动')
        self.archive_share(url, '配色')
        self.assertTrue(self.item.exists())
        self.note.write_text(body)
        self.archive_share(url, '配色')
        self.assertFalse(self.item.exists())

    def test_pending_cleanup_only_after_full_result(self):
        pending = self.root / '视频待处理' / ('标题 [B 站 ' + video_identity({}, URL) + '].md')
        pending.parent.mkdir()
        raw = inbox.simple_note(URL, '标题', '', pending=True)
        pending.write_text(raw)
        self.write_note(transcript='> 只有提示')
        self.archive_share()
        self.assertTrue(self.item.exists() and pending.exists())
        self.write_note()
        pending.write_text(raw + '我的笔记')
        self.archive_share()
        self.assertTrue(pending.exists())
        pending.write_text(raw)
        self.archive_share()
        self.assertFalse(pending.exists())
        self.assertEqual(next((self.db.parent / 'archived-pending').iterdir()).read_text(), raw)

    def test_keep_changed_or_conflicting_original(self):
        self.item.write_bytes(b'changed')
        inbox.archive_verified(self.item, b'old', 'test', self.archive)
        self.assertTrue(self.item.exists())
        inbox.archive_verified(self.item, b'changed', 'test', self.archive)
        self.assertTrue(self.item.exists())
