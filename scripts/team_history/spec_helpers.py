"""Tiny constructors that keep the profile data readable."""


def M(name, generic, dose, times, days=None, food=None, action="start", prn=False, note=None):
    """One medicine line of a consult. days=None means ongoing (the prescription is written for 90 days and renewed at the next visit)."""
    return dict(name=name, generic=generic, dose_text=dose, times=times, duration_days=days, food=food, action=action, prn=prn, instructions=note)


def STOP(name, generic):
    return dict(name=name, generic=generic, dose_text=None, times=[], duration_days=None, food=None, action="stop", prn=False, instructions=None)


def C(m, by, cs, dx, meds, adv, tests=(), fu=None, **kw):
    """One consult: m months ago, by 0 (primary doctor) or 1 (second doctor), complaints, diagnosis, medicines, advice, tests, follow up days."""
    return dict(m=m, by=by, cs=list(cs), dx=list(dx), meds=list(meds), adv=list(adv), tests=list(tests), fu=fu, **kw)


def T(analyte, unit, lo, hi, wp, sd=0.0, dec=1):
    """A lab track: waypoints (months ago, value), noise, decimals."""
    return dict(analyte=analyte, unit=unit, lo=lo, hi=hi, wp=wp, sd=sd, dec=dec)


def P(name, every, offset, tracks, ovr=None):
    """A lab panel drawn every `every` months starting `offset` months ago. ovr: {draw index: {analyte: value}} for hand placed values."""
    return dict(name=name, every=every, offset=offset, tracks=tracks, ovr=ovr or {})
