"""A timeline patched with old frames stays in time order.

STALE_HOURS (8) is twice the slot spacing, so the nearest published frame to a
slot can be newer than what the next slot traced. The validator then rejects
the whole product: 7 runs between 2026-11-23 and 2026-12-18.
"""

import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from ..cli import _plan_slots, _reuse_candidate
from ..config import GONG_TOLERANCE_HOURS
from ..io_utils import iso_z, unix_s
from ..pfss.timeline import Slot

T0 = datetime(2026, 12, 18, tzinfo=timezone.utc)


def _h(x):
    return T0 + timedelta(hours=x)


def _pub(*hours):
    return {"frames": [{"mag_unix": unix_s(_h(h)), "url": "f.bin"}
                       for h in hours]}


def _build(slot_hours, own):
    slots, traced = [], {}
    for i, h in enumerate(slot_hours):
        s = Slot(index=i, target=_h(h))
        if i in own:
            s.gong_key = "k{0}".format(i)
            traced[s.gong_key] = SimpleNamespace(mag_iso=iso_z(_h(own[i])))
        slots.append(s)
    return slots, traced


def _times(plan):
    return [unix_s(datetime.strptime(p["traced"].mag_iso, "%Y-%m-%dT%H:%M:%SZ")
                   .replace(tzinfo=timezone.utc)) if p["traced"]
            else p["reused"]["mag_unix"] for p in plan]


def test_the_failure_this_fixes():
    # Slot 1 (4 h) has no magnetogram; slot 2 (8 h) traced one from 5.5 h.
    # The nearest old frame to 4 h is at 6 h, which is newer than slot 2's.
    man = _pub(1, 6)
    assert _reuse_candidate(man, _h(4))["mag_unix"] == unix_s(_h(6))
    slots, traced = _build([0, 4, 8], {0: 0.5, 2: 5.5})
    plan = _plan_slots(slots, traced, man, True)
    assert _times(plan) == [unix_s(_h(h)) for h in (0.5, 1, 5.5)]


def test_a_slot_with_nothing_in_order_is_dropped():
    slots, traced = _build([0, 4, 8], {0: 2.5, 2: 5.5})
    plan = _plan_slots(slots, traced, _pub(1, 6), True)
    assert [p["slot"].index for p in plan] == [0, 2]


def test_no_reuse_across_a_seed_set_change():
    slots, traced = _build([0, 4, 8], {0: 0.5, 2: 7})
    assert len(_plan_slots(slots, traced, _pub(4), False)) == 2


def test_every_gap_pattern_comes_out_in_order():
    rng = random.Random(7)
    hours = [4 * i for i in range(19)]
    tol = GONG_TOLERANCE_HOURS
    reused = 0
    for _ in range(2000):
        pool = sorted(rng.uniform(-tol, 72 + tol) for _ in range(30))
        own = {}
        for i, h in enumerate(hours):
            near = min(pool, key=lambda p: abs(p - h))
            if abs(near - h) <= tol and rng.random() < 0.6:
                own[i] = near
        man = _pub(*[h - 4 * rng.randint(0, 3) + rng.uniform(-tol, tol)
                     for h in hours])
        slots, traced = _build(hours, own)
        plan = _plan_slots(slots, traced, man, True)
        t = _times(plan)
        assert t == sorted(t)
        assert sum(p["traced"] is not None for p in plan) == len(own)
        reused += sum(p["reused"] is not None for p in plan)
    assert reused > 1000          # the test exercised reuse, not just tracing
