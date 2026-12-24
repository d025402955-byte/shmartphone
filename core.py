"""Call flow (Technoline Module API), monitor events and alert calls (Campaign API)."""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

import niqqud
import shabbat
import store

DEFAULT_TEXTS = {
    'alert_noise': 'שְׁמַרְטַפוֹן. זוהה רעש בחדר התינוק.',
    'alert_disconnected': 'שְׁמַרְטַפוֹן. הקו בחדר התינוק התנתק.',
    'alert_reconnect': '',  # not spoken: the answered call goes into the monitoring extension
    'alert_balance': 'שְׁמַרְטַפוֹן. יתרת הפיקדון נגמרה והניטור הסתיים.',
}


def text(cfg, key, **kw):
    t = cfg.get('texts', {}).get(key) or (niqqud.CORE.get(key) if cfg.get('niqqud', True) else None) \
        or DEFAULT_TEXTS[key]
    return t.format(**kw)


# ---------- monitor events ----------

ALERT_KINDS = ('noise', 'disconnected', 'balance')


def _num(v, cast=float):
    try:
        return cast(float(v))
    except (TypeError, ValueError):
        return None


def record_noise(con, sess, ev, now):
    """Keep a history row per noise event (start + end/recording)."""
    eid = str(ev['eventId'])[:64]
    con.execute('INSERT OR IGNORE INTO noise_events(subscriber_id,call_id,event_id,started,peak,created) '
                'VALUES(?,?,?,?,?,?)', (sess['subscriber_id'], sess['call_id'], eid,
                                       _num(ev.get('startedAt')) or now, _num(ev.get('level'), int), now))
    if ev.get('event') == 'noiseEnd':
        file_id = None if ev.get('fileError') else (str(ev.get('fileId') or '')[:64] or None)
        if not ev.get('fileError') and ev.get('fileName'):  # playback needs the name and the folder it was saved in
            url = str(ev.get('fileUrl') or '')
            con.execute('UPDATE noise_events SET file_name=?, folder=?, file_url=? WHERE event_id=?',
                        (str(ev['fileName'])[:120], str(ev.get('saveFolder') or '')[:20] or None,
                         url[:500] if url.startswith('https://') else None, eid))
        con.execute('UPDATE noise_events SET ended=?, noise_sec=?, peak=COALESCE(?,peak), file_id=COALESCE(?,file_id), '
                    'started=COALESCE(?,started) WHERE event_id=?',
                    (now, _num(ev.get('noiseSec')), _num(ev.get('peakLevel'), int), file_id,
                     _num(ev.get('startedAt')), eid))


