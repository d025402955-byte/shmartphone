"""Friend brings a friend: whoever recommended a new subscriber gets a month as a gift.

Before the first payment the new subscriber may type the phone of the friend who recommended the service
(ivr.ask_referrer). The gift is given only once Nedarim Plus shows that payment, so an undone payment gives nothing.
On when payments.referral is true in app.json.
"""
import datetime
import json
import time

import shabbat
import store

MANY = 5  # more friends than this in 30 days is pointed out to the owner
NOTICE = 'שלום, כאן שְׁמַרְטַפוֹן. חבר שהמלצתם לו הצטרף, וקיבלתם מתנה: {gift} תודה שהמלצתם!'


def enabled(cfg):
    p = cfg.get('payments') or {}
    return bool(p and p.get('referral'))


def eligible(con, sub):
    """May this subscriber still name who recommended the service? Only one who never paid, here or in the old
    system (its imported payers have an amount or a paid plan), and did not name anyone yet."""
    if sub['plan'] != 'trial' or sub['amount'] is not None:
        return False
    return not con.execute("SELECT 1 FROM payments WHERE subscriber_id=? AND source!='admin' AND COALESCE(pending,0)!=2 "
                           'UNION ALL SELECT 1 FROM referrals WHERE subscriber_id=?', (sub['id'], sub['id'])).fetchone()


def add(con, sid, phone, by):
    """Record who recommended the service to subscriber `sid`. Raises ValueError when it cannot be."""
    ref = store.find_by_phone(con, phone)
    if not ref:
        raise ValueError('המספר של הממליץ לא רשום במערכת')
    if ref['id'] == sid:
        raise ValueError('מנוי לא יכול להמליץ לעצמו')
    if con.execute('SELECT 1 FROM referrals WHERE subscriber_id=?', (sid,)).fetchone():
        raise ValueError('כבר רשום ממליץ למנוי הזה')
    con.execute('INSERT INTO referrals(subscriber_id,referrer_id,source,created) VALUES(?,?,?,?)',
                (sid, ref['id'], by, time.time()))
    store.audit(con, 'referral_add', {'id': sid, 'referrer': ref['id'], 'by': by})


def paid(con, sid):
    """A payment Nedarim shows, or a paid subscription the owner opened by hand (no card payment behind it)."""
    if con.execute('SELECT 1 FROM payments WHERE subscriber_id=? AND transaction_id IS NOT NULL '
                   'AND COALESCE(pending,0)=0', (sid,)).fetchone():
        return True
    return bool(con.execute("SELECT 1 FROM subscribers s WHERE id=? AND status='active' AND plan IN ('monthly','annual') "
                            "AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.subscriber_id=s.id "
                            "AND COALESCE(p.pending,0)!=2)", (sid,)).fetchone())


def money(x):
    return ('%.2f' % x).rstrip('0').rstrip('.')


def give(cfg, con, ref, day):
    """The gift itself: a month more, or a month's price in the deposit where there is no paid-until date to move.
    Returns what was given, in words. The plan never changes."""
    if ref['plan'] in ('prepaid', 'free') or (ref['status'] == 'active' and not ref['expires']):
        amount = float((cfg.get('payments') or {}).get('monthly', 8.9))
        con.execute('UPDATE subscribers SET balance=COALESCE(balance,0)+?, updated=? WHERE id=?',
                    (round(amount * 100), time.time(), ref['id']))
        return f'{money(amount)} שקלים נוספו לפיקדון שלכם.'
    base = day
    if ref['expires'] and ref['expires'] > day.isoformat():
        base = datetime.date.fromisoformat(ref['expires'])
    new = store.add_months(base, 1)
    con.execute('UPDATE subscribers SET expires=?, next_charge=CASE WHEN next_charge IS NULL THEN NULL ELSE ? END, '
                'updated=? WHERE id=?', (new.isoformat(), new.isoformat(), time.time(), ref['id']))
    return f'חודש נוסף. השירות פתוח לכם עד {new.day}.{new.month}.{new.year}.'


def calling_hours(now):
    """Gift calls go out 10:00-20:00, and not from noon before Shabbat or a holiday until the day after."""
    t = datetime.datetime.fromtimestamp(now)
    return 10 <= t.hour < 20 and not shabbat.rest_day(t.date()) and \
        not (t.hour >= 12 and shabbat.rest_day(t.date() + shabbat.DAY))


def run(cfg, db_path, now=None, log=print):
    """Give the gifts whose friend's payment arrived, then queue the calls that tell about them. Each happens once."""
    if not enabled(cfg):
        return
    now = now or time.time()
    day = datetime.date.fromtimestamp(now)
    con = store.connect(db_path)
    try:
        with con:
            con.execute('BEGIN IMMEDIATE')
            for r in con.execute('SELECT * FROM referrals WHERE granted IS NULL ORDER BY id').fetchall():
                ref = con.execute('SELECT * FROM subscribers WHERE id=?', (r['referrer_id'],)).fetchone()
                # a cancelled / disabled referrer is not reopened by a gift: it waits until they are back.
                # A payment of theirs that may still be undone is waited for too (undoing restores the old date).
                if ref['status'] not in ('active', 'trial') or not paid(con, r['subscriber_id']) or \
                        con.execute('SELECT 1 FROM payments WHERE subscriber_id=? AND pending=1', (ref['id'],)).fetchone():
                    continue
                gift = give(cfg, con, ref, day)
                con.execute('UPDATE referrals SET granted=?, gift=? WHERE id=?', (now, gift, r['id']))
                store.audit(con, 'referral_gift', {'id': ref['id'], 'friend': r['subscriber_id'], 'gift': gift})
                log('REFERRAL_GIFT', ref['id'], 'friend', r['subscriber_id'], flush=True)
            if calling_hours(now):
                for r in con.execute('SELECT r.*, s.main_phone FROM referrals r JOIN subscribers s ON s.id=r.referrer_id '
                                     'WHERE r.granted IS NOT NULL AND r.notified IS NULL').fetchall():
                    con.execute('UPDATE referrals SET notified=? WHERE id=?', (now, r['id']))
                    con.execute('INSERT OR IGNORE INTO alerts(unique_key,subscriber_id,kind,alert_phone,created,state,payload)'
                                ' VALUES(?,?,?,?,?,?,?)',
                                (f"referral:{r['id']}", r['referrer_id'], 'referral_notice', r['main_phone'], now, 'pending',
                                 json.dumps({'text': NOTICE.format(gift=r['gift'])}, ensure_ascii=False)))
    finally:
        con.close()


def many(con, now=None):
    """[(subscriber id, phone, friends)] for referrers with more than MANY gifts in 30 days."""
    return [tuple(r) for r in con.execute(
        'SELECT s.id, s.main_phone, COUNT(*) FROM referrals r JOIN subscribers s ON s.id=r.referrer_id '
        'WHERE r.granted>=? GROUP BY s.id HAVING COUNT(*)>? ORDER BY 3 DESC', ((now or time.time()) - 30 * 86400, MANY))]
