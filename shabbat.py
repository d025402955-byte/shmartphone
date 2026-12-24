"""No calls on the system's own initiative, and no card charges, on Shabbat.

From Friday 15:00 (before the earliest candle lighting) to Saturday 21:30 (after the latest end of Shabbat), all year.
What a user asked for keeps working: alerts from a room being monitored, number verification, calling the room back.
Off with "shabbat_quiet": false in app.json. Holidays are not covered.
"""
import datetime
import time

HELD_KINDS = ('renew_notice', 'payment_notice', 'referral_notice', 'message')  # wait in the queue until it is over


def on(cfg):
    return cfg.get('shabbat_quiet', True) is not False


def quiet(cfg, now=None):
    t = time.localtime(now or time.time())
    return on(cfg) and ((t.tm_wday == 4 and t.tm_hour >= 15) or
                        (t.tm_wday == 5 and (t.tm_hour, t.tm_min) < (21, 30)))


def charge_day(cfg, expires):
    """The day a subscription paid until `expires` is renewed: a Saturday's is charged on Friday."""
    day = datetime.date.fromisoformat(expires)
    return day - datetime.timedelta(days=1) if on(cfg) and day.weekday() == 5 else day


def reminder_day(cfg, expires):
    """The day before the charge; before a Sunday charge it is Friday."""
    day = charge_day(cfg, expires) - datetime.timedelta(days=1)
    return day - datetime.timedelta(days=1) if on(cfg) and day.weekday() == 5 else day