def handle_event(cfg, con, ev, header_event, now=None):
    """Validate and record one noise-monitor event. Returns (http_status, message)."""
    now = now or time.time()
    kind = ev.get('event')
    if not kind or header_event != kind:
        return 400, 'event mismatch'
    if cfg.get('pbx_number') and str(ev.get('num')) != cfg['pbx_number']:
        return 403, 'wrong system'
    try:
        if abs(now - float(ev.get('time', 0))) > 900:
            return 400, 'stale'
    except (TypeError, ValueError):
        return 400, 'bad time'
    call_id = str(ev.get('callId', ''))
    sess = con.execute('SELECT * FROM sessions WHERE call_id=?', (call_id,)).fetchone()
    if not sess or sess['room_id'] != ev.get('roomId'):
        return 404, 'unknown session'
    if kind == 'monitorStart':
        con.execute("UPDATE sessions SET status='monitoring', mon_start=COALESCE(mon_start,?) WHERE call_id=?",
                    (now, call_id))
    if kind in ('noise', 'noiseEnd') and ev.get('eventId'):
        record_noise(con, sess, ev, now)
    delay = None
    if kind == 'disconnected':
        con.execute('UPDATE sessions SET ended=COALESCE(ended,?), status=? WHERE call_id=?',
                    (now, 'disconnected ' + str(ev.get('reason', '')), call_id))
        if settle(cfg, con, call_id, now) == 'empty':
            kind = 'balance'  # the deposit ran out: say so instead of 'disconnected'
        if not cfg.get('alert_on_disconnect', True) and kind == 'disconnected':
            return 200, 'ok'
    if kind not in ALERT_KINDS:
        return 200, 'ok'
    if not sess['alert_phone']:
        return 200, 'muted'  # the parent stopped alerts from this room
    key = f"{kind}:{ev.get('eventId') or call_id}"
    if con.execute('SELECT 1 FROM alerts WHERE unique_key=?', (key,)).fetchone():
        return 200, 'duplicate'
    own = con.execute('SELECT alert_gap FROM subscribers WHERE id=?', (sess['subscriber_id'],)).fetchone()
    cooldown = float((own and own[0]) or cfg.get('alert_cooldown', 120))  # the subscriber's choice, else the default
    recent = con.execute(
        "SELECT 1 FROM alerts WHERE subscriber_id=? AND kind=? AND created>? "
        "AND state IN ('pending','sending','sent','demo','unknown')",
        (sess['subscriber_id'], kind, now - cooldown)).fetchone()
    state = 'skipped' if recent else 'pending'
    data = json.loads(sess['data']) if 'data' in sess.keys() and sess['data'] else {}
    backup = data.get('ab')
    con.execute('INSERT INTO alerts(unique_key,subscriber_id,call_id,kind,alert_phone,created,state,result,not_before,'
                'payload) VALUES(?,?,?,?,?,?,?,?,?,?)',
                (key, sess['subscriber_id'], call_id, kind, sess['alert_phone'], now, state,
                 json.dumps({'note': 'cooldown'}) if recent else None, delay,
                 json.dumps({'backup': backup}) if backup else None))
    for extra in data.get('ax') or []:  # additional numbers get every alert too
        con.execute('INSERT OR IGNORE INTO alerts(unique_key,subscriber_id,call_id,kind,alert_phone,created,state,'
                    'result,not_before) VALUES(?,?,?,?,?,?,?,?,?)',
                    (f'{key}:{extra}', sess['subscriber_id'], call_id, kind, extra, now, state,
                     json.dumps({'note': 'cooldown'}) if recent else None, delay))
    return 200, 'queued' if state == 'pending' else 'cooldown'


MISSED_WAIT = 20  # seconds the PBX gets to send 'disconnected' after the call itself ended
MISSED_WINDOW = 600  # older calls are left alone: the alert would no longer help


def missed_disconnects(cfg, con, now=None):
    """The PBX reported the end of a monitored call but not the monitor's 'disconnected' event (happened on
    2026-12-20 and 21), so the parent was never told. Handle it here as if the event had come; if it still comes
    later, its alert is a duplicate and is dropped. Returns [(room_id, message)]."""
    now = now or time.time()
    rows = con.execute("SELECT call_id, room_id FROM sessions WHERE status='monitoring' AND mon_start IS NOT NULL "
                       'AND ended BETWEEN ? AND ?', (now - MISSED_WINDOW, now - MISSED_WAIT)).fetchall()
    return [(r['room_id'], handle_event(cfg, con, {
        'event': 'disconnected', 'num': cfg.get('pbx_number'), 'time': now, 'callId': r['call_id'],
        'roomId': r['room_id'], 'reason': 'no_event'}, 'disconnected', now)[1]) for r in rows]


def settle(cfg, con, call_id, now=None):
    """Charge a finished prepaid session; when the deposit is used up, queue one 'balance' alert.
    Returns 'empty' when the balance is exhausted, else ''."""
    per_minute = max(1, int((cfg.get('payments') or {}).get('per_minute_agorot', 1)))
    store.settle_session(con, call_id, per_minute, now)
    s = con.execute('SELECT * FROM sessions WHERE call_id=?', (call_id,)).fetchone()
    if not s or not s['subscriber_id'] or not s['mon_start']:
        return ''
    sub = con.execute('SELECT * FROM subscribers WHERE id=?', (s['subscriber_id'],)).fetchone()
    if not sub or sub['plan'] != 'prepaid' or store.balance(sub) >= per_minute:
        return ''
    if s['alert_phone']:
        con.execute('INSERT OR IGNORE INTO alerts(unique_key,subscriber_id,call_id,kind,alert_phone,created,state) '
                    'VALUES(?,?,?,?,?,?,?)', (f'balance:{call_id}', sub['id'], call_id, 'balance', s['alert_phone'],
                                              now or time.time(), 'pending'))
    return 'empty'


