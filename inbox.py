"""Ingest share files synced by iCloud into the local capture queue."""
from contextlib import closing
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import select
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qsl, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from capture import (MOBILE_USER_AGENT, get_bytes, get_platform, has_visual_result, share_url,
                     video_identity, web_share_url)
from watch import douyin_creator_links


XHS_SHARE_SUFFIX = re.compile(
    r'(?:存下这段话[，,]\s*去\s*【小红书】\s*速览笔记'
    r'|把内容复制好[，,]\s*打开【小红书】即可看到笔记详情'
    r'|复制这段文字[，,]\s*打开【小红书】一键直达笔记'
    r'|把口令拷走[，,]\s*打开【小红书】查看详情'
    r'|直达【小红书】看看这篇分享'
    r'|戳【小红书】围观这篇内容'
    r'|把文本复制好[，,]\s*进入【小红书】即可浏览全文'
    r'|复制文本后进入【小红书】[，,]\s*直接查看笔记'
    r'|这篇笔记在【小红书】等你来读'
    r'|先复制再进入【小红书】[，,]\s*笔记内容马上出现)[~～。!！]*')


def split_share_note(value):
    lines = value.strip().splitlines()
    for index, line in enumerate(lines):
        try:
            url = share_url(line)
        except ValueError:
            continue
        if get_platform(url) == '小红书':
            suffix = line.partition(url)[2].strip()
            if suffix and not XHS_SHARE_SUFFIX.fullmatch(suffix):
                return value.strip(), ''
        return '\n'.join(lines[:index + 1]), '\n'.join(lines[index + 1:]).strip()
    return value.strip(), ''


def read_share(value):
    if value.startswith('灵感分享 v1\n'):
        _, _, fields = value.partition('\n')
        intent, separator, share = fields.rpartition('\n---分享链接---\n')
        if not separator:
            raise ValueError('分享文件还没有完整同步。')
        try:
            is_xhs = get_platform(share_url(share)) == '小红书'
        except ValueError:
            is_xhs = False
        if is_xhs:
            share, appended = split_share_note(share)
            intent = '\n\n'.join(part for part in (intent.strip(), appended) if part)
        return share.strip(), intent.strip()
    return split_share_note(value)


def bili_identity(url):
    """Ignore known tracking parameters, never a different episode or segment."""
    parts = urlsplit(url)
    if parts.hostname not in ('www.bilibili.com', 'm.bilibili.com', 'bilibili.com') or parts.fragment:
        return None
    match = re.fullmatch(r'/video/(BV[0-9A-Za-z]+|av\d+)/?', parts.path)
    if not match:
        return None
    return match[1], sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                            if k not in ('share_source', 'share_medium', 'share_plat', 'spm_id_from'))


def same_bili_source(url, fields):
    identity = bili_identity(url)
    if identity:
        for field in fields:
            if field.startswith('来源: "'):
                source = json.loads(field.split(': ', 1)[1])
                return get_platform(source) == 'B 站' and bili_identity(source) == identity
    return False


def saved_section(body, heading):
    _, found, section = body.partition(f'\n## {heading}\n\n')
    if not found:
        return ''
    section = re.split(r'(?m)^## |^<!-- inspiration-reference:', section, maxsplit=1)[0]
    return '\n'.join(line for line in section.splitlines()
                     if line.strip() and not line.lstrip().startswith(('>', '#', '<!--'))).strip()


# Darwin's SF_DATALESS flag is missing from older versions of Python's stat module.
SF_DATALESS = 0x40000000


def waiting_for_download(path, info, requests):
    if sys.platform != 'darwin' or not info.st_flags & SF_DATALESS:
        requests.pop(path, None)
        return False
    if path not in requests:
        requests[path] = time.monotonic() + 60
        try:
            result = subprocess.run(['/usr/bin/brctl', 'download', str(path)],
                                    capture_output=True, text=True, timeout=10)
        except subprocess.TimeoutExpired:
            raise OSError(f'{path.name} 请求 iCloud 下载超时') from None
        if result.returncode:
            raise OSError(result.stderr.strip() or f'brctl 退出码 {result.returncode}')
        print(f'{path.name}：已请求 iCloud 下载', file=sys.stderr, flush=True)
    return True


