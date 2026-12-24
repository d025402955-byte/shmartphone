"""Password-protected admin pages (Hebrew, RTL, server-rendered)."""
import base64
import csv
import datetime
import email.parser
import email.policy
import hashlib
import hmac
import html
import io
import json
import time
import urllib.parse

import importer
import referral
import store

E = html.escape
PAGE_SIZE = 50
_fails = {}  # ip -> [timestamps]


def hash_password(pw, salt=None, rounds=200_000):
    salt = salt or base64.b64encode(hashlib.sha256(str(time.time_ns()).encode()).digest()[:12]).decode()
    dk = hashlib.pbkdf2_hmac('sha256', pw.encode(), salt.encode(), rounds)
    return f'pbkdf2${rounds}${salt}${base64.b64encode(dk).decode()}'


def check_password(pw, stored):
    try:
        _, rounds, salt, _ = stored.split('$', 3)
        return hmac.compare_digest(hash_password(pw, salt, int(rounds)), stored)
    except Exception:
        return False


def csrf_token(cfg):
    return hmac.new(cfg['secret_key'].encode(), b'csrf', 'sha256').hexdigest()[:32]


SESSION_COOKIE = 'shm_admin'
SESSION_DAYS = 30


def _session_sig(cfg, expiry):
    # the password hash is part of the key: changing the password logs every browser out
    key = (cfg['secret_key'] + cfg.get('admin_password_hash', '')).encode()
    return hmac.new(key, f'session:{expiry}'.encode(), 'sha256').hexdigest()


def session_cookie(cfg, now=None):
    expiry = int((now or time.time()) + SESSION_DAYS * 86400)
    return (f'{SESSION_COOKIE}={expiry}.{_session_sig(cfg, expiry)}; Path=/admin; Max-Age={SESSION_DAYS * 86400}; '
            'HttpOnly; Secure; SameSite=Lax')


def has_session(cfg, headers, now=None):
    for part in (headers.get('Cookie') or '').split(';'):
        name, _, value = part.strip().partition('=')
        if name != SESSION_COOKIE:
            continue
        expiry, _, sig = value.partition('.')
        if expiry.isdigit() and int(expiry) > (now or time.time()) and \
                hmac.compare_digest(sig, _session_sig(cfg, int(expiry))):
            return True
    return False


def locked_out(ip, now=None):
    now = now or time.time()
    fails = [t for t in _fails.get(ip, []) if now - t < 600]
    _fails[ip] = fails
    return len(fails) >= 10


def login(cfg, method, query, headers, body, ip):
    """The login page (no session needed). Returns (status, content_type, bytes, extra_headers)."""
    q = urllib.parse.parse_qs(query)
    nxt = (q.get('next') or ['/admin'])[0]
    if not nxt.startswith('/admin') or nxt.startswith('/admin/login'):
        nxt = '/admin'
    err = None
    if method == 'POST':
        f, _ = parse_form(headers, body)
        if locked_out(ip):
            err = 'יותר מדי ניסיונות. נסו שוב בעוד 10 דקות.'
        elif check_password(f.get('password', ''), cfg.get('admin_password_hash', '')):
            return 303, 'text/plain', b'', {'Location': nxt, 'Set-Cookie': session_cookie(cfg)}
        else:
            _fails.setdefault(ip, []).append(time.time())
            err = 'סיסמה שגויה'
    form = f"""<div class="card" style="max-width:360px;margin:40px auto"><h2>כניסה לניהול</h2>
<form method="post" action="/admin/login?{E(urllib.parse.urlencode({'next': nxt}))}">
<label>סיסמה<input type="password" name="password" autofocus required autocomplete="current-password"></label>
<p><button>כניסה</button></p></form></div>"""
    return 200, 'text/html; charset=utf-8', page('כניסה', form, err=err, nav=False).encode(), {}


def logout():
    return 303, 'text/plain', b'', {'Location': '/admin/login',
                                    'Set-Cookie': f'{SESSION_COOKIE}=; Path=/admin; Max-Age=0; HttpOnly; Secure'}


def authorized(cfg, headers, ip):
    if has_session(cfg, headers):
        return True
    if locked_out(ip):
        return False
    now = time.time()
    fails = _fails[ip]
    auth = headers.get('Authorization', '')
    if not auth.startswith('Basic '):
        return False
    try:
        user, _, pw = base64.b64decode(auth[6:]).decode().partition(':')
    except Exception:
        user, pw = '', ''
    if user == 'admin' and check_password(pw, cfg.get('admin_password_hash', '')):
        return True
    fails.append(now)
    return False


# ---------- helpers ----------

