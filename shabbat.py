"""No calls on the system's own initiative, and no card charges, on Shabbat and Jewish holidays (as kept in Israel).

From 15:00 on the eve (before the earliest candle lighting) to 21:30 on the last day (after the latest end), all year.
Holidays: Rosh Hashana (2 days), Yom Kippur, first day of Sukkot, Shemini Atzeret, first and seventh day of Pesach,
Shavuot - computed for every year. Intermediate days, Hanukkah and Purim are ordinary days.
What a user asked for keeps working: alerts from a room being monitored, number verification, calling the room back.
Off with "shabbat_quiet": false in app.json.
"""
import datetime
import functools
import time

HELD_KINDS = ('renew_notice', 'payment_notice', 'referral_notice', 'message')  # wait in the queue until it is over
DAY = datetime.timedelta(days=1)
DAY_NAMES = ['שני', 'שלישי', 'רביעי', 'חמישי', 'שישי', 'שבת', 'ראשון']


def _elapsed(year):
    """Days from the calendar's epoch to the new year of a Hebrew year, by its mean new moon (before corrections)."""
    months = (235 * year - 234) // 19
    parts = 12084 + 13753 * months
    day = 29 * months + parts // 25920
    return day + 1 if 3 * (day + 1) % 7 < 3 else day


def rosh_hashana(gyear):
    """The first day of Rosh Hashana that falls in this Gregorian year."""
    y = gyear + 3761
    before, this, after = _elapsed(y - 1), _elapsed(y), _elapsed(y + 1)
    fix = 2 if after - this == 356 else 1 if this - before == 382 else 0
    return datetime.date.fromordinal(this + fix - 1373427)


@functools.lru_cache(maxsize=16)
def holidays(gyear):
    rh = rosh_hashana(gyear)
    pesach = rh - 163 * DAY  # always 163 days before the next Rosh Hashana
    return frozenset([rh, rh + DAY, rh + 9 * DAY, rh + 14 * DAY, rh + 21 * DAY, pesach, pesach + 6 * DAY, pesach + 50 * DAY])


def rest_day(day):
    return day.weekday() == 5 or day in holidays(day.year)


def on(cfg):
    return cfg.get('shabbat_quiet', True) is not False


def quiet(cfg, now=None):
    if not on(cfg):
        return False
    t = datetime.datetime.fromtimestamp(now or time.time())
    today, tomorrow = rest_day(t.date()), rest_day(t.date() + DAY)
    if today:
        return tomorrow or (t.hour, t.minute) < (21, 30)
    return tomorrow and t.hour >= 15


def work_day(cfg, day, step):
    """`day` itself, or the nearest day before (step -1) / after (step 1) it that is not Shabbat or a holiday."""
    while on(cfg) and rest_day(day):
        day += step * DAY
    return day


def charge_day(cfg, expires):
    """The day a subscription paid until `expires` is renewed: before Shabbat / the holiday, when it ends on one."""
    return work_day(cfg, datetime.date.fromisoformat(expires), -1)


def reminder_day(cfg, expires):
    """The last ordinary day before the charge."""
    return work_day(cfg, charge_day(cfg, expires) - DAY, -1)


def next_charge_words(cfg, day):
    """When a reminder heard on `day` is followed by the charge: tomorrow, or the day after Shabbat / the holiday."""
    nxt = work_day(cfg, day + DAY, 1)
    return 'מחר' if nxt == day + DAY else 'ביום ' + DAY_NAMES[nxt.weekday()]