def archive_completed_share(path, content, digest, share, intent, status, archive, download_requests):
    if not status or status['status'] != 'finished':
        return
    url = share_url(share)
    platform = get_platform(url)
    prefix, _, suffix = share.partition(url)
    default_xhs = platform == '小红书' and len(share.splitlines()) == 1 and (
        not suffix.strip() or XHS_SHARE_SUFFIX.fullmatch(suffix.strip()))
    default_bili = platform == 'B 站' and not suffix.strip() and re.fullmatch(
        r'【[^\n]+[-－–]哔哩哔哩】', prefix.strip())
    default_douyin = platform == '抖音' and re.fullmatch(
        r'\d+\.\d+\s+复制打开抖音[，,]\s*看看【[^】]+】[^\n]*',
        prefix.strip()) and re.fullmatch(r'[A-Za-z0-9@./:$ %_-]*', suffix.strip())
    if share != url and not any((default_xhs, default_bili, default_douyin)):
        return
    raw_name = status.get('note_name') or re.split(
        r'(?<=\.md) · ', status['message'].partition(' ')[2], maxsplit=1)[0]
    if Path(raw_name).name != raw_name or not raw_name.endswith('.md'):
        return
    note = path.parent.parent / '视频灵感' / raw_name
    if note.is_symlink():
        return
    if waiting_for_download(note, note.stat(), download_requests):
        return True
    body = note.read_text(encoding='utf-8-sig')
    header = body.split('---\n', 2)
    if len(header) != 3 or header[0]:
        return
    fields = set(header[1].splitlines())
    source = json.dumps(url, ensure_ascii=False)
    verified = json.dumps(status.get('video_source') or url, ensure_ascii=False)
    original_links = {f'来源: {source}', f'原分享链接: {source}'}
    image_digest = status.get('image_result_digest')
    if image_digest:
        _, marker, result = header[2].partition('\n## 发布文案\n')
        if (not original_links.intersection(fields) or '内容类型: "图文"' not in fields
                or not marker or sha256((marker[1:] + result).encode()).hexdigest() != image_digest):
            return
    elif not saved_section(header[2], '视频口播全文'):
        return
    elif not (original_links | {f'来源: {verified}'}).intersection(fields) and not (
            platform == 'B 站' and same_bili_source(url, fields)):
        return
    if intent:
        if f'\n## 我想怎么用\n\n{intent}\n\n' not in header[2]:
            return
        # Legacy captures predate visual analysis. Image posts use the OCR
        # digest above. Modern video captures must still have the requested frames.
        if not image_digest and (status.get('video_source') or '视频编号: ' in header[1]
                                 or '<!-- inspiration-reference:' in body):
            if not has_visual_result(body, intent):
                return
    original = path.read_bytes()
    if original.decode('utf-8-sig').replace('\r\n', '\n').replace('\r', '\n').strip() != content:
        return
    try:
        archive_pending(path.parent.parent, url, intent, archive.parent / 'archived-pending')
    except (OSError, ValueError) as error:
        print(f'保留待处理笔记：{type(error).__name__}', file=sys.stderr, flush=True)
    archive_verified(path, original, digest, archive)


def simple_note(url, title, intent, pending=False, followed=False):
    fields = [
        f'来源: {json.dumps(url, ensure_ascii=False)}',
        f'标题: {json.dumps(title, ensure_ascii=False)}',
    ]
    if followed:
        fields.append('入口: "特别关注"')
    note = '\n'.join(['---', *fields, '---', '', '# ' + title, ''])
    if intent.strip():
        note += '\n## 我想怎么用\n\n' + intent.strip() + '\n'
    if pending:
        note += '\n## 状态\n\n暂未提取口播。原链接已保留。\n'
    return note


def archive_pending(vault, url, intent, archive):
    """Only retire untouched link-only stubs after verifying the matching result."""
    suffix = f' [{get_platform(url)} {video_identity({}, url)}].md'
    directory = vault / '视频待处理'
    if directory.is_symlink() or not directory.is_dir():
        return
    for path in directory.iterdir():
        if not path.name.endswith(suffix) or path.is_symlink() or not path.is_file():
            continue
        raw = path.read_bytes()
        lines = raw.decode().splitlines()
        if len(lines) < 3 or not lines[2].startswith('标题: "'):
            continue
        title = json.loads(lines[2][4:])
        expected = simple_note(url, title, intent, pending=True).encode()
        if raw == expected:
            archive_verified(path, raw, sha256(raw).hexdigest(), archive)


def archive_verified(path, original, digest, archive):
    if path.is_symlink():
        return
    archive.mkdir(parents=True, exist_ok=True)
    target = archive / f'{digest}-{path.name}'
    with tempfile.TemporaryDirectory(dir=archive) as staging:
        backup = Path(staging) / 'share'
        with backup.open('wb') as file:
            file.write(original)
            file.flush()
            os.fsync(file.fileno())
        try:
            os.link(backup, target)
        except FileExistsError:
            if target.read_bytes() != original:
                return
    if path.read_bytes() == original:
        path.unlink()


JINGXUAN_AUTHOR = re.compile(r'^/m/user/([0-9]{1,24})/?$')


class DouyinShareRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        if get_platform(new_url) != '抖音':
            raise ValueError('抖音分享链接跳转到了其他网站。')
        return super().redirect_request(request, response, code, message, headers, new_url)