def queue_reconnect(cfg, con, sub_id, room_phone, prev_call_id, requested_by, now=None, settings=None):
    """Ask Technoline to call the room phone into the monitoring extension (it must auto-answer).
    settings: alert numbers for a new room ({ap, ax, ab}); without it the previous session's are reused.

    Returns (ok, reason)."""
    now = now or time.time()
    if not cfg.get('reconnect_extension'):
        return False, 'not_configured'
    recent = con.execute("SELECT COUNT(*) FROM alerts WHERE subscriber_id=? AND kind='reconnect' AND created>?",
                         (sub_id, now - 7200)).fetchone()[0]
    if recent >= int(cfg.get('reconnect_max_per_2h', 4)):
        return False, 'too_many'
    if cfg.get('reconnect_charge', True):  # the call costs about 1 NIS at Technoline: paid from the deposit
        sub = con.execute('SELECT * FROM subscribers WHERE id=?', (sub_id,)).fetchone()
        if not sub or store.balance(sub) < int(cfg.get('reconnect_min_agorot', 100)):
            return False, 'no_balance'
    con.execute('INSERT INTO alerts(unique_key,subscriber_id,call_id,kind,alert_phone,created,state,payload) '
                'VALUES(?,?,?,?,?,?,?,?)',
                (f'reconnect:{prev_call_id}:{int(now)}', sub_id, prev_call_id, 'reconnect', room_phone, now, 'pending',
                 json.dumps({'by': requested_by, **({'settings': settings} if settings else {})})))
    store.audit(con, 'reconnect', {'id': sub_id, 'room_phone': room_phone, 'by': requested_by})
    return True, ''


# ---------- alert calls ----------

def campaign_payload(cfg, kind, phone, override_text=None):
    payload = {
        'action': 'campaignRun', 'apiKey': cfg['api_key'], 'phones': [phone],
        'audioText': override_text or text(cfg, 'alert_' + kind) or None, 'title': 'shmartphone ' + kind,
        'callLength': int(cfg.get('call_length', 25)), 'betweenRetries': 5,
        'dialRetries': int(cfg.get('dial_retries', 1)), 'maxRing': 1, 'reasonableHours': 'no',
        'demo': 'yes' if cfg.get('demo') else 'no',
    }
    if cfg.get('call_id'):
        payload['callId'] = cfg['call_id']
    return payload


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


PING_CODES = {'noise': '1111', 'disconnected': '2222', 'balance': '3333', 'message': '4444'}
VOICE_TEXTS = {'noise': 'שְׁמַרְטַפוֹן. זוהה רעש בחדר התינוק. בשעה {code}.',
               'disconnected': 'שְׁמַרְטַפוֹן. הקו בחדר התינוק התנתק. בשעה {code}.',
               'balance': 'שְׁמַרְטַפוֹן. יתרת הפיקדון נגמרה והניטור הסתיים. בשעה {code}.'}


