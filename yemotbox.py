"""Messages left on another line (a Yemot HaMashiach system), heard from the owner's menu (key 0 -> 4).

Config (/etc/shmartphone/app.json):
  "yemot_box": {"token": "<Yemot API key>", "path": "ivr2:Trash/PrivateDIDGuestRecord", "line": "033136289"}

A Technoline call can only play files stored in Technoline, so each message is downloaded from Yemot and
uploaded once into messages_folder (name ym_<uniqueId>.wav); the copy is remembered in kv and deleted
from Technoline after KEEP_DAYS.
"""
import json
import re
import threading
import time
import urllib.parse
import urllib.request
import uuid

YM = 'https://www.call2all.co.il/ym/api/'
TL = 'https://api.tlivr.com/ivrFilesApi.php'
KEEP_DAYS = 3
MAX_LIST = 60
NAME = re.compile(r'Phone-(?P<phone>[^-]*)-.*Date-(?P<y>\d{4})-(?P<m>\d\d)-(?P<d>\d\d)-(?P<H>\d\d)-(?P<M>\d\d)')
_lock = threading.Lock()
_mem = {}  # uniqueId -> {id, ivr, t}, also for copies made by another thread
_inflight = {}  # uniqueId -> Event while it is being uploaded


def box(cfg):
    b = cfg.get('yemot_box') or {}
    return b if b.get('token') and b.get('path') else None


def parse(name):
    """DID-033136289-Phone-0521234567-routing-...-Date-2026-12-06-09-40-29.wav -> phone, date, hh."""
    m = NAME.search(name or '')
    if not m:
        return {'phone': '', 'date': '', 'hh': ''}
    phone = re.sub(r'\D', '', m['phone'])
    return {'phone': phone, 'date': f"{m['y']}-{m['m']}-{m['d']}", 'hh': f"{m['H']}:{m['M']}"}


def _ym(cfg, cmd, **params):
    tok = box(cfg)['token']
    q = urllib.parse.urlencode({'token': tok, **params})
    req = urllib.request.Request(YM + cmd + '?' + q, headers={'authorization': tok, 'User-Agent': 'curl/8.5.0'})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read(40 * 1024 * 1024)


def listing(cfg):
    """[[name, uniqueId, seconds], ...] newest first."""
    r = json.loads(_ym(cfg, 'GetIVR2Dir', path=box(cfg)['path']))
    if r.get('responseStatus') != 'OK':
        raise RuntimeError('yemot: ' + str(r.get('message') or r.get('responseStatus'))[:200])
    files = [f for f in r.get('files') or [] if f.get('fileType') == 'AUDIO' and f.get('exists', True)]
    key = lambda f: (lambda p: (p['date'], p['hh'], f['name']))(parse(f['name']))
    files.sort(key=key, reverse=True)
    return [[f['name'], f.get('uniqueId') or f['name'], int(round(float(f.get('duration') or 0)))]
            for f in files[:MAX_LIST]]


def _tl(cfg, action, **params):
    data = urllib.parse.urlencode({'action': action, **params, 'apiKey': cfg['api_key']}).encode()
    req = urllib.request.Request(cfg.get('files_url', TL), data=data, headers={'User-Agent': 'curl/8.5.0'},
                                 method='POST')
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read(5 * 1024 * 1024) or b'null')


def _upload(cfg, folder, name, audio):
    b = uuid.uuid4().hex
    part = lambda n, v: f'--{b}\r\nContent-Disposition: form-data; name="{n}"\r\n\r\n{v}\r\n'.encode()
    body = (part('action', 'uploadFile') + part('apiKey', cfg['api_key']) + part('extensionId', folder) +
            f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            f'Content-Type: audio/wav\r\n\r\n'.encode() + audio + f'\r\n--{b}--\r\n'.encode())
    req = urllib.request.Request(cfg.get('files_url', TL), data=body, method='POST',
                                 headers={'Content-Type': 'multipart/form-data; boundary=' + b,
                                          'User-Agent': 'curl/8.5.0'})
    with urllib.request.urlopen(req, timeout=60) as r:
        res = json.loads(r.read(65536) or b'{}')
    if res.get('status') != 'OK' or not res.get('fileId'):
        raise RuntimeError('upload: ' + json.dumps(res, ensure_ascii=False)[:200])
    return str(res['fileId'])


def _get(con, uid):
    row = con.execute('SELECT value FROM kv WHERE key=?', ('ymbox:' + uid,)).fetchone()
    return json.loads(row[0]) if row else None


def _fetch(cfg, folder, name, uid):
    audio = _ym(cfg, 'DownloadFile', path=box(cfg)['path'].rstrip('/') + '/' + name)
    if audio[:4] != b'RIFF':
        raise RuntimeError('download: ' + audio[:200].decode('utf-8', 'replace'))
    tl_id = _upload(cfg, folder, f'ym_{uid}.wav', audio)
    f = next((f for f in _tl(cfg, 'filesList', extensionId=folder) or [] if str(f.get('id')) == tl_id), None)
    if not f:
        raise RuntimeError('uploaded file not listed')
    return {'id': tl_id, 'ivr': f.get('ivrName'), 'name': f.get('name') or f'ym_{uid}.wav', 't': int(time.time())}


def ensure(cfg, con, name, uid):
    """The Technoline playback item for one message, uploading it first if needed.
    The kv row is written on con without a commit: the caller's transaction (or prefetch) commits it."""
    folder = str(cfg.get('messages_folder') or '')
    got = _mem.get(uid) or _get(con, uid)
    if not got:
        with _lock:  # one upload per message, also when the background prefetch is on it
            ev = _inflight.get(uid)
            mine = ev is None
            if mine:
                ev = _inflight[uid] = threading.Event()
        if mine:
            try:
                got = _mem[uid] = _fetch(cfg, folder, name, uid)
            finally:
                ev.set()
                _inflight.pop(uid, None)
            con.execute('INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)', ('ymbox:' + uid, json.dumps(got)))
        else:
            ev.wait(25)
            got = _mem.get(uid)
            if not got:
                raise RuntimeError('upload failed')
    # by name in its extension, as the other recordings: Technoline plays silence for a bare fileId
    return {'fileName': got.get('name') or f'ym_{uid}.wav', 'extensionId': folder}


def prefetch(cfg, items):
    """Upload the next messages in the background, so they play at once."""
    def run():
        import store
        con = store.connect(cfg['db_path'])
        try:
            for name, uid, _ in items:
                try:
                    ensure(cfg, con, name, uid)
                    con.commit()
                except Exception:
                    con.rollback()
            cleanup(cfg, con)
        finally:
            con.close()
    if items and box(cfg):
        threading.Thread(target=run, daemon=True).start()


def cleanup(cfg, con):
    """Delete the Technoline copies older than KEEP_DAYS."""
    old = time.time() - KEEP_DAYS * 86400
    for key, value in con.execute("SELECT key, value FROM kv WHERE key LIKE 'ymbox:%'").fetchall():
        v = json.loads(value)
        if v.get('t', 0) < old:
            try:
                _tl(cfg, 'fileDelete', fileId=v['id'])
            except Exception:
                continue
            con.execute('DELETE FROM kv WHERE key=?', (key,))
            con.commit()
            _mem.pop(key[len('ymbox:'):], None)