def followed_author(share):
    """Return the 精选 author page URL when the share is an author page, else None."""
    try:
        url = share_url(share)
    except ValueError:
        return None
    parts = urlsplit(url)
    if parts.hostname == 'jingxuan.douyin.com' and JINGXUAN_AUTHOR.fullmatch(parts.path):
        return f'https://jingxuan.douyin.com/m/user/{JINGXUAN_AUTHOR.fullmatch(parts.path)[1]}'
    if parts.hostname != 'v.douyin.com' and not (parts.hostname or '').endswith('iesdouyin.com'):
        return None
    opener = build_opener(DouyinShareRedirects())
    with opener.open(Request(url, headers={'User-Agent': MOBILE_USER_AGENT}), timeout=12) as response:
        target = urlsplit(response.geturl())
    if target.hostname not in ('www.iesdouyin.com', 'iesdouyin.com') or not target.path.startswith('/share/user/'):
        return None
    try:
        activity = json.loads(dict(parse_qsl(target.query)).get('activity_info') or '{}')
        author = str(activity.get('social_author_id') or '')
    except (ValueError, AttributeError):
        author = ''
    if not re.fullmatch(r'[0-9]{1,24}', author):
        raise ValueError('抖音分享链接没有带有作者编号，请在抖音精选的作者主页重新分享。')
    return f'https://jingxuan.douyin.com/m/user/{author}'