def send_ping(cfg, kind, phone):
    """Alert by makeCall: 'ping' rings and drops (caller ID 0510 + code tells the kind); 'voice' reads a short
    free message. The parent calls the line back to hear details. Needs the server IP approved at Technoline."""
    mode = cfg.get('alert_mode', 'ping')
    code = str((cfg.get('ping_codes') or {}).get(kind) or PING_CODES.get(kind, '9999'))
    params = {'action': 'makeCall', 'phone': phone, 'cid': code, 'apiKey': cfg['api_key']}  # 401 without it
    if cfg.get('ping_caller_id'):
        params['callerId'] = str(cfg['ping_caller_id'])
    if mode == 'voice':  # the required 4-digit code is read out: make it the time (HHMM)
        import datetime
        import zoneinfo
        params['cid'] = datetime.datetime.now(zoneinfo.ZoneInfo(cfg.get('timezone', 'Asia/Jerusalem'))).strftime('%H%M')
        params.update({'mode': 'voice',
                       'voiceText': ((cfg.get('voice_texts') or {}).get(kind) or
                                     (niqqud.VOICE.get(kind) if cfg.get('niqqud', True) else None) or
                                     VOICE_TEXTS.get(kind, ''))[:200]})
    url = cfg.get('files_url', 'https://api.tlivr.com/ivrFilesApi.php')
    req = urllib.request.Request(url, data=urllib.parse.urlencode(params).encode(),
                                 headers={'User-Agent': 'curl/8.5.0'}, method='POST')
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=15) as resp:
            result = json.loads(resp.read(65536) or b'{}')
    except urllib.error.HTTPError as e:
        return 'failed', {'note': f'makeCall HTTP {e.code}' + (' (server IP not approved)' if e.code == 403 else '')}
    if str(result.get('status', '')).upper() != 'OK' or str(result.get('errorCode')) != '0':
        return 'failed', {'errorCode': result.get('errorCode'), 'note': str(result.get('note') or '')[:300]}
    return 'sent', {'via': mode, 'callId': result.get('callId'), 'campaignId': result.get('campaignId')}


def send_alert(cfg, kind, phone, override_text=None, mode=None):
    """Deliver one alert. mode: ping / voice (free makeCall) or message (paid campaign call).
    Returns (state, result_dict). Raises on transport errors."""
    if kind == 'message':  # new voicemail (key 9): always a free ring-and-drop to the owner, never a paid call
        return ('demo', {}) if cfg.get('demo') else send_ping({**cfg, 'alert_mode': 'ping'}, kind, phone)
    mode = mode or cfg.get('alert_mode') or 'message'
    if mode == 'call' and kind in ALERT_KINDS and cfg.get('alert_extension'):
        # a call into the alert extension: the parent hears what happened, as when calling in, then the menu
        return send_campaign(cfg, kind, phone, override_text, into_menu=True)
    if kind in PING_CODES and mode in ('ping', 'voice') and not cfg.get('demo'):
        state, result = send_ping({**cfg, 'alert_mode': mode}, kind, phone)
        if state == 'sent':
            return state, result
        fallback = send_campaign(cfg, kind, phone, override_text)  # never lose an alert
        return fallback[0], {**fallback[1], 'ping_failed': result}
    return send_campaign(cfg, kind, phone, override_text)


def send_campaign(cfg, kind, phone, override_text=None, into_menu=False):
    """Call the Campaign API. Returns (state, result_dict). Raises on transport errors."""
    url = cfg.get('campaign_url', 'https://api.tlivr.com/campaignApi.php')
    payload = campaign_payload(cfg, kind, phone, override_text)
    if kind == 'verify':
        payload['demo'] = 'no'  # a verification code must always really be delivered
        if cfg.get('alert_extension') and cfg.get('verify_by_key', True):  # answered there: 'press 1 to confirm'
            payload.pop('audioText', None)
            payload.update({'messagesType': 'extensionActivation', 'extensionActivation': str(cfg['alert_extension'])})
    if (kind == 'disconnected' or into_menu) and cfg.get('alert_extension'):
        # interactive alert: the answered call goes into the 'alert' extension, which offers to reconnect
        payload.pop('audioText', None)
        payload.update({'messagesType': 'extensionActivation', 'extensionActivation': str(cfg['alert_extension'])})
    if kind == 'reconnect':  # call the room phone back into the activate extension
        payload.pop('audioText', None)
        payload.update({'messagesType': 'extensionActivation',
                        'extensionActivation': str(cfg['reconnect_extension']),
                        'callLength': int(cfg.get('reconnect_ring_seconds', 30))})
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={'Content-Type': 'application/json',
                                          'User-Agent': 'curl/8.5.0'}, method='POST')
    with urllib.request.build_opener(_NoRedirect()).open(req, timeout=15) as resp:
        result = json.loads(resp.read(65536))
    if str(result.get('status', '')).upper() != 'OK' or str(result.get('errorCode')) != '0':
        return 'failed', {'errorCode': result.get('errorCode'),
                          'note': str(result.get('note') or result.get('messige') or '')[:300]}
    keep = {k: result.get(k) for k in ('campaignId', 'phones', 'billing', 'accountSum')}
    return ('demo' if cfg.get('demo') and kind != 'verify' else 'sent'), keep