STYLE = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#1d2433;--muted:#6b7385;--line:#e3e6ec;--brand:#2f6fde;--ok:#1f9d55;--warn:#c27c0e;--bad:#c53030}
*{box-sizing:border-box}body{margin:0;font-family:system-ui,Arial,sans-serif;background:var(--bg);color:var(--ink);font-size:15px}
header{background:var(--card);border-bottom:1px solid var(--line);padding:12px 16px;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
header b{font-size:18px}header a{color:var(--ink);text-decoration:none}header a:hover{color:var(--brand)}
main{max-width:1100px;margin:16px auto;padding:0 16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:16px}
table{width:100%;border-collapse:collapse;background:var(--card)}th,td{padding:8px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th{color:var(--muted);font-weight:600;font-size:13px}tr:hover td{background:#fafbfd}
.wrap{overflow-x:auto}
input,select,textarea{font:inherit;padding:7px 9px;border:1px solid var(--line);border-radius:7px;background:#fff}
button,.btn{font:inherit;padding:7px 14px;border-radius:7px;border:1px solid var(--brand);background:var(--brand);color:#fff;cursor:pointer;text-decoration:none;display:inline-block}
.btn2{background:#fff;color:var(--brand)}.danger{background:var(--bad);border-color:var(--bad)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px}
label{display:flex;flex-direction:column;gap:4px;color:var(--muted);font-size:13px}
.pill{padding:2px 8px;border-radius:99px;font-size:12px;color:#fff}.active{background:var(--ok)}.trial{background:var(--warn)}.disabled{background:#8a93a6}
.exp{color:var(--bad);font-weight:600}.msg{padding:10px 14px;border-radius:8px;margin-bottom:12px;background:#e8f5ee;color:#14532d}.err{background:#fdecec;color:#7f1d1d}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:end}.muted{color:var(--muted)}
"""


SORT_JS = """
// click a column title to sort that table (again: reverse). Tables sorted by the server have data-server-sort.
function initSort() {
document.querySelectorAll('table:not([data-server-sort])').forEach(function (table) {
  var head = table.rows[0];
  if (!head || !head.cells.length || head.cells[0].tagName !== 'TH') return;
  function key(cell) {
    if (cell && cell.dataset.sort !== undefined) return [1, +cell.dataset.sort];  // e.g. a duration in seconds
    var s = (cell ? cell.textContent : '').trim();
    var d = s.match(/^(\\d\\d)\\/(\\d\\d)\\/(\\d{4})(?: (\\d\\d):(\\d\\d))?/);
    if (d) return [1, +(d[3] + d[2] + d[1] + (d[4] || '00') + (d[5] || '00'))];
    var n = s.replace(/[^\\d.\\-]/g, '');
    if (n && /^[\\d#₪.\\- ]+(שנ'|דק')?$/.test(s) && !/^0\\d{8,9}$/.test(s)) return [1, parseFloat(n)];
    return [2, s];
  }
  Array.prototype.forEach.call(head.cells, function (th, i) {
    if (!th.textContent.trim()) return;
    th.style.cursor = 'pointer';
    th.title = 'מיון';
    th.addEventListener('click', function () {
      var dir = th.dataset.dir === 'asc' ? 'desc' : 'asc';
      Array.prototype.forEach.call(head.cells, function (c) { delete c.dataset.dir; c.textContent = c.textContent.replace(/ [▲▼]$/, ''); });
      th.dataset.dir = dir;
      th.textContent += dir === 'asc' ? ' ▲' : ' ▼';
      var rows = Array.prototype.slice.call(table.rows, 1);
      rows.sort(function (a, b) {
        var x = key(a.cells[i]), y = key(b.cells[i]);
        var r = x[0] - y[0] || (x[1] < y[1] ? -1 : x[1] > y[1] ? 1 : 0);
        if (typeof x[1] === 'string' && typeof y[1] === 'string' && x[0] === y[0]) r = x[1].localeCompare(y[1], 'he');
        return dir === 'asc' ? r : -r;
      });
      rows.forEach(function (r) { r.parentNode.appendChild(r); });
    });
  });
});
}
initSort();
"""

# Pages with the menu refresh themselves every 3 seconds (the content only, keeping the scroll position and a
# column sort). Skipped while the tab is hidden, while a field has focus or was changed, and while text is selected.
REFRESH_JS = """
(function () {
  var dirty = false, busy = false;
  document.addEventListener('input', function () { dirty = true; });
  document.addEventListener('change', function () { dirty = true; });
  function sorted() {
    var out = [];
    document.querySelectorAll('main table').forEach(function (t, ti) {
      if (!t.rows[0]) return;
      Array.prototype.forEach.call(t.rows[0].cells, function (c, ci) { if (c.dataset.dir) out.push([ti, ci, c.dataset.dir]); });
    });
    return out;
  }
  setInterval(function () {
    var a = document.activeElement, tag = a ? a.tagName : '';
    if (busy || dirty || document.hidden || /^(INPUT|SELECT|TEXTAREA|BUTTON)$/.test(tag) ||
        String(window.getSelection() || '')) return;
    busy = true;
    fetch(location.href, {credentials: 'same-origin', redirect: 'manual'}).then(function (r) {
      if (!r.ok) throw 0;
      return r.text();
    }).then(function (html) {
      var doc = new DOMParser().parseFromString(html, 'text/html'), main = doc.querySelector('main');
      var cur = document.querySelector('main'), a2 = document.activeElement;
      if (!main || !cur || dirty || (a2 && /^(INPUT|SELECT|TEXTAREA)$/.test(a2.tagName))) return;
      var keep = sorted(), x = window.scrollX, y = window.scrollY;
      cur.innerHTML = main.innerHTML;
      initSort();
      var tables = document.querySelectorAll('main table');
      keep.forEach(function (k) {
        var th = tables[k[0]] && tables[k[0]].rows[0] && tables[k[0]].rows[0].cells[k[1]];
        if (!th) return;
        th.click();
        if (k[2] === 'desc') th.click();
      });
      window.scrollTo(x, y);
    }).catch(function () {}).then(function () { busy = false; });
  }, 3000);
})();
"""


def page(title, body, msg=None, err=None, nav=True):
    m = ''
    if msg:
        m = f'<div class="msg">{E(msg)}</div>'
    if err:
        m += f'<div class="msg err">{E(err)}</div>'
    links = """<a href="/admin">מנויים</a><a href="/admin/new">מנוי חדש</a><a href="/admin/activity">פעילות</a>
<a href="/admin/referrals">חבר מביא חבר</a><a href="/admin/import">ייבוא</a><a href="/admin/export.csv">ייצוא CSV</a><a href="/admin/logout">יציאה</a>""" if nav else ''
    return f"""<!doctype html><html lang="he" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{E(title)} · שמרטפון</title>
<style>{STYLE}</style></head><body><header><b>שמרטפון · ניהול</b>
{links}</header>
<main>{m}{body}</main><script>{SORT_JS}{REFRESH_JS if nav else ''}</script></body></html>"""


def hidden(cfg):
    return f'<input type="hidden" name="csrf" value="{csrf_token(cfg)}">'


def fmt_ts(ts):
    if not ts:
        return ''
    return datetime.datetime.fromtimestamp(ts).strftime('%d/%m/%Y %H:%M')


def fmt_date(d):
    if not d:
        return ''
    try:
        return datetime.date.fromisoformat(d).strftime('%d/%m/%Y')
    except ValueError:
        return d


def options(mapping, current):
    return ''.join(f'<option value="{k}"{" selected" if k == current else ""}>{E(v)}</option>'
                   for k, v in mapping.items())


def sub_form(cfg, s=None):
    s = s or {}
    g = lambda k: E(str(s[k])) if s and s[k] is not None else ''
    return f"""<div class="grid">
<label>שם<input name="name" value="{g('name')}"></label>
<label>טלפון ראשי<input name="main_phone" value="{g('main_phone')}" required inputmode="tel"></label>
<label>סוג מנוי<select name="plan">{options(store.PLANS, s['plan'] if s else 'monthly')}</select></label>
<label>סטטוס<select name="status">{options(store.STATUSES, s['status'] if s else 'active')}</select></label>
<label>סכום לחיוב<input name="amount" value="{g('amount')}" inputmode="decimal"></label>
<label>תוקף עד<input type="date" name="expires" value="{g('expires')}"></label>
<label>חיוב הבא<input type="date" name="next_charge" value="{g('next_charge')}"></label>
<label>טלפון להתראות<input name="alert_phone" value="{g('alert_phone')}" inputmode="tel"></label>
</div><label style="margin-top:12px">הערות<textarea name="notes" rows="2">{g('notes')}</textarea></label>"""


# ---------- pages ----------

LIST_SORTS = {  # column -> (title, SQL); the list is paged, so it sorts in the database
    'id': ('#', 's.id'), 'name': ('שם', "NULLIF(s.name,'') IS NULL, s.name"), 'phone': ('טלפון ראשי', 's.main_phone'),
    'nph': ('נוספים', 'nph'), 'status': ('סטטוס', 's.status'), 'plan': ('סוג', 's.plan'),
    'expires': ('תוקף', 's.expires IS NULL, s.expires'), 'alert': ('התראות ל', "COALESCE(s.alert_phone,'')"),
    # the subscriber's own monitor settings (account menu, key 9); empty = the system default
    'threshold': ('סף רעש', 's.noise_threshold IS NULL, s.noise_threshold'),
    'seconds': ('משך רעש', 's.noise_seconds IS NULL, s.noise_seconds'),
    'gap': ('בין התראות', 's.alert_gap IS NULL, s.alert_gap'),
    'ring': ('צלצול', 's.ring_seconds IS NULL, s.ring_seconds'),
    'renew': ('חידוש אוטומטי', "s.renew_off IS NOT NULL, s.keva_id IS NULL"),
}


def renew_label(r):
    if r['plan'] not in ('monthly', 'annual'):
        return ''
    if r['renew_off']:
        return "<span class='exp'>בוטל</span>"
    return 'פעיל' if r['keva_id'] else 'בלי כרטיס'


# Who may use the service today, in SQL - the same rule as store.authorization (a paid plan until its date, a
# deposit while it has a balance, a trial until its date, free always). Used by both the summary and its filters.
VALID_SQL = ("((s.status='active' AND s.plan='free') OR (s.status='active' AND s.plan='prepaid' AND COALESCE(s.balance,0)>0)"
             " OR (s.status='active' AND s.plan NOT IN ('free','prepaid') AND (s.expires IS NULL OR s.expires>=:today))"
             " OR (s.status='trial' AND s.expires IS NOT NULL AND s.expires>=:today))")
EXPIRED_SQL = ("((s.status='trial' AND s.expires IS NOT NULL AND s.expires<:today) OR (s.status='active' AND "
               "s.plan NOT IN ('free','prepaid') AND s.expires IS NOT NULL AND s.expires<:today) OR "
               "(s.status='active' AND s.plan='prepaid' AND COALESCE(s.balance,0)<=0))")
UNSTARTED_SQL = "(s.status='trial' AND s.expires IS NULL)"
SUMMARY_PLANS = ('monthly', 'annual', 'prepaid', 'free', 'trial')
SUMMARY_FILTERS = {'valid': 'בתוקף', **{'valid_' + k: 'בתוקף - ' + store.PLANS[k] for k in SUMMARY_PLANS},
                   'expired': 'פג תוקף', 'unstarted': 'לא התחילו ניסיון'}


def summary_filter(status):
    """(SQL condition, params) for a summary filter, or None."""
    if status == 'valid':
        return VALID_SQL, {}
    if status.startswith('valid_') and status[6:] in SUMMARY_PLANS:
        return VALID_SQL + ' AND s.plan=:plan', {'plan': status[6:]}
    if status == 'expired':
        return EXPIRED_SQL, {}
    if status == 'unstarted':
        return UNSTARTED_SQL, {}
    return None


def list_page(cfg, con, q, day):
    term = q.get('q', [''])[0].strip()
    status = q.get('status', [''])[0]
    pg = max(1, int(q.get('p', ['1'])[0] or 1))
    where, args = [], {'today': day.isoformat()}
    if term:
        digits = store.norm_phone(term)
        where.append('(s.name LIKE :t1 OR s.main_phone LIKE :t2 OR s.id IN '
                     '(SELECT subscriber_id FROM phones WHERE phone LIKE :t2) OR s.legacy_id=:t3)')
        args.update(t1=f'%{term}%', t2=f'%{digits or term}%', t3=term)
    sf = summary_filter(status)
    if sf:
        where.append(sf[0])
        args.update(sf[1])
    elif status in store.STATUSES:
        where.append('s.status=:status')
        args['status'] = status
    w = ('WHERE ' + ' AND '.join(where)) if where else ''
    sort = q.get('sort', ['id'])[0]
    sort = sort if sort in LIST_SORTS else 'id'
    desc = q.get('dir', ['desc' if sort == 'id' else 'asc'])[0] == 'desc'
    order = f"{LIST_SORTS[sort][1]} {'DESC' if desc else 'ASC'}, s.id DESC"
    total = con.execute(f'SELECT COUNT(*) FROM subscribers s {w}', args).fetchone()[0]
    rows = con.execute(f'SELECT s.*, (SELECT COUNT(*) FROM phones p WHERE p.subscriber_id=s.id) AS nph '
                       f'FROM subscribers s {w} ORDER BY {order} LIMIT :lim OFFSET :off',
                       {**args, 'lim': PAGE_SIZE, 'off': (pg - 1) * PAGE_SIZE}).fetchall()
    # the summary: subscribers who may use the service today, per plan; expired and never-started trials apart.
    # Every number links to the list filtered the same way (summary_filter), so the counts always match.
    today = {'today': day.isoformat()}
    valid = dict(con.execute(f'SELECT s.plan, COUNT(*) FROM subscribers s WHERE {VALID_SQL} GROUP BY s.plan',
                             today).fetchall())
    n_expired = con.execute(f'SELECT COUNT(*) FROM subscribers s WHERE {EXPIRED_SQL}', today).fetchone()[0]
    n_unstarted = con.execute(f'SELECT COUNT(*) FROM subscribers s WHERE {UNSTARTED_SQL}').fetchone()[0]
    trs = []
    for r in rows:
        if r['plan'] == 'prepaid':  # a deposit is valid while it has a balance: its date does not matter
            bal = store.balance(r)
            expired = r['status'] != 'active' or bal <= 0
            until = 'יתרה ' + money(bal / 100)
        else:
            expired = r['status'] in ('cancelled', 'disabled') or (
                r['expires'] and r['expires'] < day.isoformat() and r['plan'] != 'free')
            until = fmt_date(r['expires'])
        secs = f"{r['noise_seconds']:g} שנ'" if r['noise_seconds'] else ''
        gap = E(store.gap_name(r['alert_gap'])) if r['alert_gap'] else ''
        ring = f"{r['ring_seconds']} שנ'" if r['ring_seconds'] else ''
        trs.append(
            f"<tr><td><a href='/admin/sub/{r['id']}'>{r['id']}</a></td><td>{E(r['name'])}</td>"
            f"<td><a href='/admin/sub/{r['id']}'>{E(r['main_phone'])}</a></td><td>{r['nph'] or ''}</td>"
            f"<td><span class='pill {r['status']}'>{E(store.STATUSES.get(r['status'], r['status']))}</span></td>"
            f"<td>{E(store.PLANS.get(r['plan'], r['plan']))}</td>"
            f"<td class='{'exp' if expired else ''}'>{until}</td>"
            f"<td>{E(r['alert_phone'] or '')}</td>"
            f"<td>{r['noise_threshold'] or ''}</td><td>{secs}</td><td>{gap}</td><td>{ring}</td>"
            f"<td>{renew_label(r)}</td></tr>")
    stat_opts = {'': 'הכל', **store.STATUSES, **SUMMARY_FILTERS}
    nav = ''
    pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    base = urllib.parse.urlencode({'q': term, 'status': status, 'sort': sort, 'dir': 'desc' if desc else 'asc'})
    ths = ''.join(
        f"<th><a href='/admin?{urllib.parse.urlencode({'q': term, 'status': status, 'sort': k, 'dir': 'asc' if k == sort and desc else ('desc' if k == sort else 'asc')})}'"
        f" style='color:inherit;text-decoration:none'>{E(title)}{(' ▼' if desc else ' ▲') if k == sort else ''}</a></th>"
        for k, (title, _) in LIST_SORTS.items())
    if pages > 1:
        nav = ' '.join(
            f"<a class='btn{'' if i == pg else ' btn2'}' href='/admin?{base}&p={i}'>{i}</a>"
            for i in range(max(1, pg - 5), min(pages, pg + 5) + 1))
    def link(key, text, n):
        sel = " style='font-weight:700;text-decoration:underline'" if key == status else ''
        return f"<a href='/admin?status={key}'{sel}>{E(text)}: {n}</a>"
    summary = ' · '.join([link('valid', 'בתוקף', sum(valid.values()))]
                         + [link('valid_' + k, store.PLANS[k], valid.get(k, 0)) for k in SUMMARY_PLANS]
                         + [link('expired', 'פג תוקף', n_expired), link('unstarted', 'לא התחילו ניסיון', n_unstarted)])
    return page('מנויים', f"""<div class="card"><form class="row" method="get" action="/admin">
<label>חיפוש (שם / טלפון)<input name="q" value="{E(term)}"></label>
<label>סטטוס<select name="status">{options(stat_opts, status)}</select></label>
<button>חיפוש</button><a class="btn btn2" href="/admin/new">+ מנוי חדש</a></form>
<p class="muted">{total} תוצאות · {summary}</p></div>
<div class="wrap"><table data-server-sort><tr>{ths}</tr>{''.join(trs)}</table></div><p>{nav}</p>""")


def new_page(cfg, msg=None, err=None, values=None):
    return page('מנוי חדש', f"""<div class="card"><h2>מנוי חדש</h2>
<form method="post" action="/admin/new">{hidden(cfg)}{sub_form(cfg, values)}
<p class="muted">אם לא מילאת תוקף: ניסיון = {int(cfg.get('trial_days', 7))} ימים, חודשי = חודש, שנתי = שנה, חינם = ללא תוקף.</p>
<button>שמירה</button></form></div>""", msg, err)


def fmt_dur(seconds):
    if seconds is None:
        return ''
    s = max(0, int(seconds))
    return f'{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}' if s >= 3600 else f'{s // 60}:{s % 60:02d}'


SESSION_HEAD = ('<tr><th>התחלה</th><th>סיום</th><th>משך השיחה</th><th>מתוכה ניטור</th><th>מנוי</th><th>מטלפון</th>'
                '<th>שלוחה</th><th>התראות ל</th><th>מצב</th></tr>')
MODE_NAMES = {'activate': 'הפעלה', 'listen': 'האזנה', 'menu': 'תפריט', 'account': 'מנוי', 'alert': 'שיחת התראה',
              'history': 'רעשים', 'info': 'הסבר', 'message': 'הודעה', 'voicemail': 'תא קולי', 'remote': 'שליטה מרחוק',
              'stop': 'הפסקת התראות', 'verify': 'אימות', 'phones': 'מספרים', 'parent': 'הורה', 'pay': 'תשלום'}


def session_row(r, now=None):
    """One call: start, end, call length and monitoring time (still running: so far, in bold)."""
    now = now or time.time()
    live = r['ended'] is None
    end = now if live else r['ended']
    total = int(end - r['started']) if r['started'] else 0
    mon = int(end - r['mon_start']) if r['mon_start'] else 0
    b = (lambda x: f'<b>{x}</b>') if live else (lambda x: x)
    sub = f"<a href='/admin/sub/{r['subscriber_id']}'>#{r['subscriber_id']}</a>" if r['subscriber_id'] else ''
    return (f"<tr><td>{fmt_ts(r['started'])}</td><td>{'פעילה' if live else fmt_ts(r['ended'])}</td>"
            f"<td data-sort='{total}'>{b(fmt_dur(total)) if r['started'] else ''}</td>"
            f"<td data-sort='{mon}'>{b(fmt_dur(mon)) if r['mon_start'] else ''}</td>"
            f"<td>{sub}</td><td>{E(r['phone'] or '')}</td>"
            f"<td>{E(MODE_NAMES.get(r['mode'], r['mode'] or ''))}</td><td>{E(r['alert_phone'] or '')}</td>"
            f"<td>{E(r['status'] or '')}</td></tr>")


def monitor_settings_form(cfg, s):
    """The subscriber's noise sensitivity and time between alerts (also set by phone: account menu, key 9)."""
    default_th = int((cfg.get('monitor') or {}).get('threshold', 55))
    default_gap = int(float(cfg.get('alert_cooldown', 120)))
    th = {'': f'ברירת מחדל ({store.sensitivity_name(default_th)})',
          **{str(v): f'{n} (סף {v})' for v, n in store.SENSITIVITY.values()}}
    gap = {'': f'ברירת מחדל ({store.gap_name(default_gap)})', **{str(v): n for v, n in store.ALERT_GAPS.values()}}
    ring = {'': f'ברירת מחדל ({int(cfg.get("call_length", 25))} שניות)',
            **{str(v): f'{v} שניות' for v in store.RING_LENGTHS.values()}}
    default_secs = float((cfg.get('monitor') or {}).get('minDuration', 2))
    secs = {'': f'ברירת מחדל ({store.seconds_name(default_secs)})',
            **{str(v): store.seconds_name(v) for v in store.NOISE_SECONDS.values()}}
    cur_secs = str(int(s['noise_seconds'])) if s['noise_seconds'] else ''
    return (f'<form class="row" method="post" action="/admin/sub/{s["id"]}/action">{hidden(cfg)}'
            f'<label>רגישות לרעש<select name="noise_threshold">{options(th, str(s["noise_threshold"] or ""))}</select></label>'
            f'<label>התראה לכל היותר פעם ב<select name="alert_gap">{options(gap, str(s["alert_gap"] or ""))}</select></label>'
            f'<label>התראה על רעש שנמשך<select name="noise_seconds">{options(secs, cur_secs)}</select></label>'
            f'<label>שיחת התראה מצלצלת<select name="ring_seconds">{options(ring, str(s["ring_seconds"] or ""))}</select></label>'
            f'<button class="btn2" name="op" value="monitor_settings">שמירת הגדרות ניטור</button></form>')


def renew_card(cfg, s, act):
    """Saved card and automatic renewal: what will happen, and the button to cancel or restore it."""
    card = (f"כרטיס שמור {E(s['card_last'] or '????')} (הו\"ק {E(s['keva_id'])}"
            f"{', מוקפאת' if (s['keva_frozen'] or 0) > 0 else ''})") if s['keva_id'] else 'אין כרטיס שמור'
    if s['plan'] not in ('monthly', 'annual'):  # only monthly / annual plans renew; nothing to say about renewal
        how = {'prepaid': 'הלקוח טוען פיקדון בעצמו, ובכל טעינה בוחר כרטיס'}.get(s['plan'], '')
        return f'<p class="muted">{card}.{" " + how + "." if how else ""}</p>'
    if not s['keva_id']:
        card = 'אין כרטיס שמור: לא יחויב, ישלם בעצמו'
    form = lambda body: (f'<form method="post" action="/admin/sub/{s["id"]}/action" onsubmit="return confirm(\'בטוח?\')">'
                         f'{hidden(cfg)}<p>{body}</p></form>')
    if s['renew_off']:
        return form(f'<b class="exp">המנוי בוטל</b> ב-{fmt_ts(s["renew_off"])}: לא יחודש ולא יחויב, פעיל עד '
                    f'{fmt_date(s["expires"])}. {card}. {act("renew_on", "החזרת החידוש האוטומטי", "btn2")}')
    on = (cfg.get('payments') or {}).get('auto_renew')
    return form(f'חידוש אוטומטי {"פעיל" if on else "כבוי במערכת"}: חיוב ב-{fmt_date(s["expires"])}, '
                f'תזכורת יום לפני. {card}. {act("renew_off", "ביטול המנוי (בלי חיוב נוסף)", "danger")}')


def sub_link(sid, phone):
    return f"<a href='/admin/sub/{sid}'>#{sid} {E(phone or '')}</a>"


def referral_card(cfg, con, sid, act):
    """Who recommended the service to this subscriber, and the friends they brought."""
    r = con.execute('SELECT r.*, s.main_phone FROM referrals r JOIN subscribers s ON s.id=r.referrer_id '
                    'WHERE r.subscriber_id=?', (sid,)).fetchone()
    form = lambda body: f'<form class="row" method="post" action="/admin/sub/{sid}/action">{hidden(cfg)}{body}</form>'
    if not r:
        mine = form('<label>הומלץ על ידי (טלפון של מנוי)<input name="phone" inputmode="tel"></label>'
                    + act('add_referral', 'הוספה'))
    elif r['granted']:
        mine = f"<p>הומלץ על ידי {sub_link(r['referrer_id'], r['main_phone'])} · המתנה ניתנה {fmt_ts(r['granted'])}</p>"
    else:
        mine = form(f"<p>הומלץ על ידי {sub_link(r['referrer_id'], r['main_phone'])} · המתנה תינתן אחרי התשלום</p>"
                    + act('del_referral', 'הסרה', 'btn2'))
    n, given = con.execute('SELECT COUNT(*), COUNT(granted) FROM referrals WHERE referrer_id=?', (sid,)).fetchone()
    return f'<div class="card"><h3>חבר מביא חבר</h3>{mine}<p class="muted">חברים שהביא: {n} · מתנות שקיבל: {given}</p></div>'


def referrals_page(cfg, con):
    rows = con.execute('SELECT r.*, a.main_phone AS friend, b.main_phone AS referrer, b.status AS rstatus FROM referrals r '
                       'JOIN subscribers a ON a.id=r.subscriber_id JOIN subscribers b ON b.id=r.referrer_id '
                       'ORDER BY r.id DESC LIMIT 500').fetchall()
    total, given = con.execute('SELECT COUNT(*), COUNT(granted) FROM referrals').fetchone()

    def state(r):
        if r['granted']:
            return f"ניתנה {fmt_ts(r['granted'])}"
        if r['rstatus'] not in ('active', 'trial'):
            return 'ממתינה: הממליץ מבוטל או מושבת'
        return 'ממתינה לתשלום של החבר'
    trs = ''.join(f"<tr><td>{fmt_ts(r['created'])}</td><td>{sub_link(r['referrer_id'], r['referrer'])}</td>"
                  f"<td>{sub_link(r['subscriber_id'], r['friend'])}</td><td>{'ידני' if r['source'] == 'admin' else 'בטלפון'}</td>"
                  f"<td>{state(r)}</td></tr>" for r in rows)
    warn = ''.join(f'<p class="exp">{sub_link(sid, phone)} קיבל מתנה על {n} חברים ב-30 הימים האחרונים</p>'
                   for sid, phone, n in referral.many(con))
    return page('חבר מביא חבר', f"""<div class="card"><h2>חבר מביא חבר</h2>
<p>המבצע <b>{'פעיל' if referral.enabled(cfg) else 'כבוי'}</b> · המלצות: {total} · מתנות שניתנו: {given}</p>{warn}
<p class="muted">להוספת המלצה ידנית: פותחים את המנוי שהצטרף, וממלאים שם את הטלפון של הממליץ.</p>
<div class="wrap"><table><tr><th>זמן</th><th>הממליץ</th><th>החבר שהצטרף</th><th>איך נרשם</th><th>המתנה</th></tr>
{trs or '<tr><td colspan=5 class=muted>עוד אין המלצות</td></tr>'}</table></div></div>""")


def sub_page(cfg, con, sid, msg=None, err=None):
    s = con.execute('SELECT * FROM subscribers WHERE id=?', (sid,)).fetchone()
    if not s:
        return None
    phones = con.execute('SELECT * FROM phones WHERE subscriber_id=? ORDER BY id', (sid,)).fetchall()
    ph = ''.join(
        f"<tr><td>{E(p['phone'])}</td><td>{E(p['label'])}</td><td><form method='post' "
        f"action='/admin/sub/{sid}/action'>{hidden(cfg)}<input type='hidden' name='phone_id' value='{p['id']}'>"
        f"<button class='btn2' name='op' value='del_phone'>הסרה</button></form></td></tr>" for p in phones)
    sessions = con.execute('SELECT * FROM sessions WHERE subscriber_id=? ORDER BY started DESC LIMIT 30',
                           (sid,)).fetchall()
    alerts = con.execute('SELECT * FROM alerts WHERE subscriber_id=? ORDER BY id DESC LIMIT 10',
                         (sid,)).fetchall()
    ss = ''.join(session_row(r) for r in sessions)
    al = ''.join(f"<tr><td>{fmt_ts(r['created'])}</td><td>{E(r['kind'])}</td><td>{E(r['alert_phone'] or '')}</td>"
                 f"<td>{E(r['state'])}</td></tr>" for r in alerts)
    ver = con.execute('SELECT * FROM alert_phones WHERE subscriber_id=? ORDER BY verified DESC', (sid,)).fetchall()
    vr = ''.join(
        f"<tr><td>{E(v['phone'])}</td><td class='muted'>{fmt_ts(v['verified'])} · {E(v['method'])}</td><td><form method='post' "
        f"action='/admin/sub/{sid}/action'>{hidden(cfg)}<input type='hidden' name='phone' value='{E(v['phone'])}'>"
        f"<button class='btn2' name='op' value='del_alert'>הסרה</button></form></td></tr>" for v in ver)
    pays = con.execute('SELECT * FROM payments WHERE subscriber_id=? ORDER BY id DESC LIMIT 15', (sid,)).fetchall()
    py = ''.join(f"<tr><td>{fmt_ts(x['created'])}</td><td>{E(store.PLANS.get(x['plan'], x['plan'] or ''))}</td>"
                 f"<td>{x['amount'] or ''}</td><td>{E(x['source'])}</td><td>{E(x['confirm'] or '')}</td>"
                 f"<td>{fmt_date(x['paid_until'])}</td></tr>" for x in pays)
    billing = {'nedarim': 'נדרים פלוס דרך המערכת', 'legacy': 'רישומון'}.get(
        s['billing'] or ('legacy' if s['legacy_id'] else ''), s['billing'] or 'לא הוגדר')
    noise = con.execute('SELECT * FROM noise_events WHERE subscriber_id=? ORDER BY started DESC LIMIT 15', (sid,)).fetchall()
    nz = ''.join(f"<tr><td>{fmt_ts(n['started'])}</td><td>{int(round(n['noise_sec'] or 0))} שנ'</td>"
                 f"<td>{n['peak'] or ''}</td><td>{'יש הקלטה' if n['file_id'] else ''}</td></tr>" for n in noise)
    act = lambda op, label, cls='': (f"<button class='{cls}' name='op' value='{op}'>{label}</button>")
    return page(f"מנוי {sid}", f"""<div class="card"><h2>מנוי #{sid} {E(s['name'])}</h2>
<form method="post" action="/admin/sub/{sid}">{hidden(cfg)}{sub_form(cfg, s)}<p><button>שמירה</button></p></form></div>
<div class="card"><h3>פעולות</h3><form class="row" method="post" action="/admin/sub/{sid}/action">{hidden(cfg)}
{act('pay_month', 'שולם · הארכה בחודש')}{act('pay_year', 'שולם · הארכה בשנה')}
{act('trial', 'תקופת ניסיון')}{act('enable', 'הפעלה', 'btn2')}{act('disable', 'השבתה', 'btn2')}
{act('delete', 'מחיקה', 'danger')}</form>
{renew_card(cfg, s, act)}
{monitor_settings_form(cfg, s)}
<p class="muted">נוצר {fmt_ts(s['created'])} · עודכן {fmt_ts(s['updated'])}{' · מזהה רישומון ' + E(s['legacy_id']) if s['legacy_id'] else ''}</p></div>
<div class="card"><h3>טלפונים מורשים נוספים</h3><table>{ph or '<tr><td class=muted>אין</td></tr>'}</table>
<form class="row" method="post" action="/admin/sub/{sid}/action" style="margin-top:10px">{hidden(cfg)}
<label>טלפון<input name="phone" inputmode="tel"></label><label>תיאור<input name="label"></label>
<button name="op" value="add_phone">הוספה</button></form></div>
<div class="card"><h3>מספרים מאומתים לקבלת התראות</h3><table>{vr or '<tr><td class=muted>אין</td></tr>'}</table>
<form class="row" method="post" action="/admin/sub/{sid}/action" style="margin-top:10px">{hidden(cfg)}
<label>טלפון (אימות ידני על ידי המנהל)<input name="phone" inputmode="tel"></label>
<button name="op" value="add_alert">אימות והוספה</button></form></div>
<div class="card"><h3>פיקדון והתראות</h3><p>יתרת פיקדון: <b>{store.balance(s) / 100:.2f} ₪</b>
· סוג התראות: <b>{E(store.ALERT_MODES.get(s['alert_mode'] or cfg.get('alert_mode') or 'message', ''))}</b>{'' if s['alert_mode'] else ' (ברירת מחדל)'}</p>
<form class="row" method="post" action="/admin/sub/{sid}/action">{hidden(cfg)}
<label>סכום לטעינה / החזר (₪, מינוס להורדה)<input name="credit" inputmode="decimal"></label>
<button name="op" value="add_credit">עדכון יתרה</button>
<label>סוג התראות<select name="alert_mode">{options({'': 'ברירת מחדל', **store.ALERT_MODES}, s['alert_mode'] or '')}</select></label>
<button class="btn2" name="op" value="alert_mode">שמירת סוג</button></form></div>
{referral_card(cfg, con, sid, act)}
<div class="card"><h3>תשלומים</h3><p class="muted">גבייה: {E(billing)}{' · הוראת קבע ' + E(s['keva_id']) if s['keva_id'] else ''}</p>
<div class="wrap"><table><tr><th>זמן</th><th>מסלול</th><th>סכום</th><th>מקור</th><th>אישור</th><th>בתוקף עד</th></tr>{py}</table></div></div>
<div class="card"><h3>אירועי רעש אחרונים</h3><div class="wrap"><table><tr><th>זמן</th><th>משך</th><th>עוצמה</th><th></th></tr>{nz}</table></div></div>
<div class="card"><h3>שיחות אחרונות</h3><div class="wrap"><table>{SESSION_HEAD}{ss}</table></div></div>
<div class="card"><h3>התראות אחרונות</h3><div class="wrap"><table><tr><th>זמן</th><th>סוג</th><th>אל</th><th>מצב</th></tr>{al}</table></div></div>""",
                msg, err)


PAY_SOURCES = {'phone': 'אשראי בטלפון', 'keva': 'כרטיס שמור', 'nedarim': 'נדרים פלוס', 'admin': 'ידני'}
PAY_FAILS = {'payment_failed': 'אשראי בטלפון', 'keva_charge_failed': 'כרטיס שמור', 'keva_charge_unknown': 'כרטיס שמור',
             'renew_failed': 'חידוש אוטומטי'}


def payments_card(con):
    """Credit card transactions: successful payments, and attempts that failed."""
    rows = [(p['created'], p['subscriber_id'], p['main_phone'], PAY_SOURCES.get(p['source'], p['source']),
             store.PLANS.get(p['plan'], 'פיקדון' if p['plan'] == 'deposit' else p['plan'] or ''), p['amount'],
             {1: 'נפתח, ממתין לאישור', 2: 'לא אושר, בוטל'}.get(p['pending'], 'בוצע'), p['confirm'] or '', p['transaction_id'] or '',
             p['keva_id'] or '')
            for p in con.execute('SELECT p.*, s.main_phone FROM payments p LEFT JOIN subscribers s '
                                 'ON s.id=p.subscriber_id ORDER BY p.id DESC LIMIT 200')]
    for a in con.execute(f"SELECT * FROM audit WHERE action IN ({','.join('?' * len(PAY_FAILS))}) "
                         'ORDER BY id DESC LIMIT 100', list(PAY_FAILS)):
        d = json.loads(a['details'] or '{}')
        sub = con.execute('SELECT main_phone FROM subscribers WHERE id=?', (d.get('id'),)).fetchone()
        rows.append((a['ts'], d.get('id'), sub['main_phone'] if sub else '', PAY_FAILS[a['action']],
                     store.PLANS.get(d.get('plan'), d.get('plan') or ''), d.get('amount'),
                     'לא ידוע' if a['action'] == 'keva_charge_unknown' else 'נכשל',
                     str(d.get('message') or d.get('status') or d.get('error') or '')[:60], '', ''))
    rows.sort(key=lambda r: r[0] or 0, reverse=True)
    trs = ''.join(
        f"<tr><td>{fmt_ts(ts)}</td><td>{('<a href=/admin/sub/' + str(sid) + '>#' + str(sid) + '</a>') if sid else ''}</td>"
        f"<td>{E(phone or '')}</td><td>{E(src)}</td><td>{E(plan)}</td>"
        f"<td>{'' if amount is None else E(('%.2f' % float(amount)).rstrip('0').rstrip('.')) + ' ₪'}</td>"
        f"<td class='{'' if st == 'בוצע' else 'exp'}'>{E(st)}</td><td>{E(conf)}</td><td>{E(tx)}</td><td>{E(keva)}</td></tr>"
        for ts, sid, phone, src, plan, amount, st, conf, tx, keva in rows[:200])
    total = sum(float(r[5] or 0) for r in rows if r[6] == 'בוצע')
    return f"""<div class="card"><h3>עסקאות אשראי</h3><p class="muted">סה"כ שבוצעו: {E(('%.2f' % total).rstrip('0').rstrip('.'))} ₪</p>
<div class="wrap"><table><tr><th>זמן</th><th>מנוי</th><th>טלפון</th><th>דרך</th><th>סוג</th><th>סכום</th><th>מצב</th>
<th>אישור / סיבה</th><th>עסקה</th><th>הו"ק</th></tr>{trs}</table></div></div>"""


HE_MONTHS = ['ינואר', 'פברואר', 'מרץ', 'אפריל', 'מאי', 'יוני', 'יולי', 'אוגוסט', 'ספטמבר', 'אוקטובר', 'נובמבר',
             'דצמבר']


def money(x):
    return E(('%.2f' % float(x or 0)).rstrip('0').rstrip('.')) + ' ₪'


def monthly_summary(con):
    """Successful payments per calendar month (Israel time): count and amount by kind, and the total.
    Phone payments still waiting for the Nedarim charge (pending=1) are shown apart, not in the total;
    cancelled ones (pending=2) are left out."""
    months = {}
    for p in con.execute('SELECT plan, source, amount, pending, created FROM payments'):
        lt = time.localtime(p['created'])
        m = months.setdefault((lt.tm_year, lt.tm_mon), {'monthly': [0, 0.0], 'annual': [0, 0.0], 'deposit': [0, 0.0],
                                                          'other': [0, 0.0], 'waiting': [0, 0.0]})
        if p['pending'] == 2:
            continue
        key = 'waiting' if p['pending'] == 1 else p['plan'] if p['plan'] in ('monthly', 'annual', 'deposit') else 'other'
        m[key][0] += 1
        m[key][1] += float(p['amount'] or 0)

    def cell(c):
        return f"<td>{money(c[1])}<span class='muted'> ({c[0]})</span></td>" if c[0] else '<td class="muted">—</td>'
    trs, year_tot = [], {}
    for (y, mo), m in sorted(months.items(), reverse=True):
        total = sum(m[k][1] for k in ('monthly', 'annual', 'deposit', 'other'))
        count = sum(m[k][0] for k in ('monthly', 'annual', 'deposit', 'other'))
        year_tot[y] = year_tot.get(y, 0.0) + total
        trs.append(f"<tr><td>{HE_MONTHS[mo - 1]} {y}</td>{cell(m['monthly'])}{cell(m['annual'])}{cell(m['deposit'])}"
                   f"{cell(m['other'])}<td><b>{money(total)}</b><span class='muted'> ({count})</span></td>"
                   f"{cell(m['waiting'])}</tr>")
    years = ' · '.join(f'{y}: {money(t)}' for y, t in sorted(year_tot.items(), reverse=True))
    return f"""<div class="card"><h3>סיכום תשלומים חודשי</h3>
<p class="muted">תשלומים שבוצעו בכל חודש. בסוגריים: מספר התשלומים. "ממתין" = תשלום בטלפון שעוד לא נראה בנדרים פלוס,
ולא נכלל בסה"כ. תשלומים שבוטלו לא נספרים.</p>
<p><b>סה"כ לפי שנה:</b> {years or '—'}</p>
<div class="wrap"><table><tr><th>חודש</th><th>מנוי חודשי</th><th>מנוי שנתי</th><th>פיקדון</th><th>אחר</th>
<th>סה"כ</th><th>ממתין</th></tr>{''.join(trs) or '<tr><td colspan=7 class=muted>אין תשלומים</td></tr>'}</table></div></div>"""


HANDLING_CHOICES = ['חדש', 'בטיפול', 'ממתין לחזרה', 'טופל']


def message_row(cfg, m):
    """One customer-service message: details, a handling note the admin can edit, and delete."""
    sub = f"<a href=/admin/sub/{m['subscriber_id']}>#{m['subscriber_id']}</a>" if m['subscriber_id'] else ''
    play = f"<a href=/admin/msg/{m['id']}.mp3>האזנה</a>" if m['file_id'] else ''
    hand = (f"<form class='row' method='post' action='/admin/msg/{m['id']}/handling'>{hidden(cfg)}"
            f"<input name='handling' list='handling-choices' value='{E(m['handling'] or '')}' placeholder='מצב הטיפול'"
            f" maxlength='200'><button class='btn2'>שמירה</button></form>")
    dele = (f"<form method='post' action='/admin/msg/{m['id']}/delete' "
            f"onsubmit=\"return confirm('למחוק את ההודעה? היא תימחק גם מטכנוליין')\">{hidden(cfg)}"
            f"<button class='danger'>מחיקה</button></form>")
    return (f"<tr><td>{fmt_ts(m['created'])}</td><td>{E(m['phone'] or '')}</td><td>{sub}</td>"
            f"<td>{int(m['duration'] or 0)} שנ'</td><td>{E(m['state'])}</td><td>{hand}</td><td>{play}</td>"
            f"<td>{dele}</td></tr>")


def activity_page(cfg, con, msg=None, err=None):
    live = con.execute("SELECT x.*, s.name, s.main_phone FROM sessions x LEFT JOIN subscribers s ON s.id=x.subscriber_id "
                       "WHERE x.ended IS NULL AND (x.mon_start IS NOT NULL OR x.started>?) "
                       "ORDER BY x.started DESC LIMIT 100",
                       (time.time() - store.STALE_SESSION_HOURS * 3600,)).fetchall()
    alerts = con.execute("SELECT a.*, s.main_phone FROM alerts a LEFT JOIN subscribers s ON s.id=a.subscriber_id "
                         "ORDER BY a.id DESC LIMIT 100").fetchall()
    msgs = con.execute("SELECT * FROM messages ORDER BY id DESC LIMIT 50").fetchall()
    ms = ''.join(message_row(cfg, m) for m in msgs)
    lv = ''.join(session_row(r) for r in live)
    recent = con.execute('SELECT * FROM sessions WHERE ended IS NOT NULL ORDER BY started DESC LIMIT 200').fetchall()
    rc = ''.join(session_row(r) for r in recent)
    al = ''.join(f"<tr><td>{fmt_ts(r['created'])}</td><td><a href='/admin/sub/{r['subscriber_id']}'>{E(r['main_phone'] or '')}</a></td>"
                 f"<td>{E(r['kind'])}</td><td>{E(r['alert_phone'] or '')}</td><td>{E(r['state'])}</td>"
                 f"<td class='muted'>{E((r['result'] or '')[:120])}</td></tr>" for r in alerts)
    return page('פעילות', f"""<div class="card"><h3>ניטורים ושיחות פתוחים</h3><div class="wrap"><table>{SESSION_HEAD}{lv}</table></div></div>
{monthly_summary(con)}
{payments_card(con)}
<div class="card"><h3>הודעות לשירות הלקוחות</h3><div class="wrap"><table><tr><th>זמן</th><th>מטלפון</th><th>מנוי</th>
<th>אורך</th><th>מצב שליחה</th><th>מצב הטיפול</th><th></th><th></th></tr>{ms}</table></div>
<datalist id="handling-choices">{''.join(f'<option value="{E(c)}">' for c in HANDLING_CHOICES)}</datalist></div>
<div class="card"><h3>היסטוריית שיחות</h3><p class="muted">200 השיחות האחרונות שהסתיימו</p>
<div class="wrap"><table>{SESSION_HEAD}{rc}</table></div></div>
<div class="card"><h3>התראות אחרונות</h3><div class="wrap"><table><tr><th>זמן</th><th>מנוי</th><th>סוג</th><th>אל</th>
<th>מצב</th><th>תשובה</th></tr>{al}</table></div></div>""", msg, err)


def import_page(cfg, msg=None, err=None):
    return page('ייבוא', f"""<div class="card"><h2>ייבוא מרישומון</h2>
<p>ייצא מרישומון לאקסל וטען כאן. קודם טבלת <b>מנויים</b>, אחר כך טבלת <b>מספרי משנה</b>.
עמודות של כרטיסי אשראי לא נקראות ולא נשמרות. ייבוא חוזר מעדכן מנויים קיימים ולא יוצר כפילויות.</p>
<form method="post" action="/admin/import" enctype="multipart/form-data" class="row">{hidden(cfg)}
<label>סוג הקובץ<select name="kind"><option value="subs">מנויים</option><option value="phones">מספרי משנה</option></select></label>
<label>קובץ (xlsx / xls / csv)<input type="file" name="file" required></label><button>ייבוא</button></form></div>""",
                msg, err)


def export_csv(con):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(['id', 'name', 'main_phone', 'extra_phones', 'plan', 'status', 'amount', 'expires',
                'next_charge', 'alert_phone', 'notes', 'legacy_id'])
    for r in con.execute('SELECT * FROM subscribers ORDER BY id'):
        extra = ' '.join(p[0] for p in con.execute('SELECT phone FROM phones WHERE subscriber_id=?', (r['id'],)))
        w.writerow([r['id'], r['name'], r['main_phone'], extra, r['plan'], r['status'], r['amount'] or '',
                    r['expires'] or '', r['next_charge'] or '', r['alert_phone'] or '', r['notes'], r['legacy_id'] or ''])
    return ('﻿' + out.getvalue()).encode('utf-8')


# ---------- form handling ----------

def parse_form(headers, body):
    ctype = headers.get('Content-Type', '')
    if ctype.startswith('multipart/form-data'):
        msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b'Content-Type: ' + ctype.encode() + b'\r\n\r\n' + body)
        fields, files = {}, {}
        for part in msg.iter_parts():
            name = part.get_param('name', header='content-disposition')
            fname = part.get_param('filename', header='content-disposition')
            payload = part.get_payload(decode=True) or b''
            if fname is not None:
                files[name] = (fname, payload)
            else:
                fields[name] = payload.decode('utf-8', 'replace')
        return fields, files
    return {k: v[-1] for k, v in urllib.parse.parse_qs(body.decode('utf-8', 'replace'),
                                                        keep_blank_values=True).items()}, {}


def form_fields(f):
    amount = (f.get('amount') or '').strip()
    try:
        amount = float(amount) if amount else None
    except ValueError:
        raise ValueError('סכום לא תקין')
    plan = f.get('plan') if f.get('plan') in store.PLANS else 'monthly'
    status = f.get('status') if f.get('status') in store.STATUSES else 'active'
    return dict(name=(f.get('name') or '').strip(), main_phone=f.get('main_phone', ''), plan=plan, status=status,
                amount=amount, expires=store.parse_date(f.get('expires')),
                next_charge=store.parse_date(f.get('next_charge')),
                alert_phone=(f.get('alert_phone') or '').strip() or None, notes=(f.get('notes') or '').strip())


def default_expiry(cfg, plan, day):
    if plan == 'trial':
        return (day + datetime.timedelta(days=int(cfg.get('trial_days', 7)))).isoformat()
    if plan == 'monthly':
        return store.add_months(day, 1).isoformat()
    if plan == 'annual':
        return store.add_months(day, 12).isoformat()
    return None


def handle(cfg, con, method, path, query, headers, body, day):
    """Return (status, content_type, bytes, extra_headers)."""
    html_ok = lambda s: (200, 'text/html; charset=utf-8', s.encode(), {})
    redirect = lambda loc: (303, 'text/plain', b'', {'Location': loc})
    q = urllib.parse.parse_qs(query)
    parts = [p for p in path.split('/') if p][1:]  # strip 'admin'

    if method == 'POST':
        f, files = parse_form(headers, body)
        if not hmac.compare_digest(f.get('csrf', ''), csrf_token(cfg)):
            return 403, 'text/plain', b'bad csrf', {}
    if not parts:
        return html_ok(list_page(cfg, con, q, day))
    if parts == ['referrals']:
        return html_ok(referrals_page(cfg, con))
    if parts == ['new']:
        if method == 'GET':
            return html_ok(new_page(cfg))
        try:
            vals = form_fields(f)
            if not vals['expires']:
                vals['expires'] = default_expiry(cfg, vals['plan'], day)
            if vals['plan'] == 'trial':
                vals['status'] = 'trial'
            with con:
                sid = store.create_subscriber(con, **vals)
        except ValueError as e:
            return html_ok(new_page(cfg, err=str(e)))
        return redirect(f'/admin/sub/{sid}?m=created')
    if parts == ['activity']:
        m = {'deleted': 'ההודעה נמחקה', 'saved': 'מצב הטיפול נשמר'}.get(q.get('m', [''])[0])
        return html_ok(activity_page(cfg, con, msg=m))
    if (method == 'POST' and len(parts) == 3 and parts[0] == 'msg' and parts[1].isdigit()
            and parts[2] in ('handling', 'delete')):
        m = con.execute('SELECT * FROM messages WHERE id=?', (int(parts[1]),)).fetchone()
        if not m:
            return 404, 'text/plain', b'not found', {}
        if parts[2] == 'handling':
            text = (f.get('handling') or '').strip()[:200] or None
            with con:
                con.execute('UPDATE messages SET handling=? WHERE id=?', (text, m['id']))
                store.audit(con, 'message_handling', {'id': m['id'], 'handling': text})
            return redirect('/admin/activity?m=saved')
        import core
        try:
            n = core.delete_message_files(cfg, m)
        except Exception as e:
            return html_ok(activity_page(cfg, con, err=f'המחיקה מטכנוליין נכשלה, ההודעה לא נמחקה: {e}'))
        with con:
            con.execute('DELETE FROM messages WHERE id=?', (m['id'],))
            store.audit(con, 'message_delete', {'id': m['id'], 'phone': m['phone'], 'created': m['created'],
                                                'technoline_files': n})
        return redirect('/admin/activity?m=deleted')
    if len(parts) == 2 and parts[0] == 'msg' and parts[1].endswith('.mp3') and parts[1][:-4].isdigit():
        m = con.execute('SELECT * FROM messages WHERE id=?', (int(parts[1][:-4]),)).fetchone()
        if not m or not m['file_id']:
            return 404, 'text/plain', b'not found', {}
        import core
        try:
            audio = core.fetch_recording(cfg, m['file_id'])
        except Exception as e:
            return 502, 'text/plain; charset=utf-8', f'ההורדה נכשלה: {e}'.encode(), {}
        return 200, 'audio/mpeg', audio, {}
    if parts == ['export.csv']:
        return 200, 'text/csv; charset=utf-8', export_csv(con), {
            'Content-Disposition': f'attachment; filename="shmartphone-{day.isoformat()}.csv"'}
    if parts == ['import']:
        if method == 'GET':
            return html_ok(import_page(cfg))
        fname, data = files.get('file', ('', b''))
        if not data:
            return html_ok(import_page(cfg, err='לא נבחר קובץ'))
        try:
            rows = importer.read_table(data, fname)
            with con:
                if f.get('kind') == 'phones':
                    st = importer.import_phones(con, rows, int(cfg.get('max_extra_phones', 5)))
                    msg = f"נוספו {st['created']} טלפונים, {st['existing']} כבר קיימים, {st['skipped']} דולגו"
                else:
                    st = importer.import_subscribers(con, rows)
                    msg = f"נוצרו {st['created']} מנויים, עודכנו {st['updated']}, דולגו {st['skipped']}"
                store.audit(con, 'import', {'kind': f.get('kind'), 'file': fname, **{k: v for k, v in st.items() if k != 'errors'}})
        except Exception as e:
            return html_ok(import_page(cfg, err=f'הייבוא נכשל: {e}'))
        errs = st['errors']
        return html_ok(import_page(cfg, msg=msg, err=(f'{len(errs)} שגיאות: ' + ' | '.join(errs[:30])) if errs else None))
    if parts[0] == 'sub' and len(parts) >= 2 and parts[1].isdigit():
        sid = int(parts[1])
        if not con.execute('SELECT 1 FROM subscribers WHERE id=?', (sid,)).fetchone():
            return 404, 'text/plain', 'not found'.encode(), {}
        if method == 'GET':
            m = {'created': 'המנוי נוצר', 'saved': 'נשמר', 'done': 'בוצע'}.get(q.get('m', [''])[0])
            return html_ok(sub_page(cfg, con, sid, msg=m))
        try:
            with con:
                if len(parts) == 2:
                    store.update_subscriber(con, sid, **form_fields(f))
                    return redirect(f'/admin/sub/{sid}?m=saved')
                op = f.get('op')
                if op == 'pay_month':
                    store.extend(con, sid, 1, day)
                elif op == 'pay_year':
                    store.extend(con, sid, 12, day)
                elif op == 'trial':
                    store.update_subscriber(con, sid, status='trial', plan='trial',
                                            expires=default_expiry(cfg, 'trial', day))
                elif op == 'monitor_settings':
                    th, gap, secs, ring = (f.get(k) or '' for k in ('noise_threshold', 'alert_gap', 'noise_seconds',
                                                                    'ring_seconds'))
                    num = lambda v: int(v) if v.isdigit() else None
                    con.execute('UPDATE subscribers SET noise_threshold=?, alert_gap=?, noise_seconds=?, ring_seconds=? '
                                'WHERE id=?', (num(th), num(gap), num(secs), num(ring), sid))
                    store.audit(con, 'monitor_settings', {'id': sid, 'threshold': th, 'gap': gap, 'seconds': secs, 'ring': ring,
                                                          'by': 'admin'})
                elif op in ('renew_off', 'renew_on'):
                    store.set_renew(con, sid, op == 'renew_on', 'admin')
                elif op == 'enable':
                    store.update_subscriber(con, sid, status='active')
                elif op == 'disable':
                    store.update_subscriber(con, sid, status='disabled')
                elif op == 'delete':
                    store.delete_subscriber(con, sid)
                    return redirect('/admin')
                elif op == 'add_credit':
                    try:
                        shekels = float((f.get('credit') or '').strip())
                    except ValueError:
                        raise ValueError('סכום לא תקין')
                    if shekels > 0:
                        store.add_credit(con, sid, round(shekels * 100), source='admin', amount=shekels,
                                         note='טעינה ידנית')
                    elif shekels < 0:
                        con.execute('UPDATE subscribers SET balance=COALESCE(balance,0)+? WHERE id=?',
                                    (round(shekels * 100), sid))
                        store.audit(con, 'balance_adjust', {'id': sid, 'agorot': round(shekels * 100)})
                elif op == 'alert_mode':
                    m = f.get('alert_mode') or None
                    if m and m not in store.ALERT_MODES:
                        raise ValueError('סוג התראות לא תקין')
                    con.execute('UPDATE subscribers SET alert_mode=? WHERE id=?', (m, sid))
                    store.audit(con, 'alert_mode', {'id': sid, 'mode': m, 'by': 'admin'})
                elif op == 'add_phone':
                    store.add_phone(con, sid, f.get('phone', ''), f.get('label', ''),
                                    int(cfg.get('max_extra_phones', 5)))
                elif op == 'add_referral':
                    referral.add(con, sid, f.get('phone', ''), 'admin')
                elif op == 'del_referral':
                    con.execute('DELETE FROM referrals WHERE subscriber_id=? AND granted IS NULL', (sid,))
                    store.audit(con, 'referral_remove', {'id': sid, 'by': 'admin'})
                elif op == 'del_phone':
                    store.remove_phone(con, sid, int(f.get('phone_id', 0)))
                elif op == 'add_alert':
                    p = store.norm_phone(f.get('phone', ''))
                    if not store.valid_phone(p):
                        raise ValueError('מספר טלפון לא תקין')
                    store.add_verified(con, sid, p, 'admin')
                elif op == 'del_alert':
                    store.remove_verified(con, sid, store.norm_phone(f.get('phone', '')))
                else:
                    return 400, 'text/plain', b'bad op', {}
        except ValueError as e:
            return html_ok(sub_page(cfg, con, sid, err=str(e)))
        return redirect(f'/admin/sub/{sid}?m=done')
    return 404, 'text/plain', b'not found', {}
