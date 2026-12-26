import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import inbox
from jobs import CaptureJobs

SHARE_TEXT = ('7- 长按复制此条消息，打开抖音精选搜索，查看TA的更多作品。 '
              'https://v.douyin.com/dvVy821bMvk/ 8@4.com :4pm。')
AUTHOR_PAGE = 'https://jingxuan.douyin.com/m/user/104022551192'
USER_SHARE_URL = ('https://www.iesdouyin.com/share/user/MS4wLjABAAAAQng4vDrtsw?'
                  'activity_info=%7B%22social_author_id%22%3A%22104022551192%22%7D')


class FollowedAuthor(unittest.TestCase):
    def open_url(self, url):
        response = Mock()
        response.geturl.return_value = url
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        opener = Mock()
        opener.open.return_value = response
        return opener

    def test_direct_author_page(self):
        self.assertEqual(inbox.followed_author(AUTHOR_PAGE), AUTHOR_PAGE)

    def test_share_short_link_resolves_author_id(self):
        with patch('inbox.build_opener', return_value=self.open_url(USER_SHARE_URL)):
            self.assertEqual(inbox.followed_author(SHARE_TEXT), AUTHOR_PAGE)

    def test_video_short_link_is_not_a_follow(self):
        video = 'https://www.iesdouyin.com/share/video/7723217598996925750/'
        with patch('inbox.build_opener', return_value=self.open_url(video)):
            self.assertIsNone(inbox.followed_author(SHARE_TEXT))

    def test_video_link_needs_no_request(self):
        with patch('inbox.build_opener') as builder:
            self.assertIsNone(inbox.followed_author('https://www.douyin.com/video/7723217598996925750'))
        builder.assert_not_called()

    def test_author_page_without_id_is_rejected(self):
        with patch('inbox.build_opener',
                   return_value=self.open_url('https://www.iesdouyin.com/share/user/MS4wLjABAAAA')):
            with self.assertRaises(ValueError):
                inbox.followed_author(SHARE_TEXT)


class FollowAuthor(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / 'state'
        self.state.mkdir()
        (self.state / 'creators.json').write_text('[]')

    def test_add_is_idempotent(self):
        with patch('inbox.douyin_creator_links', return_value=['https://www.douyin.com/video/1']):
            self.assertTrue(inbox.follow_author(self.state, AUTHOR_PAGE))
            self.assertFalse(inbox.follow_author(self.state, AUTHOR_PAGE))
        self.assertEqual(json.loads((self.state / 'creators.json').read_text()),
                         [{'kind': 'douyin-creator', 'url': AUTHOR_PAGE}])


class UnfollowAuthor(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / 'state'
        self.state.mkdir()
        (self.state / 'creators.json').write_text(json.dumps([{'kind': 'douyin-creator', 'url': AUTHOR_PAGE}]))
        with sqlite3.connect(self.state / 'follow.sqlite') as connection:
            connection.execute('CREATE TABLE sources (url TEXT PRIMARY KEY)')
            connection.execute('CREATE TABLE video (url TEXT PRIMARY KEY)')
            connection.execute('INSERT INTO sources VALUES (?)', (AUTHOR_PAGE,))
            connection.execute('INSERT INTO video VALUES (?)', ('https://www.douyin.com/video/1',))

    def test_unfollow_removes_creator_and_source_state(self):
        self.assertTrue(inbox.unfollow_author(self.state, AUTHOR_PAGE))
        self.assertEqual(json.loads((self.state / 'creators.json').read_text()), [])
        with sqlite3.connect(self.state / 'follow.sqlite') as connection:
            self.assertEqual(connection.execute('SELECT count(*) FROM sources').fetchone()[0], 0)
            self.assertEqual(connection.execute('SELECT count(*) FROM video').fetchone()[0], 1)
        self.assertFalse(inbox.unfollow_author(self.state, AUTHOR_PAGE))

    def test_unfollow_without_follow_database(self):
        (self.state / 'follow.sqlite').unlink()
        self.assertTrue(inbox.unfollow_author(self.state, AUTHOR_PAGE))
        self.assertEqual(json.loads((self.state / 'creators.json').read_text()), [])


class FollowInbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / 'state' / 'jobs.sqlite'
        self.state = self.db.parent
        self.state.mkdir()
        (self.state / 'creators.json').write_text('[]')
        self.inbox = self.root / '手机分享收件箱'
        self.inbox.mkdir()
        self.item = self.inbox / '视频分享-1.md'
        self.item.write_text('灵感分享 v1\n\n---分享链接---\n' + SHARE_TEXT)
        os.utime(self.item, (1, 1))
        with patch('jobs.Thread'):
            self.jobs = CaptureJobs(self.db, Mock())

    def test_share_from_phone_follows_author_without_transcribing(self):
        with patch('inbox.followed_author', return_value=AUTHOR_PAGE), \
                patch('inbox.douyin_creator_links', return_value=['https://www.douyin.com/video/1']):
            inbox.scan(self.inbox, self.jobs, {}, {})
        self.assertEqual(json.loads((self.state / 'creators.json').read_text()),
                         [{'kind': 'douyin-creator', 'url': AUTHOR_PAGE}])
        self.assertFalse(self.item.exists())
        self.assertTrue((self.state / 'archived-mobile-shares').is_dir())
        self.jobs.save.assert_not_called()

    def test_share_with_unfollow_intent_removes_author(self):
        (self.state / 'creators.json').write_text(json.dumps([{'kind': 'douyin-creator', 'url': AUTHOR_PAGE}]))
        self.item.write_text('灵感分享 v1\n取消关注\n---分享链接---\n' + SHARE_TEXT)
        os.utime(self.item, (1, 1))
        with patch('inbox.followed_author', return_value=AUTHOR_PAGE):
            inbox.scan(self.inbox, self.jobs, {}, {})
        self.assertEqual(json.loads((self.state / 'creators.json').read_text()), [])
        self.assertFalse(self.item.exists())
        self.jobs.save.assert_not_called()

    def test_invalid_author_page_keeps_share_for_retry(self):
        errors = {}
        with patch('inbox.followed_author', return_value=AUTHOR_PAGE), \
                patch('inbox.douyin_creator_links', side_effect=ValueError('抖音精选没有返回作者作品列表。')):
            self.assertTrue(inbox.scan(self.inbox, self.jobs, {}, errors))
        self.assertTrue(self.item.exists())
        self.assertEqual(json.loads((self.state / 'creators.json').read_text()), [])
        self.assertIn(self.item, errors)