def process_one(cfg, db_path, sender=send_alert, log=print):
    con = store.connect(db_path)
    try:
        con.execute('BEGIN IMMEDIATE')
        held = shabbat.HELD_KINDS if shabbat.quiet(cfg) else ()  # on Shabbat these wait; room alerts go out
        row = con.execute("SELECT * FROM alerts WHERE state='pending' AND (not_before IS NULL OR not_before<=?) "
                          f"AND kind NOT IN ({','.join('?' * len(held))}) ORDER BY id LIMIT 1",
                          (time.time(), *held)).fetchone()
        if not row:
            con.rollback()
            return False
        con.execute("UPDATE alerts SET state='sending' WHERE id=?", (row['id'],))
        con.commit()
    finally:
        con.close()
    if not row['alert_phone']:
        state, result = 'failed', {'note': 'no alert phone'}
    else:
        payload = json.loads(row['payload']) if row['payload'] else {}
        mode = alert_mode_for(cfg, db_path, row['subscriber_id'])
        ring = ring_for(db_path, row['subscriber_id']) if row['kind'] in ALERT_KINDS else None
        cfg = {**cfg, 'call_length': ring} if ring else cfg  # the subscriber's own ring length for this alert
        try:
            if payload.get('text') and row['kind'] != 'reconnect':
                state, result = sender(cfg, row['kind'], row['alert_phone'], payload['text'])
            elif mode:
                state, result = sender(cfg, row['kind'], row['alert_phone'], mode=mode)
            else:
                state, result = sender(cfg, row['kind'], row['alert_phone'])
        except Exception as e:  # the provider may have accepted it; never retry blindly
            log('SEND_ERROR', repr(e), flush=True)
            state, result = 'unknown', {'note': 'Delivery uncertain: ' + repr(e)[:200]}
    log('ALERT', row['id'], row['kind'], state,
        json.dumps(result, ensure_ascii=False) if row['kind'] != 'verify' else '', flush=True)
    con = store.connect(db_path)
    with con:
        con.execute('UPDATE alerts SET state=?, result=? WHERE id=?',
                    (state, json.dumps(result, ensure_ascii=False), row['id']))
        backup = (json.loads(row['payload']) if row['payload'] else {}).get('backup')
        if state == 'failed' and backup and row['kind'] in PING_CODES:  # did not reach the main number
            con.execute('INSERT OR IGNORE INTO alerts(unique_key,subscriber_id,call_id,kind,alert_phone,created,state) '
                        'VALUES(?,?,?,?,?,?,?)', (f"{row['unique_key']}:backup", row['subscriber_id'], row['call_id'],
                                                  row['kind'], backup, time.time(), 'pending'))
        if state == 'sent' and ((mode == 'message' and row['kind'] in PING_CODES) or
                                (row['kind'] == 'reconnect' and cfg.get('reconnect_charge', True))):
            store.charge_alert(con, row['subscriber_id'], result.get('billing'), row['id'])
    con.close()
    return True


def ring_for(db_path, sid):
    """Seconds this subscriber wants an alert call to ring (account menu, key 9), or None for the default."""
    if not sid:
        return None
    con = store.connect(db_path)
    try:
        row = con.execute('SELECT ring_seconds FROM subscribers WHERE id=?', (sid,)).fetchone()
    finally:
        con.close()
    return max(6, min(30, int(row[0]))) if row and row[0] else None


def alert_mode_for(cfg, db_path, sid):
    """ping / voice / message for this subscriber. Paid messages need a positive deposit balance."""
    if not sid:
        return None
    con = store.connect(db_path)
    try:
        sub = con.execute('SELECT * FROM subscribers WHERE id=?', (sid,)).fetchone()
    finally:
        con.close()
    if not sub:
        return None
    mode = sub['alert_mode'] or cfg.get('alert_mode') or 'message'
    if mode == 'message' and sub['alert_mode'] == 'message' and store.balance(sub) <= 0:
        return cfg.get('free_alert_mode', 'ping') if cfg.get('alert_mode') in ('ping', 'voice') else 'message'
    return mode


