"""Subscriber and event storage (SQLite, stdlib only)."""
import calendar
import datetime
import json
import re
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS subscribers(
  id INTEGER PRIMARY KEY,
  legacy_id TEXT,
  name TEXT NOT NULL DEFAULT '',
  main_phone TEXT NOT NULL UNIQUE,
  plan TEXT NOT NULL DEFAULT 'monthly',
  status TEXT NOT NULL DEFAULT 'active',
  amount REAL,
  expires TEXT,
  next_charge TEXT,
  alert_phone TEXT,
  notes TEXT NOT NULL DEFAULT '',
  created REAL NOT NULL,
  updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS phones(
  id INTEGER PRIMARY KEY,
  subscriber_id INTEGER NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
  phone TEXT NOT NULL UNIQUE,
  label TEXT NOT NULL DEFAULT '',
  created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions(
  call_id TEXT PRIMARY KEY,
  subscriber_id INTEGER,
  phone TEXT,
  room_id TEXT,
  alert_phone TEXT,
  tries INTEGER NOT NULL DEFAULT 0,
  started REAL,
  ended REAL,
  status TEXT
);
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY,
  unique_key TEXT UNIQUE,
  subscriber_id INTEGER,
  call_id TEXT,
  kind TEXT,
  alert_phone TEXT,
  created REAL,
  state TEXT NOT NULL,
  result TEXT
);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY,
  ts REAL,
  action TEXT,
  details TEXT
);
CREATE TABLE IF NOT EXISTS alert_phones(
  id INTEGER PRIMARY KEY,
  subscriber_id INTEGER NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
  phone TEXT NOT NULL,
  verified REAL NOT NULL,
  method TEXT NOT NULL DEFAULT '',
  UNIQUE(subscriber_id, phone)
);
CREATE TABLE IF NOT EXISTS verifications(
  id INTEGER PRIMARY KEY,
  subscriber_id INTEGER NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
  phone TEXT NOT NULL,
  code TEXT NOT NULL,
  created REAL NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  done REAL
);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY,
  subscriber_id INTEGER,
  phone TEXT,
  call_id TEXT,
  file_id TEXT,
  file_name TEXT,
  duration REAL,
  created REAL NOT NULL,
  state TEXT NOT NULL,
  result TEXT
);
CREATE TABLE IF NOT EXISTS noise_events(
  id INTEGER PRIMARY KEY,
  subscriber_id INTEGER NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
  call_id TEXT,
  event_id TEXT UNIQUE,
  started REAL,
  ended REAL,
  noise_sec REAL,
  peak INTEGER,
  file_id TEXT,
  created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS noise_sub ON noise_events(subscriber_id, started);
CREATE TABLE IF NOT EXISTS payments(
  id INTEGER PRIMARY KEY,
  subscriber_id INTEGER REFERENCES subscribers(id) ON DELETE SET NULL,
  source TEXT NOT NULL,
  plan TEXT,
  amount REAL,
  confirm TEXT,
  transaction_id TEXT UNIQUE,
  keva_id TEXT,
  paid_until TEXT,
  created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS payments_confirm ON payments(confirm);
-- who recommended the service to a subscriber (referral.py); granted = the referrer got the gift
CREATE TABLE IF NOT EXISTS referrals(
  id INTEGER PRIMARY KEY,
  subscriber_id INTEGER NOT NULL UNIQUE REFERENCES subscribers(id) ON DELETE CASCADE,
  referrer_id INTEGER NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
  source TEXT NOT NULL,
  created REAL NOT NULL,
  granted REAL,
  gift TEXT,
  notified REAL
);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS alerts_state ON alerts(state);
CREATE INDEX IF NOT EXISTS subs_legacy ON subscribers(legacy_id);
CREATE INDEX IF NOT EXISTS alert_phones_phone ON alert_phones(phone);
CREATE INDEX IF NOT EXISTS messages_state ON messages(state);
"""

MIGRATIONS = {
    'sessions': [('step', 'TEXT'), ('mode', 'TEXT'), ('data', 'TEXT'), ('mon_start', 'REAL'), ('charged', 'INTEGER')],
    'alerts': [('payload', 'TEXT'), ('not_before', 'REAL'), ('heard', 'REAL'), ('charged', 'INTEGER')],
    'noise_events': [('file_name', 'TEXT'), ('folder', 'TEXT'), ('file_url', 'TEXT')],
    # pending: 1 = opened before Nedarim showed the charge, 2 = never shown and undone; undo: the state to restore
    'payments': [('pending', 'INTEGER'), ('undo', 'TEXT')],
    # handling: what was done with the message, written by hand in the admin page (free text)
    'messages': [('handling', 'TEXT')],
    'subscribers': [('billing', 'TEXT'), ('keva_id', 'TEXT'), ('balance', 'INTEGER'), ('alert_mode', 'TEXT'),
                    ('alert_extra', 'TEXT'), ('alert_backup', 'TEXT'), ('trial_renewed', 'REAL'),
                    ('keva_frozen', 'REAL'), ('card_last', 'TEXT'), ('renew_off', 'REAL'),
                    ('keva_named', 'TEXT'), ('noise_threshold', 'INTEGER'), ('alert_gap', 'INTEGER'),
                    ('noise_seconds', 'REAL'), ('ring_seconds', 'INTEGER')],
}


PLANS = {'monthly': 'חודשי', 'annual': 'שנתי', 'prepaid': 'פיקדון', 'free': 'חינם', 'trial': 'ניסיון'}
STATUSES = {'active': 'פעיל', 'trial': 'תקופת ניסיון', 'disabled': 'מושבת', 'cancelled': 'מבוטל'}


def connect(path):
    con = sqlite3.connect(path, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys=ON')
    con.execute('PRAGMA busy_timeout=15000')
    return con


def init(path):
    con = connect(path)
    con.execute('PRAGMA journal_mode=WAL')
    con.executescript(SCHEMA)
    for table, cols in MIGRATIONS.items():
        have = {r[1] for r in con.execute(f'PRAGMA table_info({table})')}
        for name, typ in cols:
            if name not in have:
                con.execute(f'ALTER TABLE {table} ADD COLUMN {name} {typ}')
    con.commit()
    con.close()


# ---------- verified alert phones ----------

def verified_phones(con, sid):
    return [r['phone'] for r in con.execute(
        'SELECT phone FROM alert_phones WHERE subscriber_id=? ORDER BY verified DESC', (sid,))]


def add_verified(con, sid, phone, method):
    con.execute('INSERT INTO alert_phones(subscriber_id,phone,verified,method) VALUES(?,?,?,?) '
                'ON CONFLICT(subscriber_id,phone) DO UPDATE SET verified=excluded.verified, method=excluded.method',
                (sid, phone, time.time(), method))
    audit(con, 'verify_phone', {'id': sid, 'phone': phone, 'method': method})


def remove_verified(con, sid, phone):
    con.execute('DELETE FROM alert_phones WHERE subscriber_id=? AND phone=?', (sid, phone))
    audit(con, 'unverify_phone', {'id': sid, 'phone': phone})


# ---------- phones and dates ----------

def norm_phone(value):
    """Normalize an Israeli phone number to local digits (05xxxxxxxx / 0xxxxxxxx)."""
    s = str(value or '').strip()
    if re.fullmatch(r'\d+\.0+', s):  # Excel numeric cell like 533157319.0
        s = s.split('.')[0]
    d = ''.join(c for c in s if c.isdigit())
    if d.startswith('972'):
        d = '0' + d[3:]
    if d and not d.startswith('0') and len(d) in (8, 9):
        d = '0' + d  # leading zero lost in a spreadsheet
    return d


def valid_phone(d):
    return bool(d) and d.startswith('0') and len(d) in (9, 10)


def today(tz=None):
    return datetime.datetime.now(tz).date()


def add_months(d, n):
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


def parse_date(value):
    """Accept YYYY-MM-DD[ hh:mm:ss], DD/MM/YYYY, or an Excel serial number."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if 20000 < float(value) < 80000:
            return (datetime.date(1899, 12, 30) + datetime.timedelta(days=int(float(value)))).isoformat()
        return None
    s = str(value).strip()
    if not s:
        return None
    if re.fullmatch(r'\d{5}(\.\d+)?', s):
        return parse_date(float(s))
    m = re.match(r'(\d{4})-(\d{1,2})-(\d{1,2})', s)
    if m:
        y, mo, dd = map(int, m.groups())
    else:
        m = re.match(r'(\d{1,2})[/.](\d{1,2})[/.](\d{4})', s)
        if not m:
            return None
        dd, mo, y = map(int, m.groups())
    try:
        return datetime.date(y, mo, dd).isoformat()
    except ValueError:
        return None


# ---------- subscribers ----------

def audit(con, action, details):
    con.execute('INSERT INTO audit(ts,action,details) VALUES(?,?,?)',
                (time.time(), action, json.dumps(details, ensure_ascii=False)))


def find_by_phone(con, phone):
    """Return the subscriber row that owns this phone (main or extra), or None."""
    phone = norm_phone(phone)
    if not phone:
        return None
    row = con.execute('SELECT * FROM subscribers WHERE main_phone=?', (phone,)).fetchone()
    if row:
        return row
    return con.execute('SELECT s.* FROM subscribers s JOIN phones p ON p.subscriber_id=s.id '
                       'WHERE p.phone=?', (phone,)).fetchone()


def phone_owner(con, phone):
    """Subscriber id already using this phone anywhere, or None."""
    row = find_by_phone(con, phone)
    return row['id'] if row else None


def authorization(sub, day):
    """(allowed, reason). Active = allowed; trial = allowed until expiry; disabled = not."""
    if sub is None:
        return False, 'unknown'
    status, exp = sub['status'], sub['expires']
    if status in ('disabled', 'cancelled'):
        return False, 'disabled'
    if status == 'trial':
        if exp and exp >= day.isoformat():
            return True, ''
        return False, 'trial_expired'
    if status == 'active' and sub['plan'] == 'prepaid':
        return balance(sub) > 0, 'no_balance'
    if status == 'active':
        if sub['plan'] == 'free' or not exp:
            return True, ''
        # nothing renews by itself (no standing orders): blocked the day after the paid-until date, until paid
        return (exp >= day.isoformat()), 'expired'
    return False, 'unknown'


# the subscriber's own monitoring settings (account menu, key 9); None = the system default
SENSITIVITY = {'1': (40, 'גבוהה מאוד'), '2': (47, 'גבוהה'), '3': (55, 'רגילה'), '4': (65, 'נמוכה')}
ALERT_GAPS = {'1': (60, 'דקה'), '2': (120, 'שתי דקות'), '3': (300, 'חמש דקות'), '4': (600, 'עשר דקות')}


RING_LENGTHS = {'1': 10, '2': 15, '3': 20, '4': 25, '5': 30}  # seconds an alert call rings (Technoline: 6-30)
NOISE_SECONDS = {'1': 1, '2': 2, '3': 3, '4': 5, '5': 10}  # how long a noise must last to alert (Technoline minDuration)


def sensitivity_name(threshold):
    for value, name in SENSITIVITY.values():
        if value == threshold:
            return name
    return f'סף {threshold}'


def gap_name(seconds):
    for value, name in ALERT_GAPS.values():
        if value == seconds:
            return name
    return f'{seconds // 60} דקות'


def seconds_name(seconds):
    s = float(seconds)
    if s == 1:
        return 'שנייה אחת'
    if s == 2:
        return 'שתי שניות'
    return f'{s:g} שניות'


def set_monitor_settings(con, sid, by, threshold=None, gap=None, seconds=None, ring=None):
    if ring is not None:
        con.execute('UPDATE subscribers SET ring_seconds=? WHERE id=?', (int(ring), sid))
    if seconds is not None:
        con.execute('UPDATE subscribers SET noise_seconds=? WHERE id=?', (float(seconds), sid))
    if threshold is not None:
        con.execute('UPDATE subscribers SET noise_threshold=? WHERE id=?', (int(threshold), sid))
    if gap is not None:
        con.execute('UPDATE subscribers SET alert_gap=? WHERE id=?', (int(gap), sid))
    audit(con, 'monitor_settings', {'id': sid, 'threshold': threshold, 'gap': gap, 'seconds': seconds, 'ring': ring,
                                    'by': by})


def set_renew(con, sid, on, by):
    """Automatic renewal on / off (off = the subscription is cancelled: it runs to its paid-until date, no charge)."""
    con.execute('UPDATE subscribers SET renew_off=?, updated=? WHERE id=?', (None if on else time.time(), time.time(), sid))
    audit(con, 'renew_on' if on else 'renew_off', {'id': sid, 'by': by})


def set_keva(con, sid, keva_id):
    """Remember the subscriber's standing order; a new one is not frozen yet (the next sync freezes it)."""
    keva_id = str(keva_id).lstrip('-')  # a charge joined to the order shows its id with a minus
    con.execute("UPDATE subscribers SET keva_frozen=NULL, card_last=NULL WHERE id=? AND COALESCE(keva_id,'')!=?",
                (sid, keva_id))
    con.execute('UPDATE subscribers SET keva_id=? WHERE id=?', (keva_id, sid))


def record_payment(con, sid, *, source, months, amount, confirm=None, transaction_id=None, keva_id=None,
                   day=None):
    """Extend a subscription after a successful charge. Idempotent per transaction / confirmation."""
    day = day or datetime.date.today()
    if transaction_id and con.execute('SELECT 1 FROM payments WHERE transaction_id=?', (transaction_id,)).fetchone():
        return None
    if confirm:
        row = con.execute('SELECT * FROM payments WHERE confirm=? AND subscriber_id=?', (confirm, sid)).fetchone()
        if row:  # the same charge seen twice (phone result + Nedarim sync)
            con.execute('UPDATE payments SET transaction_id=COALESCE(transaction_id,?), keva_id=COALESCE(keva_id,?) '
                        'WHERE id=?', (transaction_id, keva_id, row['id']))
            if keva_id:
                set_keva(con, sid, keva_id)
            return None
    if source == 'nedarim':
        # The phone result sometimes comes without CONFIRM_payment (seen with standing orders): the Nedarim
        # charge is then matched to that phone payment by subscriber, amount and date, never extended twice.
        day_ts = time.mktime(day.timetuple())
        # Since 11/2026 the card module may instead return the standing-order id as CONFIRM_payment: a match too.
        row = _phone_match(con, sid, amount, keva_id, False, day_ts - 2 * 86400, day_ts + 3 * 86400)
        if row:
            con.execute('UPDATE payments SET confirm=?, transaction_id=?, keva_id=COALESCE(keva_id,?) WHERE id=?',
                        (confirm, transaction_id, keva_id, row['id']))
            if keva_id:
                set_keva(con, sid, keva_id)
            audit(con, 'payment_linked', {'id': sid, 'payment': row['id'], 'transaction': transaction_id})
            if row['pending'] == 1:  # opened before the charge was seen: now it is confirmed
                con.execute('UPDATE payments SET pending=0 WHERE id=?', (row['id'],))
            return None
    new = extend(con, sid, months, day)
    plan = 'annual' if months >= 12 else 'monthly'
    con.execute('UPDATE subscribers SET billing=?, amount=? WHERE id=?', ('nedarim', amount, sid))
    if keva_id:
        set_keva(con, sid, keva_id)
    con.execute('INSERT INTO payments(subscriber_id,source,plan,amount,confirm,transaction_id,keva_id,paid_until,created) '
                'VALUES(?,?,?,?,?,?,?,?,?)',
                (sid, source, plan, amount, confirm, transaction_id, keva_id, new.isoformat(), time.time()))
    return new


# ---------- prepaid deposit (balance in agorot) ----------

def balance(sub):
    return int(sub['balance'] or 0) if 'balance' in sub.keys() else 0


def _phone_match(con, sid, amount, keva_id, deposit, start, end):
    """The phone payment a Nedarim charge belongs to: same subscriber and amount, not yet linked, and its
    CONFIRM_payment empty or equal to the charge's standing-order id (the card module returns either)."""
    keva = str(keva_id or '').strip().lstrip('-') or '-'
    return con.execute("SELECT * FROM payments WHERE subscriber_id=? AND source='phone' AND "
                       + ("plan='deposit'" if deposit else "plan!='deposit'") +
                       " AND COALESCE(pending,0)!=2 AND transaction_id IS NULL "
                       "AND (COALESCE(confirm,'')='' OR TRIM(confirm)=?) AND ABS(amount-?)<0.01 "
                       "AND created BETWEEN ? AND ? ORDER BY id LIMIT 1", (sid, keva, amount, start, end)).fetchone()


def add_credit(con, sid, agorot, *, source, amount, confirm=None, transaction_id=None, note='', keva_id=None):
    """Add to a subscriber's deposit and switch them to the prepaid plan.

    Idempotent per transaction / confirmation (phone result + Nedarim sync). Returns the new balance or None."""
    agorot = int(agorot)
    if transaction_id and con.execute('SELECT 1 FROM payments WHERE transaction_id=?', (transaction_id,)).fetchone():
        return None
    if confirm:
        row = con.execute('SELECT * FROM payments WHERE confirm=? AND subscriber_id=?', (confirm, sid)).fetchone()
        if row:
            con.execute('UPDATE payments SET transaction_id=COALESCE(transaction_id,?) WHERE id=?',
                        (transaction_id, row['id']))
            return None
    if source == 'nedarim':
        # The phone result may come without CONFIRM_payment (a one-payment standing order does that): the
        # Nedarim charge is then this phone deposit, matched by subscriber, amount and time, never credited twice.
        now = time.time()
        row = _phone_match(con, sid, amount, keva_id, True, now - 3 * 86400, now + 3600)
        if row:
            con.execute('UPDATE payments SET confirm=?, transaction_id=? WHERE id=?',
                        (confirm, transaction_id, row['id']))
            audit(con, 'payment_linked', {'id': sid, 'payment': row['id'], 'transaction': transaction_id})
            if row['pending'] == 1:  # credited before the charge was seen: now it is confirmed
                con.execute('UPDATE payments SET pending=0 WHERE id=?', (row['id'],))
            return None
    con.execute('INSERT INTO payments(subscriber_id,source,plan,amount,confirm,transaction_id,created) '
                'VALUES(?,?,?,?,?,?,?)', (sid, source, 'deposit', amount, confirm, transaction_id, time.time()))
    new = _credit(con, sid, agorot, source)
    audit(con, 'deposit', {'id': sid, 'agorot': agorot, 'source': source, 'balance': new, 'note': note})
    return new


def _credit(con, sid, agorot, source):
    sub = con.execute('SELECT * FROM subscribers WHERE id=?', (sid,)).fetchone()
    keep_plan = sub['plan'] in ('monthly', 'annual', 'free') and authorization(sub, datetime.date.today())[0]
    if keep_plan:  # an active subscription keeps its plan; the deposit pays for extras (reconnect calls)
        con.execute('UPDATE subscribers SET balance=COALESCE(balance,0)+?, updated=? WHERE id=?',
                    (agorot, time.time(), sid))
    else:
        con.execute("UPDATE subscribers SET balance=COALESCE(balance,0)+?, plan='prepaid', status='active', "
                    "billing=COALESCE(billing,?), updated=? WHERE id=?",
                    (agorot, 'nedarim' if source != 'admin' else 'admin', time.time(), sid))
    return con.execute('SELECT balance FROM subscribers WHERE id=?', (sid,)).fetchone()[0]


CONFIRM_HOURS = 3  # a phone payment Nedarim has not shown by then is undone (pending=2)


def add_provisional(con, sid, plan, amount, day):
    """A phone payment the card module reported OK without a confirmation number: it opens at once, and the
    Nedarim sync confirms it (record_payment / add_credit link the charge) or, after CONFIRM_HOURS, it is undone.
    Returns the new paid-until date, or the new balance for a deposit."""
    sub = con.execute('SELECT * FROM subscribers WHERE id=?', (sid,)).fetchone()
    undo = {k: sub[k] for k in ('plan', 'status', 'expires', 'billing', 'amount')}
    if plan == 'deposit':
        result = _credit(con, sid, round(float(amount) * 100), 'phone')
        paid_until = None
    else:
        result = extend(con, sid, 12 if plan == 'annual' else 1, day)
        con.execute('UPDATE subscribers SET billing=?, amount=? WHERE id=?', ('nedarim', amount, sid))
        paid_until = result.isoformat()
    cur = con.execute('INSERT INTO payments(subscriber_id,source,plan,amount,paid_until,pending,undo,created) '
                      'VALUES(?,?,?,?,?,1,?,?)', (sid, 'phone', plan, amount, paid_until, json.dumps(undo), time.time()))
    con.execute("INSERT OR REPLACE INTO kv(key,value) VALUES('nedarim_sync_soon',?)", (str(int(time.time()) + 90),))
    audit(con, 'payment_provisional', {'id': sid, 'plan': plan, 'amount': amount, 'payment': cur.lastrowid})
    return result


def expire_pending(con, now=None, hours=CONFIRM_HOURS):
    """Undo phone payments Nedarim never showed: take the deposit back, or restore the subscription as it was."""
    now = now or time.time()
    rows = con.execute('SELECT * FROM payments WHERE pending=1 AND created<?', (now - hours * 3600,)).fetchall()
    for p in rows:
        con.execute('UPDATE payments SET pending=2 WHERE id=?', (p['id'],))
        sub = con.execute('SELECT * FROM subscribers WHERE id=?', (p['subscriber_id'],)).fetchone()
        if not sub:
            continue
        undo = json.loads(p['undo'] or '{}')
        if p['plan'] == 'deposit':
            con.execute('UPDATE subscribers SET balance=COALESCE(balance,0)-?, updated=? WHERE id=?',
                        (round(float(p['amount']) * 100), now, sub['id']))
        elif sub['expires'] == p['paid_until']:  # nothing paid since: back to exactly how it was
            con.execute('UPDATE subscribers SET plan=?, status=?, expires=?, next_charge=?, billing=?, amount=?, '
                        'updated=? WHERE id=?', (undo.get('plan'), undo.get('status'), undo.get('expires'),
                                                 undo.get('expires'), undo.get('billing'), undo.get('amount'), now,
                                                 sub['id']))
        elif sub['expires']:  # paid again since: take this payment's months off
            back = add_months(datetime.date.fromisoformat(sub['expires']), -(12 if p['plan'] == 'annual' else 1))
            con.execute('UPDATE subscribers SET expires=?, next_charge=?, updated=? WHERE id=?',
                        (back.isoformat(), back.isoformat(), now, sub['id']))
        audit(con, 'payment_revoked', {'id': sub['id'], 'payment': p['id'], 'plan': p['plan'], 'amount': p['amount']})
        # tell the subscriber: a call to the main phone (sent by the alert worker)
        text = PAYMENT_FAILED_NOTICE.format(what='הפיקדון שנטען בוטל' if p['plan'] == 'deposit' else 'המנוי בוטל')
        con.execute("INSERT OR IGNORE INTO alerts(unique_key,subscriber_id,kind,alert_phone,created,state,payload) "
                    "VALUES(?,?,?,?,?,?,?)", (f"payfail:{p['id']}", sub['id'], 'payment_notice', sub['main_phone'],
                                              now, 'pending', json.dumps({'text': text}, ensure_ascii=False)))
    return len(rows)


PAYMENT_FAILED_NOTICE = ('שלום, כאן שְׁמַרְטַפוֹן. התשלום שביצעתם לא אושר על ידי חברת האשראי, ולכן {what}. '
                         'אפשר לשלם שוב בכל עת: התקשרו לשְׁמַרְטַפוֹן והקישו 4 לניהול המנוי. תודה.')


ALERT_MODES = {'ping': 'צינתוק חינם', 'voice': 'הודעה קצרה חינם', 'message': 'הודעה קולית בתשלום',
               'call': 'שיחה מהמערכת'}


def charge_alert(con, sid, billing, alert_id):
    """Pass Technoline's cost of a paid alert call on to the subscriber's deposit (once per alert)."""
    try:
        agorot = int(round(float(billing) * 100))
    except (TypeError, ValueError):
        return 0
    if agorot <= 0 or not sid:
        return 0
    cur = con.execute('UPDATE alerts SET charged=? WHERE id=? AND charged IS NULL', (agorot, alert_id))
    if not cur.rowcount:
        return 0
    con.execute('UPDATE subscribers SET balance=COALESCE(balance,0)-? WHERE id=?', (agorot, sid))
    audit(con, 'alert_charge', {'id': sid, 'alert': alert_id, 'agorot': agorot})
    return agorot


STALE_SESSION_HOURS = 6


def close_stale_sessions(con, now=None):
    """Close calls whose hangup never arrived. Only calls that never started monitoring: those are
    closed by the monitor's 'disconnected' event, and closing them here would guess the deposit charge."""
    now = now or time.time()
    cur = con.execute('UPDATE sessions SET ended=started WHERE ended IS NULL AND mon_start IS NULL AND started<?',
                      (now - STALE_SESSION_HOURS * 3600,))
    return cur.rowcount


def settle_session(con, call_id, per_minute, now=None):
    """Charge a finished monitoring session to a prepaid deposit, once. Returns agorot charged."""
    now = now or time.time()
    s = con.execute('SELECT * FROM sessions WHERE call_id=?', (call_id,)).fetchone()
    if not s or s['charged'] is not None or not s['mon_start'] or not s['subscriber_id']:
        return 0
    sub = con.execute('SELECT * FROM subscribers WHERE id=?', (s['subscriber_id'],)).fetchone()
    if not sub or sub['plan'] != 'prepaid':
        con.execute('UPDATE sessions SET charged=0 WHERE call_id=?', (call_id,))
        return 0
    seconds = max(0.0, (s['ended'] or now) - s['mon_start'])
    minutes = int(-(-seconds // 60))  # every started minute
    cost = minutes * int(per_minute)
    con.execute('UPDATE sessions SET charged=? WHERE call_id=?', (cost, call_id))
    con.execute('UPDATE subscribers SET balance=COALESCE(balance,0)-? WHERE id=?', (cost, sub['id']))
    audit(con, 'usage', {'id': sub['id'], 'call': call_id, 'minutes': minutes, 'agorot': cost,
                         'balance': balance(sub) - cost})
    return cost


def create_subscriber(con, *, main_phone, name='', plan='monthly', status='active', amount=None,
                      expires=None, next_charge=None, alert_phone=None, notes='', legacy_id=None):
    main_phone = norm_phone(main_phone)
    if not valid_phone(main_phone):
        raise ValueError('מספר טלפון ראשי לא תקין')
    if phone_owner(con, main_phone):
        raise ValueError('המספר כבר רשום אצל מנוי אחר')
    if alert_phone:
        alert_phone = norm_phone(alert_phone)
        if not valid_phone(alert_phone):
            raise ValueError('מספר להתראות לא תקין')
    now = time.time()
    cur = con.execute(
        'INSERT INTO subscribers(legacy_id,name,main_phone,plan,status,amount,expires,next_charge,'
        'alert_phone,notes,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
        (legacy_id, name or '', main_phone, plan, status, amount, expires, next_charge,
         alert_phone or None, notes or '', now, now))
    audit(con, 'create', {'id': cur.lastrowid, 'phone': main_phone, 'plan': plan, 'status': status})
    return cur.lastrowid


def update_subscriber(con, sid, **fields):
    allowed = {'name', 'main_phone', 'plan', 'status', 'amount', 'expires', 'next_charge',
               'alert_phone', 'notes'}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if 'main_phone' in fields:
        p = norm_phone(fields['main_phone'])
        if not valid_phone(p):
            raise ValueError('מספר טלפון ראשי לא תקין')
        owner = phone_owner(con, p)
        if owner and owner != sid:
            raise ValueError('המספר כבר רשום אצל מנוי אחר')
        fields['main_phone'] = p
    if fields.get('alert_phone'):
        p = norm_phone(fields['alert_phone'])
        if not valid_phone(p):
            raise ValueError('מספר להתראות לא תקין')
        fields['alert_phone'] = p
    elif 'alert_phone' in fields:
        fields['alert_phone'] = None
    if not fields:
        return
    fields['updated'] = time.time()
    cols = ','.join(f'{k}=?' for k in fields)
    con.execute(f'UPDATE subscribers SET {cols} WHERE id=?', (*fields.values(), sid))
    audit(con, 'update', {'id': sid, **{k: v for k, v in fields.items() if k != 'updated'}})


def extend(con, sid, months, day):
    """Record a payment: extend expiry by N months from max(today, current expiry); set active."""
    sub = con.execute('SELECT * FROM subscribers WHERE id=?', (sid,)).fetchone()
    base = day
    if sub['expires'] and sub['expires'] > day.isoformat():
        base = datetime.date.fromisoformat(sub['expires'])
    new = add_months(base, months)
    plan = 'annual' if months >= 12 else 'monthly'
    con.execute('UPDATE subscribers SET expires=?, next_charge=?, status=?, plan=?, updated=? WHERE id=?',
                (new.isoformat(), new.isoformat(), 'active', plan, time.time(), sid))
    audit(con, 'payment', {'id': sid, 'months': months, 'expires': new.isoformat()})
    return new


def is_active_subscriber(sub, day=None):
    """A paying / free subscriber in good standing. A trial is not one."""
    return sub['status'] == 'active' and authorization(sub, day or datetime.date.today())[0]


def release_phone(con, owner, phone, to_sid):
    """Free a phone held by a subscriber who is not active, so another subscriber can take it as an extra phone.
    A main phone is renamed (the old record and its history stay, cancelled); an extra phone is removed."""
    if owner['main_phone'] == phone:
        con.execute("UPDATE subscribers SET main_phone=?, status='cancelled', updated=?, "
                    "notes=TRIM(notes || ' ' || ?) WHERE id=?",
                    (f'{phone}-old{owner["id"]}', time.time(), f'המספר עבר כמספר משנה למנוי #{to_sid}', owner['id']))
    else:
        con.execute('DELETE FROM phones WHERE subscriber_id=? AND phone=?', (owner['id'], phone))
    audit(con, 'release_phone', {'id': owner['id'], 'phone': phone, 'to': to_sid})


def add_phone(con, sid, phone, label='', max_phones=5):
    p = norm_phone(phone)
    if not valid_phone(p):
        raise ValueError('מספר טלפון לא תקין')
    owner = find_by_phone(con, p)
    if owner and (owner['id'] == sid or is_active_subscriber(owner)):
        raise ValueError('המספר כבר רשום' if owner['id'] == sid else 'המספר רשום כמנוי פעיל')
    n = con.execute('SELECT COUNT(*) FROM phones WHERE subscriber_id=?', (sid,)).fetchone()[0]
    if n >= max_phones:
        raise ValueError(f'הגעת למקסימום {max_phones} טלפונים נוספים למנוי')
    if owner:
        release_phone(con, owner, p, sid)
    con.execute('INSERT INTO phones(subscriber_id,phone,label,created) VALUES(?,?,?,?)',
                (sid, p, label or '', time.time()))
    audit(con, 'add_phone', {'id': sid, 'phone': p})


def trial_renewable(sub, day):
    """A cancelled or disabled subscriber, or one whose trial ran out, gets one more trial when they call, once ever.
    A paid plan that ran out is not: it stays blocked until paid again."""
    if sub['trial_renewed'] or '-old' in sub['main_phone']:
        return False
    if sub['status'] in ('cancelled', 'disabled'):
        return True
    return sub['status'] == 'trial' and not authorization(sub, day)[0]


def renew_trial(con, sid, day, days):
    """Start the one renewed trial. A later paid-until date is kept: the trial never shortens it."""
    exp = (day + datetime.timedelta(days=days)).isoformat()
    con.execute("UPDATE subscribers SET status='trial', plan='trial', next_charge=NULL, trial_renewed=?, updated=?, "
                "expires=CASE WHEN expires IS NOT NULL AND expires>? THEN expires ELSE ? END WHERE id=?",
                (time.time(), time.time(), exp, exp, sid))
    audit(con, 'trial_renew', {'id': sid, 'days': days})


def remove_phone(con, sid, phone_id):
    con.execute('DELETE FROM phones WHERE id=? AND subscriber_id=?', (phone_id, sid))
    audit(con, 'remove_phone', {'id': sid, 'phone_id': phone_id})


def delete_subscriber(con, sid):
    con.execute('DELETE FROM subscribers WHERE id=?', (sid,))
    audit(con, 'delete', {'id': sid})