def follow_author(state, url):
    """Add a 精选 author page to creators.json; return False when already followed."""
    path = state / 'creators.json'
    with (state / 'creators.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        sources = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(sources, list):
            raise ValueError('特别关注配置格式不正确。')
        if any(isinstance(source, dict) and source.get('url') == url for source in sources):
            return False
        douyin_creator_links(url, get_bytes)
        sources.append({'kind': 'douyin-creator', 'url': url})
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as temporary:
            json.dump(sources, temporary, indent=2)
        os.replace(temporary.name, path)
    return True


UNFOLLOW_INTENT = '取消关注'


def unfollow_author(state, url):
    """Stop following a 精选 author page; return False when it was not followed."""
    path = state / 'creators.json'
    with (state / 'creators.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        sources = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(sources, list):
            raise ValueError('特别关注配置格式不正确。')
        remaining = [source for source in sources
                     if not (isinstance(source, dict) and source.get('url') == url)]
        if len(remaining) == len(sources):
            return False
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as temporary:
            json.dump(remaining, temporary, indent=2)
        os.replace(temporary.name, path)
    database = state / 'follow.sqlite'
    if database.exists():
        with closing(sqlite3.connect(database, timeout=5)) as connection, connection:
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if 'sources' in tables:
                connection.execute('DELETE FROM sources WHERE url = ?', (url,))
    return True


def scan(directory, jobs, download_requests, errors, resumed_at=None):
    incomplete = False
    files = [*directory.glob('*.txt'), *directory.glob('*.md')]
    now = time.monotonic()
    for path, deadline in list(download_requests.items()):
        if now >= deadline:
            del download_requests[path]
    for removed in errors.keys() - set(files):
        del errors[removed]
    for path in sorted(files):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            info = path.stat()
            if info.st_size > 15000:
                continue
            if time.time_ns() - info.st_mtime_ns < 500_000_000:
                incomplete = True
                continue
            if waiting_for_download(path, info, download_requests):
                incomplete = True
                continue
            content = path.read_text(encoding='utf-8-sig').strip()
            after = path.stat()
            if (info.st_ino, info.st_size, info.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
                incomplete = True
                continue
            share, intent = read_share(content)
            web_share_url(share)
            digest = sha256(content.encode()).hexdigest()
            follow = followed_author(share)
            if follow:
                state = jobs.database.parent
                if intent.strip() == UNFOLLOW_INTENT:
                    removed = unfollow_author(state, follow)
                    print(f'特别关注：{"已取消关注" if removed else "未在关注中"} {follow}',
                          file=sys.stderr, flush=True)
                else:
                    added = follow_author(state, follow)
                    print(f'特别关注：{"已关注" if added else "已在关注中"} {follow}',
                          file=sys.stderr, flush=True)
                archive_verified(path, path.read_bytes(), digest, state / 'archived-mobile-shares')
                errors.pop(path, None)
                continue
            dedup_key = None
            video = None
            try:
                video = urlsplit(share_url(share))
            except ValueError:
                pass
            else:
                if video.hostname in ('v.douyin.com', 'www.douyin.com') and (
                        video.hostname == 'v.douyin.com' or re.fullmatch(r'/video/\d+/?', video.path)):
                    url = video._replace(query='', fragment='').geturl().rstrip('/')
                    dedup_key = 'icloud_video_' + sha256(f'{url}\n{intent}'.encode()).hexdigest()
            namespace = 'icloud_visual_' if intent and not content.startswith('灵感分享 v1\n') else 'icloud_'
            if video is not None and get_platform(video.geturl()) == '小红书':
                namespace = 'icloud_xhs_media_v2_' + namespace
            if (intent and namespace.startswith('icloud_xhs_media_v2_')
                    and content.startswith('灵感分享 v1\n')
                    and share != content.rsplit('\n---分享链接---\n', 1)[-1].strip()):
                namespace = 'icloud_multiline_' + namespace
            job = jobs.submit((share, '', intent, False), namespace + digest, dedup_key,
                              from_inbox=True, resumed_at=resumed_at)
            if video is not None:
                if archive_completed_share(path, content, digest, share, intent, jobs.status(job),
                                           jobs.database.parent / 'archived-mobile-shares', download_requests):
                    incomplete = True
            errors.pop(path, None)
        except (OSError, ValueError) as error:
            detail = str(error)
            if errors.get(path) != detail:
                print(f'收件箱文件 {path.name} 将重试：{detail}', file=sys.stderr, flush=True)
                errors[path] = detail
            incomplete = True
    return incomplete


def watch_files(directory, queue, watched):
    paths = {directory, *directory.glob('*.md'), *directory.glob('*.txt')}
    identities = {}
    for path in paths:
        try:
            info = path.stat()
            identities[path] = (info.st_dev, info.st_ino)
        except OSError:
            continue
    for path, (descriptor, identity) in list(watched.items()):
        if identities.get(path) != identity:
            os.close(descriptor)
            del watched[path]
    for path, identity in identities.items():
        if path in watched:
            continue
        try:
            descriptor = os.open(path, getattr(os, 'O_EVTONLY', os.O_RDONLY))
        except OSError:
            continue
        try:
            queue.control([select.kevent(
                descriptor, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_ATTRIB
                | select.KQ_NOTE_RENAME | select.KQ_NOTE_DELETE | select.KQ_NOTE_REVOKE,
            )], 0)
        except OSError:
            os.close(descriptor)
            continue
        watched[path] = descriptor, identity


def watch_changes(directory, jobs):
    read_fd, write_fd = os.pipe()
    os.set_blocking(read_fd, False)
    os.set_blocking(write_fd, False)
    watched = {}

    def notify_finished():
        try:
            os.write(write_fd, b'\0')
        except OSError:
            pass  # A notification is already pending, or the watcher closed.

    try:
        with closing(select.kqueue()) as queue:
            queue.control([select.kevent(read_fd, filter=select.KQ_FILTER_READ,
                                        flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR)], 0)
            jobs.on_finished = notify_finished
            retries = 0
            download_requests, errors = {}, {}
            resumed_at = last_scan = time.time()
            while True:
                now = time.time()
                # Reconcile after a long gap even without a filesystem event.
                if now - last_scan > 90:
                    resumed_at = now
                    retries = 0
                    download_requests.clear()
                    print('恢复收件箱扫描，重新检查未完成的分享。', file=sys.stderr, flush=True)
                last_scan = now
                os.listdir(directory)
                watch_files(directory, queue, watched)
                incomplete = scan(directory, jobs, download_requests, errors, resumed_at)
                # iCloud can replace files without delivering a local vnode notification.
                timeout = 30
                if directory not in watched:
                    timeout = 2
                elif incomplete and retries < 6:
                    timeout = 2 ** retries
                    retries += 1
                events = queue.control(None, 64, timeout)
                if any(event.ident == read_fd for event in events):
                    try:
                        while os.read(read_fd, 4096):
                            pass
                    except BlockingIOError:
                        pass
                if any(event.filter == select.KQ_FILTER_VNODE for event in events):
                    retries = 0
                    # Give iCloud time to finish writing or replacing a note.
                    time.sleep(0.4)
    finally:
        jobs.on_finished = None
        for descriptor, _ in watched.values():
            os.close(descriptor)
        os.close(read_fd)
        os.close(write_fd)


def watch_inbox(directory: Path, jobs):
    last_error = None
    while True:
        try:
            # pathlib.glob may silently hide permission errors on macOS.
            os.listdir(directory)
            ready_file = os.environ.get('CAPTURE_INBOX_READY_FILE')
            if ready_file:
                Path(ready_file).write_text(str(os.getpid()))
            print(f'收件箱就绪：{directory}', file=sys.stderr, flush=True)
            if hasattr(select, 'kqueue'):
                watch_changes(directory, jobs)
            else:
                download_requests, errors = {}, {}
                while True:
                    scan(directory, jobs, download_requests, errors)
                    time.sleep(20)
        except Exception as error:
            # A transient SQLite or watcher error must not permanently stop
            # just the inbox thread while launchd sees a healthy HTTP server.
            if str(error) != last_error:
                print(f'收件箱暂不可用，将重试：{error}', file=sys.stderr, flush=True)
                last_error = str(error)
            time.sleep(20)