# ---------- customer-service messages -> email ----------

# Loudness of a recording on Technoline's noise scale (0-100). Fitted on 150 noise recordings against the level
# Technoline reported for each: level ~= 1.66 * (loudest 50 ms, dB below full scale) + 101.7, mean error 1.7 points.
# Checked on levels 46-94 only (quieter noises are never recorded by the monitor).
LEVEL_A, LEVEL_B, LEVEL_WINDOW = 1.66, 101.7, 0.05


def measure_level(audio, rate=8000):
    """Technoline-scale level of the loudest moment in an audio file, or None. Needs ffmpeg on the server."""
    import array
    import math
    import subprocess
    pcm = subprocess.run(['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-ac', '1', '-ar', str(rate), '-f', 's16le',
                          'pipe:1'], input=audio, capture_output=True, timeout=60).stdout
    samples = array.array('h', pcm[:len(pcm) // 2 * 2])
    n = int(rate * LEVEL_WINDOW)
    loudest = 0.0
    for i in range(0, len(samples) - n + 1, n):
        w = samples[i:i + n]
        loudest = max(loudest, math.sqrt(sum(x * x for x in w) / n))
    if not loudest:
        return None
    return max(0, min(100, round(LEVEL_A * 20 * math.log10(loudest / 32768) + LEVEL_B)))


def fetch_recording(cfg, file_id):
    url = cfg.get('files_url', 'https://api.tlivr.com/ivrFilesApi.php')
    data = urllib.parse.urlencode({'action': 'fileDownload', 'audio': file_id, 'apiKey': cfg['api_key']}).encode()
    req = urllib.request.Request(url, data=data, headers={'User-Agent': 'curl/8.5.0'}, method='POST')
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=60) as resp:
            body = resp.read(30 * 1024 * 1024)
            ctype = resp.headers.get('Content-Type', '')
    except urllib.error.HTTPError as e:
        # Since Dec 2026 Technoline answers with a redirect to a signed storage link (https, valid an hour).
        # Follow it with a plain GET: the API key is not sent on.
        loc = e.headers.get('Location', '') if e.code in (301, 302, 303, 307, 308) else ''
        if not loc.startswith('https://'):
            raise
        req = urllib.request.Request(loc, headers={'User-Agent': 'curl/8.5.0'})
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=60) as resp:
            body = resp.read(30 * 1024 * 1024)
            ctype = resp.headers.get('Content-Type', '')
    if 'json' in ctype or body[:1] == b'{':
        raise RuntimeError('download failed: ' + body[:200].decode('utf-8', 'replace'))
    return body


def files_api(cfg, action, **params):
    url = cfg.get('files_url', 'https://api.tlivr.com/ivrFilesApi.php')
    data = urllib.parse.urlencode({'action': action, **params, 'apiKey': cfg['api_key']}).encode()
    req = urllib.request.Request(url, data=data, headers={'User-Agent': 'curl/8.5.0'}, method='POST')
    with urllib.request.build_opener(_NoRedirect()).open(req, timeout=60) as resp:
        return json.loads(resp.read(5 * 1024 * 1024) or b'null')


def copy_message_file(cfg, msg_row, api=files_api):
    """Put a copy of the recording in another extension (e.g. Technoline's voicemail box 9).
    Returns the new state note, or '' when there is nothing to copy."""
    target, folder = cfg.get('messages_copy_folder'), cfg.get('messages_folder')
    if not target or not folder or not msg_row['file_id']:
        return ''
    files = api(cfg, 'filesList', extensionId=str(folder))
    ids = [str(f['id']) for f in files or [] if f.get('ivrName') == msg_row['file_id']
           or (msg_row['file_name'] and f.get('name') == msg_row['file_name'])]
    if not ids:
        return 'copy: file not found'
    r = api(cfg, 'fileCopy', fileId=ids[0], target=str(target))
    return '' if (r or {}).get('status') == 'OK' else 'copy: ' + json.dumps(r, ensure_ascii=False)[:150]


def delete_message_files(cfg, msg_row, api=files_api):
    """Delete a message's recording from Technoline: the file in messages_folder and its copy in
    messages_copy_folder (the copy keeps the file name). Returns how many files were deleted.
    Raises RuntimeError when a file is still listed after the delete."""
    def stem(n):
        return str(n or '').rsplit('.', 1)[0]
    fid, fname = msg_row['file_id'], stem(msg_row['file_name'])
    deleted = 0
    for folder, by_ivr in ((cfg.get('messages_folder'), True), (cfg.get('messages_copy_folder'), False)):
        if not folder:
            continue
        match = lambda f: (by_ivr and fid and f.get('ivrName') == fid) or (fname and stem(f.get('name')) == fname)
        ids = [str(f['id']) for f in api(cfg, 'filesList', extensionId=str(folder)) or [] if match(f)]
        if not ids:
            continue
        for i in ids:
            api(cfg, 'fileDelete', fileId=i)
        left = [f for f in api(cfg, 'filesList', extensionId=str(folder)) or [] if str(f.get('id')) in ids]
        if left:
            raise RuntimeError(f'Technoline did not delete {len(left)} file(s) in extension {folder}')
        deleted += len(ids)
    return deleted


def _runpod(t, method, path, body=None):
    req = urllib.request.Request(f"https://api.runpod.ai/v2/{t['endpoint_id']}/{path}",
                                 data=json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={'Authorization': 'Bearer ' + t['api_key'], 'Content-Type': 'application/json',
                                          'User-Agent': 'curl/8.5.0'})
    with urllib.request.build_opener(_NoRedirect()).open(req, timeout=60) as resp:
        return json.loads(resp.read(5 * 1024 * 1024) or b'{}')


def transcript_text(output):
    """Join the segment texts of an ivrit.ai RunPod job output (nested lists of progress/segments events)."""
    parts = []

    def walk(x):
        if isinstance(x, list):
            for v in x:
                walk(v)
        elif isinstance(x, dict):
            if x.get('type') == 'segments':
                parts.extend((s.get('text') or '').strip() for s in x.get('data') or [])
            else:
                for v in x.values():
                    walk(v)
    walk(output)
    return ' '.join(p for p in parts if p)


def transcribe(cfg, audio, api=_runpod, sleep=time.sleep, clock=time.time):
    """Hebrew speech-to-text of a message on the ivrit.ai RunPod endpoint (cfg['transcribe']).
    Returns the text, '' when it is off or there is no audio. Raises on failure or after the time limit
    (the job is cancelled then, so it stops costing)."""
    t = cfg.get('transcribe') or {}
    if not audio or not t.get('api_key') or not t.get('endpoint_id'):
        return ''
    import base64
    job = api(t, 'POST', 'run', {'input': {
        'engine': 'faster-whisper', 'model': t.get('model') or 'ivrit-ai/whisper-large-v3-turbo-ct2', 'streaming': False,
        'transcribe_args': {'blob': base64.b64encode(audio).decode(), 'language': 'he'}}})
    deadline = clock() + int(t.get('timeout', 240))
    while True:
        status = job.get('status')
        if status == 'COMPLETED':
            return transcript_text(job.get('output'))
        if status in ('FAILED', 'CANCELLED', 'TIMED_OUT'):
            raise RuntimeError(f"transcribe {status}: {str(job.get('error') or '')[:150]}")
        if clock() >= deadline:
            try:
                api(t, 'POST', 'cancel/' + job['id'])
            except Exception:
                pass
            raise RuntimeError('transcribe: time limit')
        sleep(3)
        job = {**api(t, 'GET', 'status/' + job['id']), 'id': job['id']}


def send_email(cfg, msg_row, audio, transcript=''):
    from email.message import EmailMessage
    s = cfg['smtp']
    m = EmailMessage()
    m['Subject'] = f"שמרטפון: הודעה חדשה מ-{msg_row['phone']}"
    m['From'] = s.get('from') or s['user']
    m['To'] = s['to']
    sub = msg_row['subscriber_id']
    m.set_content(f"הודעה קולית לשירות הלקוחות\nמטלפון: {msg_row['phone']}\n"
                  f"מנוי: {('#' + str(sub)) if sub else 'לא רשום'}\n"
                  f"אורך: {int(msg_row['duration'] or 0)} שניות\n"
                  f"זמן: {time.strftime('%d/%m/%Y %H:%M', time.localtime(msg_row['created']))}\n"
                  + (f"\nתמלול (אוטומטי, ייתכנו טעויות):\n{transcript}\n" if transcript else '')
                  + ('' if audio else "\nאין הקלטה: המתקשר ניתק לפני שסיים את ההקלטה בסולמית, "
                                      "וטכנוליין לא שומרים הקלטה שלא הסתיימה.\n"))
    if audio:
        m.add_attachment(audio, maintype='audio', subtype='mpeg', filename=f"message-{msg_row['id']}.mp3")
    _smtp_send(s, m)


def send_text_email(cfg, subject, body):
    from email.message import EmailMessage
    s = cfg['smtp']
    m = EmailMessage()
    m['Subject'] = subject
    m['From'] = s.get('from') or s['user']
    m['To'] = s.get('report_to') or s['to']
    m.set_content(body)
    _smtp_send(s, m)


def _smtp_send(s, m):
    import smtplib
    port = int(s.get('port', 587))
    if port == 465:
        srv = smtplib.SMTP_SSL(s['host'], port, timeout=30)
    else:
        srv = smtplib.SMTP(s['host'], port, timeout=30)
        srv.starttls()
    with srv:
        srv.login(s['user'], s['password'])
        srv.send_message(m)


def find_message_file(cfg, file_name, api=files_api, sleep=time.sleep, tries=6):
    """The file id (ivrName) of a recording saved under file_name in messages_folder, or None.
    A caller who hung up before '#' (hangupSave) sends no file id; the file can take a few seconds to show up."""
    folder = cfg.get('messages_folder')
    if not folder or not file_name:
        return None
    for i in range(tries):
        files = api(cfg, 'filesList', extensionId=str(folder)) or []
        for f in files:
            if f.get('ivrName') and (f.get('name') == file_name or str(f.get('name', '')).rsplit('.', 1)[0] == file_name):
                return str(f['ivrName'])
        if i < tries - 1:
            sleep(5)
    return None


def process_message(cfg, db_path, fetch=fetch_recording, mail=send_email, log=print, copy=copy_message_file,
                    stt=transcribe, find=find_message_file):
    if not cfg.get('smtp'):
        return False
    con = store.connect(db_path)
    try:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute("SELECT * FROM messages WHERE state='pending' ORDER BY id LIMIT 1").fetchone()
        if not row:
            con.rollback()
            return False
        con.execute("UPDATE messages SET state='sending' WHERE id=?", (row['id'],))
        con.commit()
    finally:
        con.close()
    if not row['file_id'] and row['file_name']:  # hung up before '#': look the saved file up by its name
        try:
            fid = find(cfg, row['file_name'])
        except Exception as e:
            fid = None
            log('MESSAGE_FIND_ERROR', row['id'], repr(e)[:150], flush=True)
        if fid:
            row = {**dict(row), 'file_id': fid}
            con = store.connect(db_path)
            with con:
                con.execute('UPDATE messages SET file_id=? WHERE id=?', (fid, row['id']))
            con.close()
    try:
        audio = fetch(cfg, row['file_id']) if row['file_id'] else b''
        try:  # a transcript is a bonus: the email goes out without it rather than wait or fail
            text, note = stt(cfg, audio), ''
        except Exception as e:
            text, note = '', 'stt: ' + repr(e)[:150]
        mail(cfg, row, audio, text)
        state, result = 'emailed', note
    except Exception as e:
        state, result = 'failed', repr(e)[:300]
    try:
        result = (result + ' ' + copy(cfg, row)).strip()
    except Exception as e:
        result = (result + ' copy: ' + repr(e)[:150]).strip()
    log('MESSAGE', row['id'], state, result, flush=True)
    con = store.connect(db_path)
    with con:
        con.execute('UPDATE messages SET state=?, result=? WHERE id=?', (state, result, row['id']))
    con.close()
    return True
