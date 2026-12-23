"""Command-line entry point: ``python -m pipeline <subcommand>``.

Subcommands
-----------
``all``            pfss + ephem + regions + stats (+ texture with
                   ``--with-texture``) + index.json
``pfss``           field-line frames only
``ephem``          spacecraft ephemerides only
``regions``        active-region table only
``stats``          activity digest only
``texture``        AIA Carrington texture only (patches index.json in place)
``validate``       check a data tree (``--root DIR`` or ``--url BASE``)
``plan``           print the 13-slot table without computing anything
``probe-sources``  one-shot upstream health check

Failure policy (from the plan, implemented in :func:`run_pfss`)
--------------------------------------------------------------
* a slot with no GONG file within 3 h reuses the previously published frame if
  its magnetogram is within 8 h of the slot target (frame ``reused: true``,
  manifest ``status: degraded``);
* reusing anything forces this run to adopt the PREVIOUS vertex plan, read back
  out of the published ``topology.bin`` -- otherwise the reused frame's vertex
  count would disagree with the new frames' and the morph would read across
  line boundaries;
* fewer than 6 usable slots -> ``pfss/`` is not written at all, ``index.json``
  reports ``stale``, and the previously published frames keep being served;
* SRS down -> the frozen seed arrays are reloaded from the seed cache;
* Horizons down -> the previous ``spacecraft.json`` is left in place, marked
  stale;
* the texture is a SOFT failure inside ``all``: it never changes the exit code,
  because a non-zero exit fails the CI step and would stop the publish, taking
  the freshly traced field lines down with a decorative product.  The previous
  JPEG and texture.json keep being served and the index entry goes stale.

Pre-promote validation
----------------------
Before ``all`` promotes anything it validates the staged tree PRODUCT BY
PRODUCT against a staging-over-published overlay (``validate.overlay_tree``),
and rolls back only the products that failed.  This exists because
all-or-nothing validation ran AFTER the publish, so one bad record in
someone else's feed discarded five correctly-built products: footgun 50 (a
frozen seed set's ar_index running off the end of a shrinking NOAA region
list) and footgun 51 (NOAA keying a sunspot at latitude 98) each left the
site 11-13 h stale on EVERYTHING.  Six of forty-four runs.  A rolled-back
product's index entry becomes ``degraded`` with the failing check names in
``last_error``, and its name joins ``last_attempt_status``'s
``partial:...`` list.

EXIT CODE CONTRACT (``all``)
----------------------------
``python -m pipeline all`` returns **0 whenever it promoted a tree and wrote
index.json** -- including runs where a stage raised, a product was rolled
back, or everything is degraded.  It returns non-zero ONLY when nothing was
promoted and no index could be written, i.e. the app has no heartbeat.

That is deliberate and it is the opposite of what this command used to do
(``return 1 if failures else 0``).  A non-zero exit fails the workflow step,
which stops the publish -- so the old contract took the whole tree down for
exactly the partial failures the failure policy above exists to survive.  The
honest report of what went wrong is ``index.json``:
``products.<name>.status`` / ``.last_error`` and ``last_attempt_status``.  A
workflow that wants to alert on a degraded run must read those, not ``$?``.

``python -m pipeline validate`` is unchanged: non-zero on any failed check.
"""

from __future__ import annotations

import argparse
import os
import struct
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import frames_orient
from .config import (CACHE_DIR, DEFAULT_OUT, FRAME_SPACING_HOURS,
                     GONG_BASE, GONG_TOLERANCE_HOURS,
                     KEEP_FRAME_CACHE_SETS,
                     MIN_FRAMES_TO_PUBLISH, PIPELINE_VERSION, SCHEMA_INDEX,
                     EVENTS_MAX_BYTES, EVENTS_WINDOW_SLACK_HOURS,
                     STALE_HOURS, TEX_CHANNELS, TEX_HIST_H,
                     TEX_HIST_MAX_NEW_PER_RUN, TEX_HIST_TOLERANCE_HOURS,
                     TEX_HIST_W,
                     TEX_OUT_H, TEX_OUT_W, WINDOW_HOURS)
from .io_utils import (PipelineError, Staging, age_hours, human_bytes, iso_z,
                       json_dumps, parse_iso_z, prune_dirs, read_json, unix_s,
                       utcnow, write_json)
from .manifest_urls import manifest_url_set
from .pfss import export as pfss_export
from .pfss import seeds as pfss_seeds
from .pfss import solve as pfss_solve
from .pfss import timeline as pfss_timeline
from .sources import gong as gong_src
from .sources import srs as srs_src

# ─────────────────────────────────────────────────────────────────────────────
# Run context
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class ProductResult:
    """One product's outcome, folded into index.json."""

    name: str
    url: str
    status: str                       # ok | degraded | stale | absent | failed
    generated: Optional[datetime] = None
    extra: Dict = field(default_factory=dict)
    note: str = ""
    # Short text of the exception (or the failing validator checks) that made
    # this run fall back to the published copy.  Empty for a product that was
    # built, and for one that was deliberately skipped -- see _fallback_status.
    last_error: str = ""


@dataclass
class Ctx:
    now: datetime
    out: Path
    cache: Path
    staging: Staging
    run_id: str
    verbose: bool = False
    force: bool = False
    keep_npz: bool = False
    from_cache: bool = False
    max_frames: Optional[int] = None
    simulate_gong_outage: int = 0
    simulate_srs_outage: bool = False
    simulate_donki_outage: bool = False
    with_texture: bool = False
    max_new_textures: Optional[int] = None
    with_hires: bool = False
    with_near_side: bool = False

    def log(self, msg: str) -> None:
        if self.verbose:
            print(msg)


def make_ctx(args: argparse.Namespace) -> Ctx:
    out = Path(getattr(args, "out", DEFAULT_OUT))
    cache = Path(getattr(args, "cache", CACHE_DIR))
    now = utcnow()
    run_id = os.environ.get("GITHUB_RUN_ID") or "{0}-{1}".format(
        now.strftime("%Y%m%dT%H%M%SZ"), uuid.uuid4().hex[:6])
    return Ctx(
        now=now, out=out, cache=cache, staging=Staging(out), run_id=run_id,
        verbose=bool(getattr(args, "verbose", False)),
        force=bool(getattr(args, "force", False)),
        keep_npz=bool(getattr(args, "keep_npz", False)),
        from_cache=bool(getattr(args, "from_cache", False)),
        max_frames=getattr(args, "max_frames", None),
        simulate_gong_outage=int(getattr(args, "simulate_gong_outage", 0) or 0),
        simulate_srs_outage=bool(getattr(args, "simulate_srs_outage", False)),
        simulate_donki_outage=bool(
            getattr(args, "simulate_donki_outage", False)),
        with_texture=bool(getattr(args, "with_texture", False)),
        max_new_textures=getattr(args, "max_new_textures", None),
        with_hires=bool(getattr(args, "with_hires", False)),
        with_near_side=bool(getattr(args, "with_near_side", False)),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Seeds
# ─────────────────────────────────────────────────────────────────────────────

def acquire_seed_set(ctx: Ctx) -> pfss_seeds.SeedSet:
    """Freeze the seed set from the newest SRS, or fall back to the cache."""
    if ctx.from_cache:
        # --from-cache promises zero network: the cached arrays ARE the seed set
        # (and their id is what the cached frame npz files are filed under).
        cached = pfss_seeds.load_newest_seed_set(ctx.cache)
        if cached is None:
            raise PipelineError("--from-cache: no cached seed set")
        print("  seeds: {0}: {1} line(s) id={2}".format(
            cached.source, cached.n_lines, cached.seed_set_id))
        return cached
    regions, epoch, source = srs_src.newest_regions(
        ctx.cache / "srs", simulate_outage=ctx.simulate_srs_outage)
    if epoch is not None:
        ss = pfss_seeds.freeze_seed_set(regions, epoch, ctx.cache, source)
        print("  seeds: {0} line(s) ({1} background + {2} region) from {3} "
              "[{4}] id={5}".format(ss.n_lines, ss.n_bg,
                                    ss.n_lines - ss.n_bg, source,
                                    epoch.isoformat(), ss.seed_set_id))
        return ss
    cached = pfss_seeds.load_newest_seed_set(ctx.cache)
    if cached is None:
        raise PipelineError("no SRS and no cached seed set; cannot build "
                            "field lines")
    print("  seeds: SRS unavailable -> {0}: {1} line(s) id={2}".format(
        cached.source, cached.n_lines, cached.seed_set_id))
    return cached


# ─────────────────────────────────────────────────────────────────────────────
# PFSS
# ─────────────────────────────────────────────────────────────────────────────

def _plan_path(ctx: Ctx, seed_set_id: str) -> Path:
    return pfss_solve.frame_cache_dir(ctx.cache, seed_set_id) / "plan.json"


def _prev_published(ctx: Ctx) -> Tuple[Optional[dict], Optional[dict]]:
    """(manifest, topology) currently served from ``out``, if any."""
    man = read_json(ctx.out / "pfss" / "manifest.json")
    topo = None
    raw_path = ctx.out / "pfss" / "topology.bin"
    if raw_path.exists():
        try:
            topo = pfss_export.unpack_topology(raw_path.read_bytes())
        except Exception as exc:
            print("  WARN previous topology.bin unreadable: {0}".format(exc))
    return man, topo


def _resolve_slots(ctx: Ctx, ss: pfss_seeds.SeedSet
                   ) -> List[pfss_timeline.Slot]:
    if ctx.from_cache:
        data = read_json(_plan_path(ctx, ss.seed_set_id))
        if not data:
            raise PipelineError(
                "--from-cache: no cached plan for seed set {0}; run without it "
                "once first".format(ss.seed_set_id))
        slots = pfss_timeline.slots_from_json(data["slots"])
        print("  timeline: {0} cached slot(s) from {1}".format(
            len(slots), data.get("generated_iso")))
    else:
        slots = pfss_timeline.resolve_slots(
            ctx.now, WINDOW_HOURS, FRAME_SPACING_HOURS, GONG_TOLERANCE_HOURS,
            simulate_gong_outage=ctx.simulate_gong_outage,
            verbose=ctx.verbose)
    if ctx.max_frames:
        slots = slots[-int(ctx.max_frames):]
        for i, s in enumerate(slots):        # renumber; f<last> stays newest
            s.index = i
        # shared_with indices refer to the old numbering; recompute.
        first: Dict[str, int] = {}
        for s in slots:
            s.shared_with = None
            if not s.gong_key:
                continue
            if s.gong_key in first:
                s.shared_with = first[s.gong_key]
            else:
                first[s.gong_key] = s.index
    return slots


def _trace_all(ctx: Ctx, ss: pfss_seeds.SeedSet,
               slots: List[pfss_timeline.Slot]
               ) -> Tuple[Dict[str, pfss_solve.TracedFrame], List[dict]]:
    """Pass A: one solve+trace per distinct magnetogram, with an npz cache."""
    traced: Dict[str, pfss_solve.TracedFrame] = {}
    timings: List[dict] = []
    keys = pfss_timeline.unique_keys(slots)
    if not keys:
        return traced, timings
    print("  tracing {0} distinct magnetogram(s) for {1} slot(s)".format(
        len(keys), len(slots)))
    pruned = False
    for key in keys:
        cache_path = pfss_solve.frame_cache_path(ctx.cache, ss.seed_set_id, key)
        if cache_path.exists() and not ctx.force:
            tf = pfss_solve.load_traced(cache_path)
            if tf is not None and tf.n_lines == ss.n_lines:
                traced[key] = tf
                ctx.log("    {0}: cache hit".format(key))
                continue
        if ctx.from_cache:
            print("    {0}: MISSING from cache (skipped)".format(key))
            continue
        slot = next(s for s in slots if s.gong_key == key)
        if not pruned:
            # The window plus two days of margin, so a slot near the old
            # edge still finds its file on the next run.
            n = gong_src.prune_cache(ctx.cache / "gong", ctx.now - timedelta(
                hours=WINDOW_HOURS + 48))
            pruned = True
            if n:
                print("  pruned {0} cached magnetogram(s) older than the "
                      "window".format(n))
        fits = gong_src.gong_download(slot.url, ctx.cache / "gong")
        if fits is None:
            print("    {0}: download failed".format(key))
            continue
        res = pfss_solve.trace_frame(fits, ss, verbose=ctx.verbose)
        if res is None:
            print("    {0}: PFSS failed".format(key))
            continue
        tf, tm = res
        pfss_solve.save_traced(cache_path, tf)
        traced[key] = tf
        tm["key"] = key
        timings.append(tm)
        if not ctx.verbose:
            print("    {0}: solve {1:.2f}s trace {2:.2f}s valid {3}/{4}".format(
                key, tm["solve_s"], tm["trace_s"], tm["n_valid"],
                tm["n_lines"]))
    return traced, timings


def published_mag_unix(man: Optional[dict]) -> Optional[int]:
    """Newest magnetogram time in an already-published pfss manifest.

    Exists so the STALE path can report ``data_age_hours`` too.  That field is
    the only honest answer to "how old is the field the app is drawing", and it
    was written only on the success path -- so the moment it mattered most (CI
    cannot reach GONG at all, footgun 33, and the served frames keep ageing)
    the index entry silently stopped carrying it.  ``age_hours`` there is the
    age of the RUN, which is minutes; the data can be days old.

    ``frames[*].mag_unix`` first because it is the authority: the manifest's
    own ``newest_mag_iso`` is derived from it, and a truncated re-export could
    in principle disagree.  ``newest_mag_unix`` (schema /2) and then
    ``newest_mag_iso`` are the fallbacks for a manifest written before this.
    """
    if not man:
        return None
    times = []
    for fr in man.get("frames") or []:
        try:
            times.append(int(fr["mag_unix"]))
        except (KeyError, TypeError, ValueError):
            continue
    if times:
        return max(times)
    nm = man.get("newest_mag_unix")
    if isinstance(nm, (int, float)):
        return int(nm)
    dt = parse_iso_z(man.get("newest_mag_iso") or "")
    return unix_s(dt) if dt is not None else None


def _prev_pfss_extra(prev_man: Optional[dict], now: datetime) -> Dict:
    """``extra`` for a pfss result that is serving the previous frames."""
    extra: Dict = {"frames": 0}
    mag = published_mag_unix(prev_man)
    if mag is not None:
        extra["data_age_hours"] = round(age_hours(
            datetime.fromtimestamp(mag, tz=timezone.utc), now), 3)
    return extra


def _reuse_candidate(prev_man: Optional[dict], target: datetime,
                     after: Optional[int] = None,
                     before: Optional[int] = None) -> Optional[dict]:
    """Closest previously published frame within STALE_HOURS of ``target``,
    observed no earlier than ``after`` and no later than ``before`` (unix s).

    The bounds are what keep a patched timeline in time order. STALE_HOURS (8)
    is twice the slot spacing, so the nearest old frame to one slot can be
    newer than the magnetogram its neighbour traced; the validator then
    rejects the whole product. That failed 7 runs between 2026-11-23 and
    2026-12-18, each one after a mirror outage.
    """
    if not prev_man:
        return None
    best, best_dt = None, None
    for fr in prev_man.get("frames") or []:
        try:
            mag = int(fr["mag_unix"])
        except (KeyError, TypeError, ValueError):
            continue
        if (after is not None and mag < after) or \
                (before is not None and mag > before):
            continue
        dt = abs(mag - unix_s(target)) / 3600.0
        if dt <= STALE_HOURS and (best_dt is None or dt < best_dt):
            best, best_dt = fr, dt
    return best


def _plan_slots(slots: List["pfss_timeline.Slot"], traced: Dict,
                prev_man: Optional[dict], can_reuse: bool) -> List[dict]:
    """Each slot's fate, oldest first: own traced frame, reuse, or drop.

    A reused frame is bounded by the frame chosen before it and by the next
    slot that traced its own, so the result is always in time order.
    """
    own = [traced.get(s.gong_key) if s.gong_key else None for s in slots]
    own_unix = [unix_s(pfss_solve.mag_datetime(tf)) if tf is not None else None
                for tf in own]
    plan: List[dict] = []
    last: Optional[int] = None
    for i, s in enumerate(slots):
        if own[i] is not None:
            plan.append({"slot": s, "traced": own[i], "reused": None})
            last = own_unix[i]
            continue
        nxt = next((u for u in own_unix[i + 1:] if u is not None), None)
        cand = _reuse_candidate(prev_man, s.target, last, nxt) \
            if can_reuse else None
        if cand is not None:
            plan.append({"slot": s, "traced": None, "reused": cand})
            last = int(cand["mag_unix"])
        else:
            print("  f{0:02d} dropped ({1})".format(
                s.index, s.note or "no data and nothing reusable"))
    return plan


def _nv_from_topology(topo: dict) -> "object":
    import numpy as np
    off = topo["line_offset"].astype(np.int64)
    return np.diff(off).astype(np.int32)


def run_pfss(ctx: Ctx, ss: Optional[pfss_seeds.SeedSet] = None
             ) -> Tuple[ProductResult, Optional[pfss_seeds.SeedSet]]:
    """Build + write the PFSS product.  Returns (result, seed set used)."""
    import numpy as np

    print("[pfss]")
    t_start = time.perf_counter()
    ss = ss or acquire_seed_set(ctx)
    slots = _resolve_slots(ctx, ss)
    n_resolved = sum(1 for s in slots if s.resolved)
    print("  slots: {0}/{1} have a magnetogram within {2:.0f} h".format(
        n_resolved, len(slots), GONG_TOLERANCE_HOURS))

    # A --max-frames run is a truncated view; persisting its plan would make a
    # later --from-cache re-export silently produce only those few frames.
    if not ctx.from_cache and not ctx.max_frames and n_resolved:
        write_json(_plan_path(ctx, ss.seed_set_id), {
            "generated_iso": iso_z(ctx.now),
            "seed_set_id": ss.seed_set_id,
            "slots": pfss_timeline.slots_to_json(slots),
        })

    traced, timings = _trace_all(ctx, ss, slots)
    prev_man, prev_topo = _prev_published(ctx)

    plan = _plan_slots(
        slots, traced, prev_man,
        can_reuse=prev_topo is not None and
        prev_topo.get("seed_set_id") == ss.seed_set_id)

    n_reused = sum(1 for p in plan if p["reused"] is not None)
    n_own = len(plan) - n_reused
    # The threshold counts FRESHLY TRACED frames only.  Reuse exists to patch
    # gaps, not to republish a whole stale window: if it counted, a multi-day
    # GONG outage would keep re-emitting the same frames as "degraded" forever
    # and the app would never be told the field data has gone stale.
    # An explicitly truncated local run (--max-frames 2) still publishes what
    # it asked for.
    min_needed = min(MIN_FRAMES_TO_PUBLISH, len(slots))
    if n_own < min_needed:
        print("  only {0} freshly traced frame(s) (< {1}); NOT publishing "
              "pfss/ -- previous frames keep being served, index marks it "
              "stale".format(n_own, min_needed))
        gen = parse_iso_z((prev_man or {}).get("generated_iso", ""))
        return (ProductResult(
            name="pfss", url="pfss/manifest.json",
            status="stale" if prev_man else "absent", generated=gen,
            note="{0} freshly traced frame(s) of {1} slot(s)".format(
                n_own, len(slots)),
            extra=_prev_pfss_extra(prev_man, ctx.now)), ss)

    # Pass B: vertex plan.  Reusing a published frame forces the published
    # vertex plan on the whole run so every frame keeps identical topology.
    own = [p["traced"] for p in plan if p["traced"] is not None]
    arclen_max = np.zeros(ss.n_lines, dtype=np.float32)
    for tf in own:
        arclen_max = np.maximum(arclen_max, tf.arclen)
    nv = pfss_export.plan_verts(arclen_max)
    if n_reused and prev_topo is not None:
        nv_prev = _nv_from_topology(prev_topo)
        if nv_prev.size == nv.size:
            if not np.array_equal(nv_prev, nv):
                print("  adopting previous vertex plan for {0} reused "
                      "frame(s) ({1} -> {2} verts)".format(
                          n_reused, int(nv.sum()), int(nv_prev.sum())))
            nv = nv_prev
        else:
            print("  WARN previous topology has {0} lines, current has {1}; "
                  "dropping reused frames".format(nv_prev.size, nv.size))
            plan = [p for p in plan if p["reused"] is None]
            n_reused = 0
            if len(plan) < min_needed:                   # pragma: no cover
                return (ProductResult(
                    name="pfss", url="pfss/manifest.json", status="stale",
                    generated=parse_iso_z(
                        (prev_man or {}).get("generated_iso", "")),
                    note="topology change dropped reused frames",
                    extra=_prev_pfss_extra(prev_man, ctx.now)), ss)

    n_verts_total = int(nv.sum())
    topo_blob = pfss_export.pack_topology(ss, nv)
    ctx.staging.write_bytes("pfss/topology.bin", topo_blob)

    # Write frames in slot order, renumbered 0..n-1 (f<last> is newest).
    frames: List[dict] = []
    max_err = 0.0
    sizes: List[int] = []
    for new_index, p in enumerate(plan):
        s: pfss_timeline.Slot = p["slot"]
        if p["traced"] is not None:
            tf: pfss_solve.TracedFrame = p["traced"]
            mag_dt = pfss_solve.mag_datetime(tf)
            orient = frames_orient.orient_for(mag_dt)
            blob, stats = pfss_export.build_frame_payload(
                new_index, tf, nv, orient["unix"])
            mag_file = s.gong_key or ""
            reused = False
        else:
            cand = p["reused"]
            src = ctx.out / "pfss" / cand["url"]
            blob = src.read_bytes()
            # Rewrite the header's frame_index: the file's name (and therefore
            # its index) changes when the window slides.
            blob = (blob[:8] + struct.pack("<I", new_index) + blob[12:])
            mag_dt = datetime.fromtimestamp(int(cand["mag_unix"]),
                                            tz=timezone.utc)
            orient = frames_orient.orient_for(mag_dt)
            stats = {"bytes": len(blob),
                     "max_error_rsun": float(
                         (prev_man.get("quantization", {}).get("xyz", {})
                          or {}).get("max_error_rsun", 0.0)),
                     "n_valid": int(cand.get("n_valid", 0)),
                     "n_closed": int(cand.get("n_closed", 0)),
                     "n_open_pos": int(cand.get("n_open_pos", 0)),
                     "n_open_neg": int(cand.get("n_open_neg", 0))}
            mag_file = str(cand.get("mag_file") or "")
            reused = True
            print("  f{0:02d} reused published frame from {1} "
                  "(target {2})".format(new_index, orient["iso"],
                                        iso_z(s.target)))
        ctx.staging.write_bytes("pfss/f{0:02d}.bin".format(new_index), blob)
        sizes.append(len(blob))
        max_err = max(max_err, float(stats["max_error_rsun"]))
        frames.append(pfss_export.frame_entry(
            index=new_index, target_iso=iso_z(s.target), orient=orient,
            mag_file=mag_file,
            mag_age_hours=abs((mag_dt - s.target).total_seconds()) / 3600.0,
            stats=stats, reused=reused))

    newest = frames[-1]
    newest_dt = datetime.fromtimestamp(newest["mag_unix"], tz=timezone.utc)
    status = "degraded" if (n_reused or len(plan) < len(slots)) else "ok"
    manifest = pfss_export.build_manifest(
        generated=ctx.now, run_id=ctx.run_id, status=status, ss=ss, nv=nv,
        topology_bytes=len(topo_blob), frames=frames,
        tracer=pfss_solve.tracer_name(), newest_mag_iso=newest["mag_iso"],
        newest_mag_unix=int(newest["mag_unix"]),
        newest_mag_age_hours=age_hours(newest_dt, ctx.now),
        window_hours=WINDOW_HOURS, frame_spacing_hours=FRAME_SPACING_HOURS,
        constants=frames_orient.constants_block(
            frames_orient.orient_for(newest_dt)),
        max_error_rsun=max_err)
    ctx.staging.write_json("pfss/manifest.json", manifest)

    if not ctx.keep_npz:
        removed = prune_dirs(ctx.cache / "frames", KEEP_FRAME_CACHE_SETS)
        for p in removed:
            ctx.log("  pruned stale frame cache {0}".format(p.name))

    print("  {0} frame(s), {1} lines, {2} verts, frame {3}..{4} "
          "({5} total), dequant err {6:.2e} R_sun, {7:.1f}s".format(
              len(frames), ss.n_lines, n_verts_total, human_bytes(min(sizes)),
              human_bytes(max(sizes)), human_bytes(sum(sizes) + len(topo_blob)),
              max_err, time.perf_counter() - t_start))
    return (ProductResult(
        name="pfss", url="pfss/manifest.json", status=status,
        generated=ctx.now,
        extra={"frames": len(frames), "reused": n_reused,
               "data_age_hours": round(age_hours(newest_dt, ctx.now), 3),
               "n_lines": ss.n_lines, "n_verts_total": n_verts_total,
               "seed_set_id": ss.seed_set_id}), ss)


# ─────────────────────────────────────────────────────────────────────────────
# Other products
# ─────────────────────────────────────────────────────────────────────────────

def run_ephem(ctx: Ctx) -> ProductResult:
    from .ephem import export as ephem_export
    print("[ephem]")
    t0 = time.perf_counter()
    try:
        doc = ephem_export.build_spacecraft(ctx.now, verbose=ctx.verbose)
    except Exception as exc:
        print("  FAILED: {0}".format(exc))
        prev = read_json(ctx.out / "ephem" / "spacecraft.json")
        gen = parse_iso_z((prev or {}).get("generated_iso", ""))
        return ProductResult(name="ephemeris", url="ephem/spacecraft.json",
                             status="stale" if prev else "failed",
                             generated=gen, note=str(exc))
    ctx.staging.write_json("ephem/spacecraft.json", doc)
    print("  {0} bodies x {1} epochs, {2}, {3:.1f}s".format(
        len(doc["bodies"]), len(doc["epochs_unix"]),
        human_bytes(len(json_dumps(doc))), time.perf_counter() - t0))
    return ProductResult(name="ephemeris", url="ephem/spacecraft.json",
                         status="ok", generated=ctx.now,
                         extra={"bodies": len(doc["bodies"]),
                                "epochs": len(doc["epochs_unix"])})


def run_regions(ctx: Ctx, ss: Optional[pfss_seeds.SeedSet]) -> ProductResult:
    from .regions import export as regions_export
    print("[regions]")
    ss = ss or acquire_seed_set(ctx)

    # Per-UT-day spot counts covering the scrubber's window, so the app's
    # sunspot chip can follow the playhead instead of always reporting today.
    # +1 day because a 72 h window anchored mid-day touches four UT dates, and
    # the app resolves a frame time to the date it falls in.
    days = WINDOW_HOURS // 24 + 1
    try:
        history = srs_src.daily_history(days, now=ctx.now)
    except Exception as exc:                                   # noqa: BLE001
        # Optional enrichment of an otherwise-good product: the chip falls back
        # to the current count, which is what it showed before this existed.
        print("  WARN daily history unavailable: {0}".format(exc))
        history = []

    doc = regions_export.build_regions(
        ss.regions, ss.region_seed_counts, ss.srs_epoch, ss.source, ctx.now,
        status="degraded" if ss.source.startswith("cached") else "ok",
        history=history)
    ctx.staging.write_json("ar/regions.json", doc)
    complex_n = sum(1 for r in doc["regions"] if r["is_complex"])
    print("  {0} region(s) ({1} delta), epoch {2}, source {3}".format(
        doc["count"], complex_n, doc["srs_epoch_date"], ss.source))
    if history:
        print("  history: {0}/{1} day(s) -> {2}".format(
            len(history), days,
            ", ".join("{0} {1} spot(s)/{2} region(s)".format(
                h["date"][5:], h["spot_count"], h["region_count"])
                for h in history)))
        # The top-level `count` comes from srs.txt and this series from
        # solar_regions.json; they legitimately disagree (see daily_history).
        if history[-1]["region_count"] != doc["count"]:
            print("  note: today's srs.txt lists {0} region(s), the history "
                  "product {1} -- different epochs and Section I only, both "
                  "expected".format(doc["count"], history[-1]["region_count"]))
    else:
        print("  history: none available ({0} day(s) requested)".format(days))
    return ProductResult(name="active_regions", url="ar/regions.json",
                         status=doc["status"], generated=ctx.now,
                         extra={"count": doc["count"],
                                "history_days": len(history)})


def _regions_for_check(ctx: Ctx) -> List[dict]:
    """Active regions to score the texture's registration against.

    Staging first: inside ``all`` the table this run just built has not been
    promoted yet, and it is the one contemporaneous with the image.
    """
    for p in (ctx.staging.dir / "ar" / "regions.json",
              ctx.out / "ar" / "regions.json"):
        doc = read_json(p)
        if isinstance(doc, dict) and isinstance(doc.get("regions"), list):
            return doc["regions"]
    return []


def _published_texture_frames(ctx: Ctx) -> Dict[Tuple[str, str], dict]:
    """{(channel, target_iso): frame} from the texture.json already on disk.

    In CI ``out`` is seeded from the published gh-pages tree before the build
    (footgun 31), so this is how a run learns which history frames it does NOT
    have to rebuild.  Without it every run would re-reproject ninety maps and
    blow the job's whole time budget.
    """
    doc = read_json(ctx.out / "texture/texture.json") or {}
    found: Dict[Tuple[str, str], dict] = {}
    for layer in (doc.get("layers") or []):
        code = layer.get("channel")
        for fr in (layer.get("frames") or []):
            tgt, url = fr.get("target_iso"), fr.get("url")
            if code and tgt and url:
                found[(code, tgt)] = fr
    return found


def _texture_history(ctx: Ctx, layers: List[dict], primary: dict) -> dict:
    """Fill each layer's ``frames`` array, building only what is missing.

    The newest slot is the full-resolution map every layer already built, so it
    is listed rather than rebuilt -- and it deliberately carries the FRESHEST
    available image rather than one snapped to the 4 h grid, because that slot
    is what "the Sun right now" means.  Older slots get their own
    reduced-resolution map, keyed on the slot's target time.

    Slots are filled NEWEST-MISSING-FIRST with the channels interleaved, so a
    capped run spreads its budget across all five channels near the present
    rather than completing one channel back to three days ago.
    """
    from .texture import export as texture_export

    targets = pfss_timeline.slot_targets(ctx.now)
    newest = targets[-1]
    published = _published_texture_frames(ctx)
    by_code = {ly["channel"]: ly for ly in layers}
    frames: Dict[str, Dict[str, dict]] = {c: {} for c in by_code}

    # The newest slot: the full-res map, already built and staged.
    for code, layer in by_code.items():
        frames[code][iso_z(newest)] = {
            "target_iso": iso_z(newest),
            "url": layer["url"],
            "bytes": layer["bytes"],
            "width": TEX_OUT_W,
            "height": TEX_OUT_H,
            "obs_iso": layer["obs_iso"],
            "sub_earth_carr_lon_deg": layer["sub_earth_carr_lon_deg"],
            "sub_earth_lat_deg": layer["sub_earth_lat_deg"],
            "source_url": layer["source_url"],
        }
        near = layer.pop("near_side", None)
        if near:
            frames[code][iso_z(newest)]["near_side"] = near

    reused = built = failed = 0
    cap = (TEX_HIST_MAX_NEW_PER_RUN if ctx.max_new_textures is None
           else int(ctx.max_new_textures))
    budget = cap
    todo: List[Tuple[datetime, str]] = []
    from .texture.export import HIST_NAME_RE, NEAR_NAME_RE

    for target in reversed(targets[:-1]):             # newest history first
        for code in by_code:
            key = (code, iso_z(target))
            have = published.get(key)
            url = str((have or {}).get("url") or "")
            # A published entry is only reusable if it names a genuine HISTORY
            # file. The newest map's name is stable and NOT time-keyed
            # (`sdo0171_carrington_4096x2048.jpg`), so when the window advances
            # by one slot the PREVIOUS newest slot becomes a history slot whose
            # published url still points at that stable name -- and the file is
            # still there, because this very run just overwrote it with the NEW
            # newest frame. Reusing it published two different target times
            # pointing at one file, the older of them showing the newer Sun.
            #
            # Caught by the validator on the first run after the window rolled
            # ("0171 frame 14 is 2048x1024 -- got 4096x2048"), which is also why
            # a same-window test could not see it: nothing is demoted until the
            # 4 h boundary passes. A demoted slot must be REBUILT at history
            # resolution, so it falls through to `todo`.
            reusable = (have is not None and bool(HIST_NAME_RE.match(url))
                        and (ctx.out / "texture" / url).exists())
            # With --with-near-side, the slot's WINDOW has to be there too, or
            # a slot published before the flag existed would be reused forever
            # and the window would never fill in. Same two-part test as above
            # -- a time-keyed name AND the file on disk -- because a manifest
            # entry naming a file that is gone is exactly what the seeding in
            # footgun 31 is there to prevent, and it can still happen if a
            # prune and a publish disagree.
            near_url = ""
            if reusable and ctx.with_near_side:
                near_url = str(((have or {}).get("near_side") or {}).get("url") or "")
                reusable = (bool(NEAR_NAME_RE.match(near_url))
                            and (ctx.out / "texture" / near_url).exists())
            if reusable:
                frames[code][iso_z(target)] = have
                ctx.staging.note("texture/" + url)
                if near_url:
                    ctx.staging.note("texture/" + near_url)
                reused += 1
            else:
                todo.append((target, code))

    for target, code in todo:
        if budget <= 0:
            break
        try:
            blob, meta, near_blob = texture_export.build_history_frame(
                target, code, verbose=ctx.verbose,
                with_near=ctx.with_near_side)
        except Exception as exc:                          # noqa: BLE001
            # A slot with no usable source is left OUT of the manifest. The app
            # falls back to the nearest frame it does have, which is honest;
            # substituting today's Sun for a three-day-old one is not.
            print("    {0} {1}: {2}".format(code, iso_z(target), exc))
            failed += 1
            # A failure does NOT consume the budget. The budget exists to bound
            # REPROJECTION time, and this exception is raised by fetch_source_at
            # before any reprojection happens -- the day listing is already
            # cached, so an unresolvable slot costs almost nothing. Charging for
            # it let a persistent archive gap eat the whole allowance: measured
            # 2026-08-24, the SDO gap on 2026-08-21 spans 3 slots x 5 channels =
            # 15 attempts, exactly the default cap, so a run could spend its
            # entire budget failing and build nothing. Bounded anyway by the
            # total slot count.
            continue
        ctx.staging.write_bytes("texture/" + meta["url"], blob)
        if near_blob is not None:
            ctx.staging.write_bytes("texture/" + meta["near_side"]["url"],
                                    near_blob)
        frames[code][iso_z(target)] = meta
        built += 1
        budget -= 1

    hist_bytes = 0
    for code, layer in by_code.items():
        ordered = [frames[code][iso_z(t)] for t in targets
                   if iso_z(t) in frames[code]]
        for i, fr in enumerate(ordered):
            fr["index"] = i
        layer["frames"] = ordered
        hist_bytes += sum(int(fr.get("bytes") or 0) for fr in ordered[:-1])

    want = len(targets) * len(by_code)
    have = sum(len(v) for v in frames.values())
    # Frames the cap stopped us from even attempting. Kept separate from
    # `failed` on purpose: one is our own throttle and will resolve itself next
    # run, the other is an upstream gap that may never resolve. Reporting them
    # as one number tells the operator to wait for something that is not coming.
    skipped = max(0, len(todo) - built - failed)
    print("  history: {0} slot(s) x {1} channel(s) = {2}; {3} reused, {4} "
          "built, {5} unavailable upstream, {6} deferred by the cap ({7} at "
          "{8}x{9})".format(
              len(targets), len(by_code), want, reused, built, failed, skipped,
              human_bytes(hist_bytes), TEX_HIST_W, TEX_HIST_H))
    if skipped:
        # Net progress per run is (cap - channels), because one new slot per
        # channel scrolls into the window every 4 h just to stand still. Say so:
        # a cap at or below the channel count would never converge.
        net = cap - len(by_code)
        print("    capped at {0} new frame(s) this run; net {1:+d}/run, so ~{2} "
              "more run(s) to fill (or pass --max-new-textures {3} locally)"
              .format(cap, net,
                      "?" if net <= 0 else int(-(-skipped // net)),
                      skipped))
    if failed:
        # An archive gap, not a bug and not something a re-run fixes soon. The
        # app falls back to the nearest frame it does have. Measured 2026-08-23:
        # the SDO browse archive for 2026-08-21 stops at 12:42 UT in EVERY
        # channel at every resolution, so three slots x five channels are simply
        # not obtainable for that window.
        print("    {0} slot(s) have no source image within {1:.1f} h and are "
              "omitted from the manifest; the app falls back to the nearest "
              "frame it has".format(failed, TEX_HIST_TOLERANCE_HOURS))
    primary["frames"] = by_code[primary["channel"]]["frames"]
    return {"history_bytes": hist_bytes, "history_reused": reused,
            "history_built": built, "history_pending": skipped,
            "history_failed": failed, "slots": len(targets)}


def _carry_forward_layer(ctx: Ctx, channel: dict) -> Optional[dict]:
    """The previously published layer for ``channel``, if it may stand in.

    A non-default channel that fails this run (0193 failed its limb-fit guard
    in 3 of 4 runs around 2026-10-04) used to vanish from the site, and
    _prune_orphan_textures then deleted its whole history, so the next passing
    run started over under the 15-frame cap. Carrying the last good layer
    forward keeps the guest's option and the files, but ONLY while that layer
    is under the channel's own age ceiling -- an old map is exactly what T24
    stopped publishing. Its status, obs_age_hours and `carried: true` say what
    it is; every file it names must already be on disk in ``ctx.out`` (seeded
    from gh-pages in CI, footgun 31).
    """
    from .texture import export as texture_export
    prev = read_json(ctx.out / "texture/texture.json") or {}
    code = channel["code"]
    layer = next((ly for ly in (prev.get("layers") or [])
                  if isinstance(ly, dict) and ly.get("channel") == code), None)
    if not layer:
        return None
    obs = parse_iso_z(str(layer.get("obs_iso") or ""))
    if obs is None:
        return None
    age = age_hours(obs, ctx.now)
    ceiling = texture_export.max_age_hours(channel)
    if age > ceiling:
        print("    {0}: previous layer is {1:.1f} h old (> {2:.0f} h); not "
              "carried forward".format(code, age, ceiling))
        return None
    carried = {k: v for k, v in layer.items() if k != "frames"}
    files = [carried.get("url")]
    files += [t.get("url") for t in (carried.get("off_limb") or {}).get("tiers") or []]
    if carried.get("high_res"):
        files.append(carried["high_res"].get("url"))
    missing = [f for f in files if not f or not (ctx.out / "texture" / f).exists()]
    if missing:
        print("    {0}: previous layer's files are not on disk ({1}); not "
              "carried forward".format(code, ", ".join(map(str, missing))))
        return None
    for f in files:
        ctx.staging.note("texture/" + f)
    carried["carried"] = True
    carried["obs_age_hours"] = round(age, 3)
    carried["status"] = texture_export.texture_status(age, ceiling)
    print("    {0}: carried forward the layer observed {1} ({2:.1f} h old)"
          .format(code, carried.get("obs_iso"), age))
    return carried


def run_texture(ctx: Ctx) -> ProductResult:
    """Publish one Carrington map per TEX_CHANNELS entry.

    The document keeps its original top-level shape, describing the FIRST
    channel (TEX_WAVELENGTH, the app's default), and adds a `layers` array with
    one entry per published channel — so a reader that only knows schema 1 still
    finds a complete, correct texture at the top level. The app fetches exactly
    one layer's JPEG, whichever the guest is looking at.

    A channel that fails is SKIPPED rather than failing the stage: one AIA
    channel being down (or in eclipse) should cost the guest that one option,
    not the whole textured Sun. Losing the DEFAULT channel is different — with
    no top-level document there is nothing to publish, so that propagates.

    With ``ctx.with_hires`` (opt-in, off by default — CLAUDE.md hard
    constraint), each channel also gets an 8192x4096 ``high_res`` block
    (newest frame only; see TEX_HIRES_* in config.py). A hi-res failure is
    ALWAYS soft, even for the default channel: it is a bonus a guest never
    sees unless they opt in, so it is worth strictly less than the normal map
    it rides alongside.
    """
    from .texture import export as texture_export
    print("[texture]")
    t0 = time.perf_counter()
    regions = _regions_for_check(ctx)

    layers: List[dict] = []
    skipped: Dict[str, str] = {}
    carried_codes: List[str] = []
    primary_doc: Optional[dict] = None
    primary_info: Optional[dict] = None
    total_bytes = 0

    for channel in TEX_CHANNELS:
        code = channel["code"]
        try:
            blob, doc, info, offlimb, near_blob, disk_blob = texture_export.build_texture(
                ctx.now, regions, verbose=ctx.verbose, code=code,
                with_near=ctx.with_near_side,
                # The window's file name keys on the SLOT it fills, not on
                # `now`: this map carries the freshest available image, but
                # _texture_history has to be able to match the window to
                # targets[-1] by name.
                near_target=pfss_timeline.slot_targets(ctx.now)[-1])
        except Exception as exc:                       # noqa: BLE001
            if code == TEX_CHANNELS[0]["code"]:
                raise
            # Loud, and carried into the index: a dropped layer used to cost
            # the guest an option while every check stayed green.
            print("  WARN {0} skipped: {1}".format(code, exc))
            prior = _carry_forward_layer(ctx, channel)
            if prior is not None:
                layers.append(prior)
                carried_codes.append(code)
            else:
                skipped[code] = str(exc)
            continue
        ctx.staging.write_bytes("texture/" + doc["url"], blob)
        if disk_blob is not None:
            ctx.staging.write_bytes("texture/" + doc["disk_still"]["url"],
                                    disk_blob)
            total_bytes += len(disk_blob)
        if near_blob is not None:
            ctx.staging.write_bytes(
                "texture/" + doc["near_side"]["url"], near_blob)
            print("    near-side {0}x{1} {2} ({3})".format(
                doc["near_side"]["width"], doc["near_side"]["height"],
                doc["near_side"]["url"], human_bytes(len(near_blob))))
            total_bytes += len(near_blob)
        texture_export.log_texture(info, len(blob), verbose=ctx.verbose)
        # Every rung of the off-limb ladder, not just the default one the
        # `off_limb` block names -- see build_offlimb for why 4096 is the top.
        off_bytes = 0
        for tier in doc["off_limb"]["tiers"]:
            ctx.staging.write_bytes("texture/" + tier["url"],
                                    offlimb[tier["size"]])
            off_bytes += tier["bytes"]
        print("    off-limb reaches {0:.2f} R_sun; {1}".format(
            doc["off_limb"]["half_width_rsun"],
            ", ".join("{0} {1}".format(t["size"], human_bytes(t["bytes"]))
                      for t in doc["off_limb"]["tiers"])))
        total_bytes += len(blob) + off_bytes

        # Opt-in, newest-frame-only, off unless --with-hires (hard constraint
        # 4). A failure here is SOFTER than losing the default channel's
        # normal map: it only costs the guest a bonus they never asked for by
        # default, so it is logged and skipped rather than raised, even for
        # the default channel -- the `high_res` key is simply absent from
        # this layer (additive-only contract, see SCHEMA_TEXTURE's docstring).
        if ctx.with_hires:
            t_hires = time.perf_counter()
            try:
                hires_blob, hires_meta = texture_export.build_hires_texture(
                    ctx.now, code=code, verbose=ctx.verbose)
            except Exception as exc:                      # noqa: BLE001
                print("    {0} hi-res skipped: {1}".format(code, exc))
            else:
                ctx.staging.write_bytes(
                    "texture/" + hires_meta["url"], hires_blob)
                doc["high_res"] = hires_meta
                total_bytes += len(hires_blob)
                print("    hi-res {0}x{1} {2} ({3}, {4:.1f}s)".format(
                    hires_meta["width"], hires_meta["height"],
                    hires_meta["url"], human_bytes(len(hires_blob)),
                    time.perf_counter() - t_hires))

        layer_entry = {
            "channel": doc["channel"],
            "label": doc["label"],
            "wavelength_angstrom": doc["wavelength_angstrom"],
            "far_side": doc["far_side"],
            "off_limb": doc["off_limb"],
            "url": doc["url"],
            "bytes": doc["bytes"],
            "obs_iso": doc["obs_iso"],
            "sub_earth_carr_lon_deg": doc["sub_earth_carr_lon_deg"],
            "sub_earth_lat_deg": doc["sub_earth_lat_deg"],
            "source_url": doc["source_url"],
            # Per layer, because the product-level status only ever described
            # the default channel (2026-10-04: two HMI layers were 13 days old
            # under a texture product that said ok).
            "obs_age_hours": round(info["obs_age_hours"], 3),
            "status": texture_export.texture_status(
                info["obs_age_hours"], texture_export.max_age_hours(channel)),
        }
        if doc.get("high_res"):
            layer_entry["high_res"] = doc["high_res"]
        if doc.get("near_side"):
            # Carried on the LAYER only so _texture_history can move it onto the
            # newest FRAME entry, where every other slot's window lives. It is
            # deleted from the layer there, so the manifest has exactly one
            # place a window is ever described.
            layer_entry["near_side"] = doc["near_side"]
        layers.append(layer_entry)
        if primary_doc is None:
            primary_doc = doc
            primary_info = info

    assert primary_doc is not None and primary_info is not None
    primary_doc["layers"] = layers
    hist = _texture_history(ctx, layers, primary_doc)
    total_bytes += hist["history_bytes"]
    ctx.staging.write_json("texture/texture.json", primary_doc)
    print("  {0} layer(s), {1} total, {2:.1f}s".format(
        len(layers), human_bytes(total_bytes), time.perf_counter() - t0))

    # Worst of: the default channel's age, any published layer past its own
    # ceiling, and any channel that could not be published at all.
    old_layers = [ly["channel"] for ly in layers if ly["status"] != "ok"]
    problems = []
    if skipped:
        problems.append("missing layer(s) {0}".format(", ".join(skipped)))
    if carried_codes:
        # Not a degradation on its own: the layer is inside its age ceiling
        # and says so. Named in the note so the operator can see it.
        notes_extra = "carried forward {0}".format(", ".join(carried_codes))
    else:
        notes_extra = ""
    if old_layers:
        problems.append("old layer(s) {0}".format(", ".join(old_layers)))
    status = "degraded" if problems else "ok"
    return ProductResult(
        name="texture", url="texture/texture.json", status=status,
        generated=ctx.now,
        note="; ".join(problems + ([notes_extra] if notes_extra else [])),
        extra={"obs_iso": primary_doc["obs_iso"],
               "obs_age_hours": round(primary_info["obs_age_hours"], 3),
               "bytes": total_bytes, "layers": len(layers),
               "layers_expected": len(TEX_CHANNELS),
               "layers_missing": sorted(skipped),
               "layers_carried": sorted(carried_codes),
               "layer_ages_hours": {ly["channel"]: ly["obs_age_hours"]
                                    for ly in layers},
               "width": primary_doc["width"],
               "height": primary_doc["height"],
               "slots": hist["slots"],
               "history_built": hist["history_built"],
               "history_reused": hist["history_reused"],
               "history_pending": hist["history_pending"],
               "history_unavailable": hist["history_failed"]})


def run_events(ctx: Ctx) -> ProductResult:
    """Flare + CME catalog from CCMC DONKI.

    Never fatal by design (see run_all): DONKI has no SLA, and field lines are
    the headline product. A DONKI outage falls back to the cached response and,
    failing that, leaves the previously published events.json in place.
    """
    from .events import export as events_export
    from .sources import donki as donki_src
    print("[events]")
    t0 = time.perf_counter()

    # The drill fails the HTTP call, NOT this function: that is the realistic
    # outage, and it exercises the cache fallback and the degraded status. With
    # no cache either, the PipelineError propagates and run_all rolls back to
    # the published file.
    hours = WINDOW_HOURS + EVENTS_WINDOW_SLACK_HOURS
    outage = ctx.simulate_donki_outage
    flares, src_f, fetched_f = donki_src.fetch_flares(
        ctx.now, hours, ctx.cache, ctx.verbose, simulate_outage=outage)
    cmes, src_c, fetched_c = donki_src.fetch_cmes(
        ctx.now, hours, ctx.cache, ctx.verbose, simulate_outage=outage)
    source = "CCMC DONKI (ccmc.gsfc.nasa.gov)"
    cached = "cached" in (src_f, src_c)
    if cached:
        source += " [cached]"

    doc = events_export.build_events(
        ctx.now, flares, cmes, _regions_for_check(ctx), source,
        status="degraded" if cached else "ok")
    # When the catalog was actually fetched (the OLDER of the two endpoints),
    # which generated_iso cannot say once the cache is serving. Additive.
    doc["fetched_iso"] = min(fetched_f, fetched_c)

    blob = json_dumps(doc).encode("utf-8")
    if len(blob) > EVENTS_MAX_BYTES:
        raise PipelineError(
            "events.json is {0} B, over the {1} B ceiling -- DONKI's shape has "
            "probably changed".format(len(blob), EVENTS_MAX_BYTES))
    ctx.staging.write_json("events/events.json", doc)

    c = doc["counts"]
    matched = sum(1 for e in doc["events"] if e.get("ar_index", -1) >= 0)
    withar = sum(1 for e in doc["events"] if e.get("ar_number"))
    print("  {0} flare(s) ({1} X), {2} CME(s) ({3} fast), {4} B".format(
        c["flares"], c["x_class"], c["cmes"], c["fast_cmes"], len(blob)))
    # The AR join is the silent-failure risk here (DONKI numbers regions 10000
    # higher than SRS does), so the match rate is printed every run.
    print("  AR join: {0}/{1} event(s) with a region matched a current one"
          .format(matched, withar))
    print("  {0:.1f}s".format(time.perf_counter() - t0))

    return ProductResult(
        name="events", url="events/events.json", status=doc["status"],
        generated=ctx.now,
        note=("DONKI unreachable; served a cache fetched {0}".format(
            doc["fetched_iso"]) if cached else ""),
        extra={"flares": c["flares"], "cmes": c["cmes"],
               "x_class": c["x_class"], "fast_cmes": c["fast_cmes"],
               "bytes": len(blob)})


def run_stats(ctx: Ctx, region_count: Optional[int]) -> ProductResult:
    from .stats import export as stats_export
    print("[stats]")
    if region_count is None:
        regions = read_json(ctx.out / "ar" / "regions.json") or {}
        region_count = int(regions.get("count", 0))
    orient = frames_orient.orient_for(ctx.now)
    carrington = {"rotation": orient["carrington_rotation"],
                  "l0Deg": orient["l0_deg"], "b0Deg": orient["b0_deg"]}
    doc = stats_export.build_stats(ctx.now, ctx.cache, region_count,
                                   carrington, verbose=ctx.verbose)
    ctx.staging.write_json("stats/summary.json", doc)
    degraded = doc["sunspotNumber"] is None or doc["f107"] is None
    print("  digest written ({0})".format(
        "degraded" if degraded else "complete"))
    return ProductResult(name="stats", url="stats/summary.json",
                         status="degraded" if degraded else "ok",
                         generated=ctx.now)


# ─────────────────────────────────────────────────────────────────────────────
# index.json
# ─────────────────────────────────────────────────────────────────────────────

_PRODUCT_URLS = {
    "pfss": "pfss/manifest.json",
    "ephemeris": "ephem/spacecraft.json",
    "active_regions": "ar/regions.json",
    "stats": "stats/summary.json",
    "texture": "texture/texture.json",
    "events": "events/events.json",
}


def short_error(exc: object, limit: int = 200) -> str:
    """One-line, bounded rendering of an exception for index.json.

    A traceback belongs in the log; the index entry is read by the app and by
    a human triaging a run, so it gets the type and the message on one line.
    """
    if exc is None:
        return ""
    if isinstance(exc, BaseException):
        text = "{0}: {1}".format(type(exc).__name__, exc)
    else:
        text = str(exc)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _fallback_status(have_doc: bool, gen: Optional[datetime], now: datetime,
                     failure: str = "") -> Tuple[str, str, str]:
    """(status, note, last_error) for a product this run did not write.

    Pure on purpose -- it is the whole decision, and getting it wrong is how
    index.json came to call a stage that RAISED ``ok``.  The old version
    derived status from the age of the published copy alone, so a texture
    stage that died four minutes in published ``status: "ok", note: "not
    regenerated this run"`` (footgun 48 records exactly this reading like an
    upstream hiccup rather than a self-inflicted ImportError).

    The distinction the caller must preserve is FAILED vs SKIPPED.  A stage
    the run never attempted -- texture without ``--with-texture`` -- is
    genuinely ``ok``: the published copy is being served on purpose and
    nothing went wrong.  A stage that raised is ``degraded``, because the
    bytes are fine but the pipeline is not.

    ``stale`` outranks ``degraded``: it is the stronger statement (the data
    itself is too old to trust) and the app already keys its "data is old"
    copy on it, so a failure must not quietly downgrade that to a fresher-
    sounding word.  The note still names the failure in that case.
    """
    err = short_error(failure)
    if not have_doc:
        # Nothing served AND nothing built: `absent` whatever the reason.
        note = ("stage failed this run: {0}; nothing has ever been published"
                .format(err) if err else "")
        return "absent", note, err
    stale = gen is None or age_hours(gen, now) > STALE_HOURS
    if not err:
        return ("stale" if stale else "ok"), "not regenerated this run", ""
    return (("stale" if stale else "degraded"),
            "stage failed this run: {0}; serving the previously published "
            "copy".format(err), err)


def _existing_product(ctx: Ctx, name: str, failure: object = None
                      ) -> ProductResult:
    """Describe a product this run did not write, from what is on disk.

    ``failure`` is the exception (or a short string) that made this run fall
    back; pass it whenever a stage RAISED, and leave it None when the stage was
    deliberately skipped.  See _fallback_status for why the two must differ.
    """
    url = _PRODUCT_URLS[name]
    doc = read_json(ctx.out / url)
    gen = parse_iso_z(doc.get("generated_iso", "")) if doc else None
    status, note, last_error = _fallback_status(
        bool(doc), gen, ctx.now, short_error(failure))
    return ProductResult(name=name, url=url, status=status, generated=gen,
                         note=note, last_error=last_error)


def _index_entry(ctx: Ctx, r: ProductResult) -> dict:
    age = round(age_hours(r.generated, ctx.now), 3) if r.generated else None
    entry = {
        "url": r.url,
        "generated_iso": iso_z(r.generated) if r.generated else None,
        "generated_unix": unix_s(r.generated) if r.generated else None,
        "status": r.status,
        "age_hours": age,
        "stale": bool(r.status in ("stale", "absent", "failed")
                      or (age is not None and age > STALE_HOURS)),
    }
    if r.note:
        entry["note"] = r.note
    if r.last_error:
        entry["last_error"] = r.last_error
    entry.update(r.extra)
    return entry


def build_index(ctx: Ctx, results: List[ProductResult],
                attempt_status: str) -> dict:
    by_name = {r.name: r for r in results}
    products = {name: _index_entry(ctx, by_name.get(name)
                                   or _existing_product(ctx, name))
                for name in _PRODUCT_URLS}
    return {
        "schema": SCHEMA_INDEX,
        "pipeline_version": PIPELINE_VERSION,
        "generated_iso": iso_z(ctx.now),
        "generated_unix": unix_s(ctx.now),
        "run_id": ctx.run_id,
        "stale_after_hours": STALE_HOURS,
        "products": products,
        "last_attempt_iso": iso_z(ctx.now),
        "last_attempt_status": attempt_status,
    }


def patch_index_texture(ctx: Ctx, res: ProductResult) -> None:
    """Stage index.json with ONLY ``products.texture`` replaced.

    A read-modify-write rather than a rebuild, because the other entries carry
    per-product detail this run knows nothing about (pfss's frame count, reuse
    flags and seed_set_id; the ephemeris' epoch count) and re-deriving them from
    the files on disk would silently drop it.  Promotion does the atomic
    ``os.replace``, so a reader sees either the old index or the whole new one.

    ``last_attempt_*`` is deliberately left alone: it describes the last FULL
    run, and a texture-only invocation must not relabel an earlier partial
    failure as a success.
    """
    prev = read_json(ctx.out / "index.json")
    if not isinstance(prev, dict) or not isinstance(prev.get("products"), dict):
        ctx.staging.write_json("index.json",
                               build_index(ctx, [res], "partial:texture-only"))
        return
    products = {k: (dict(v) if isinstance(v, dict) else v)
                for k, v in prev["products"].items()}
    for name in _PRODUCT_URLS:          # an index written before this product
        if not isinstance(products.get(name), dict):    # existed can lack keys
            products[name] = _index_entry(ctx, _existing_product(ctx, name))
    products["texture"] = _index_entry(ctx, res)
    # The kept entries' own timestamps stay untouched, but age_hours/stale are
    # DERIVED from the index's generation time, which this run moves forward --
    # leaving them would report a 9 h old PFSS product as fresh.
    for name, entry in products.items():
        if name == "texture":
            continue
        gen = parse_iso_z(entry.get("generated_iso") or "")
        entry["age_hours"] = (round(age_hours(gen, ctx.now), 3)
                              if gen else None)
        entry["stale"] = bool(
            entry.get("status") in ("stale", "absent", "failed")
            or (entry["age_hours"] is not None
                and entry["age_hours"] > STALE_HOURS))
    doc = dict(prev)
    doc.update({
        "schema": SCHEMA_INDEX,
        "pipeline_version": PIPELINE_VERSION,
        "generated_iso": iso_z(ctx.now),
        "generated_unix": unix_s(ctx.now),
        "run_id": ctx.run_id,
        "stale_after_hours": STALE_HOURS,
        "products": products,
    })
    doc.setdefault("last_attempt_iso", iso_z(ctx.now))
    doc.setdefault("last_attempt_status", "partial:texture-only")
    ctx.staging.write_json("index.json", doc)


# ─────────────────────────────────────────────────────────────────────────────
# Subcommands
# ─────────────────────────────────────────────────────────────────────────────

_STAGE_PREFIX = {"pfss": "pfss/", "active_regions": "ar/",
                 "ephemeris": "ephem/", "stats": "stats/",
                 "texture": "texture/", "events": "events/"}


def warn_max_frames(ctx: Ctx) -> None:
    """Announce a --max-frames run, loudly, BEFORE it deletes anything.

    `_prune_orphan_frames` below unlinks every published ``fNN.bin`` at or
    past the new frame count, and --max-frames is the one flag whose whole
    job is to lower that count. Against a scratch ``--out`` that is the flag
    working; against a tree that IS the published product it is a permanent
    deletion, because CI cannot retrace field lines at all (footgun 33) --
    the frames on gh-pages were built by hand from a GONG-reachable machine.
    There is no --dry-run in this CLI to soften it either.

    It used to be reachable as a `data.yml` workflow_dispatch input, where
    `--out dist-data` is SEEDED from the live gh-pages tree (footgun 31) and
    the publish rsyncs with `--delete` -- so `max_frames=2` from the Actions
    UI would have deleted 17 of the 19 live frames and published the result as
    success. That input is gone; this line is what stands in its place.
    """
    if not ctx.max_frames:
        return
    n = int(ctx.max_frames)
    print("  WARN --max-frames {0} is a LOCAL QUICK-TEST flag: this run keeps "
          "only the {0} newest slot(s) and DELETES published frames f{0:02d}"
          ".bin onward from {1} -- unrecoverable in CI (footgun 33)".format(
              n, ctx.out))


def _prune_orphan_frames(ctx: Ctx, results: List[ProductResult]) -> None:
    """Delete published fNN.bin files the new manifest no longer references.

    A run that publishes fewer frames than the last one (window truncated by
    --max-frames, or a partial outage) would otherwise leave unreferenced
    binaries behind, and the publisher's rsync would carry them to gh-pages
    forever.
    """
    res = next((r for r in results if r.name == "pfss"), None)
    if res is None or res.status not in ("ok", "degraded"):
        return
    n = int(res.extra.get("frames") or 0)
    if n <= 0:
        return
    pfss_dir = ctx.out / "pfss"
    for p in sorted(pfss_dir.glob("f*.bin")):
        try:
            idx = int(p.stem[1:])
        except ValueError:
            continue
        if idx >= n:
            p.unlink(missing_ok=True)
            ctx.log("  removed orphan {0}".format(p.name))


def _prune_orphan_textures(ctx: Ctx, results: List[ProductResult]) -> None:
    """Delete published history frames the new texture.json no longer lists.

    Names are keyed on the slot's target time, so "orphan" is exactly "outside
    the current window" -- a run publishes 18 history frames per channel and
    the oldest one falls off every four hours.  Without this the publisher's
    rsync would carry every frame ever built to gh-pages forever; the 443 KB of
    stale schema-1 maps this stage left behind before the switch to per-slot
    names is what that looks like at one file per channel.

    "Orphan" is defined as NOT REFERENCED BY THE MANIFEST, not as "matches the
    history-frame name pattern".  The pattern version missed the three schema-1
    `aia*_carrington_2048x1024.jpg` maps entirely -- 443 KB that had been
    published for two schema revisions and would have stayed forever, because
    they predate the naming convention the pattern knew about.

    The keep-set comes from ``manifest_urls.manifest_url_set``, i.e. a generic
    walk, and not from a hand-written traversal.  The hand-written one was
    patched four times -- ``off_limb.url``, then ``off_limb.tiers[]``, then
    ``frames[].near_side.url``, then ``high_res.url`` -- and each omission
    deleted files the SAME run had just written, on the very publish that
    wrote them.  ``validate``'s existence pass now reads the same walker, so a
    keep-set that forgets a nested url and a validator that misses it are no
    longer independent mistakes.
    """
    res = next((r for r in results if r.name == "texture"), None)
    if res is None or res.status not in ("ok", "degraded"):
        return
    doc = read_json(ctx.out / "texture/texture.json")
    if not doc:
        return
    keep = manifest_url_set(doc)
    # A manifest that named nothing would make every file an orphan. Refuse.
    if not keep:
        print("  WARN texture.json references no images; skipping prune")
        return
    tex_dir = ctx.out / "texture"
    for f in sorted(tex_dir.glob("*.jpg")):
        if f.name not in keep:
            f.unlink(missing_ok=True)
            ctx.log("  removed orphan texture {0}".format(f.name))


def _staged_products(ctx: Ctx) -> List[str]:
    """The products that actually have files waiting to be promoted.

    This -- not "which run_* function returned" -- is the right definition of
    "regenerated this run": a product with no staged files cannot be rolled
    back and its index entry already describes the published copy, so
    validating it before the promote would be judging bytes this run is not
    responsible for.  It is also how a soft failure that already rolled itself
    back drops out of the list for free.
    """
    staged = {str(rel).replace("\\", "/") for rel in ctx.staging.produced}
    return [name for name, prefix in _STAGE_PREFIX.items()
            if any(rel.startswith(prefix) for rel in staged)]


def _validate_before_promote(ctx: Ctx, results: List[ProductResult]
                             ) -> List[str]:
    """Validate the staged tree PER PRODUCT and roll back only what failed.

    WHY THIS RUNS HERE.  Validation used to run in CI as a separate step AFTER
    the publish, over the whole tree at once, so its only verdict was "fail the
    workflow".  Footgun 50 and footgun 51 are both the same accident from
    different causes -- a frozen seed set's ar_index running off the end of a
    shrinking NOAA region list, and NOAA keying a sunspot at latitude 98 -- and
    each one discarded the five products CI had just built CORRECTLY, leaving
    the site 11-13 h stale on everything.  Six of forty-four runs.

    ``overlay_tree`` reads staging-over-published, which is exactly what the
    tree will be after ``promote()``, so a product can be judged and reverted
    on its own while the rest still publish.  Its index entry then becomes the
    same ``degraded`` fallback a raised stage gets (Task 2's _fallback_status),
    with the failing check names in ``last_error``.

    DEPENDENCY RULE.  ``events`` and ``pfss`` both address ``ar/regions.json``
    BY POSITION, so if active_regions reverts to the published copy they have
    to be re-judged against that copy -- not rolled back transitively, because
    an ar_index that addressed five regions is perfectly valid if the published
    list also has five.  ``validate.plan_rollbacks`` owns that decision and the
    loop below iterates it to a fixed point.

    Returns the names rolled back, for ``last_attempt_status``.
    """
    from .validate import (failing_checks, overlay_tree, plan_rollbacks,
                           product_ok, validate_products)

    pending = _staged_products(ctx)
    if not pending:
        return []
    tree = overlay_tree(ctx.staging.dir, ctx.out)
    print("[validate] {0} staged product(s) against the tree as it will be "
          "after promote".format(len(pending)))

    by_name = {r.name: r for r in results}
    rolled: List[str] = []
    todo = set(pending)
    while todo:
        reports = validate_products(tree, strict=True, products=sorted(todo))
        failures = {name: failing_checks(rep) for name, rep in reports.items()
                    if not product_ok(rep, strict=True)}
        for name, rep in sorted(reports.items()):
            if name in failures:
                continue
            print("  {0:15s} OK   ({1} check(s))".format(
                name, len(rep.lines)))
        roll, recheck = plan_rollbacks(failures)
        for name in sorted(roll):
            checks = failures[name] or ["strict: warnings"]
            # LOUD, per footgun 32: degrade quietly for the guest, never
            # quietly for the operator.  A rolled-back product looks exactly
            # like a healthy run in every other line of this log.
            print("  {0:15s} INVALID -- rolling back {1} staged file(s)".format(
                name, ctx.staging.rollback(_STAGE_PREFIX[name])))
            for line in checks[:10]:
                print("      FAIL {0}".format(line))
            if len(checks) > 10:
                print("      ... and {0} more".format(len(checks) - 10))
            entry = _existing_product(
                ctx, name,
                failure="validation failed: {0}".format(checks[0]))
            entry.last_error = "validation failed: " + "; ".join(checks[:5])
            if name in by_name:
                results[results.index(by_name[name])] = entry
            else:                                          # pragma: no cover
                results.append(entry)
            by_name[name] = entry
            rolled.append(name)
        # Anything that consumed a rolled-back product is re-judged against
        # the published copy it will now be served beside.  Nothing else is:
        # re-running the whole set would re-download and re-decode a texture
        # tree for no new information.
        todo = {n for n in recheck if n not in rolled}
    return rolled


def cmd_all(args: argparse.Namespace) -> int:
    ctx = make_ctx(args)
    ctx.staging.reset()
    print("sol pipeline {0} run {1} -> {2}".format(
        PIPELINE_VERSION, ctx.run_id, ctx.out))
    warn_max_frames(ctx)
    results: List[ProductResult] = []
    failures: List[str] = []
    soft_failures: List[str] = []
    ss: Optional[pfss_seeds.SeedSet] = None

    def failed(name: str, exc: Exception) -> None:
        """Un-stage the half-written product and fall back to what is served.

        ``exc`` is carried into the index entry so the served product says
        ``degraded`` with the reason, rather than ``ok`` with "not regenerated
        this run" -- which is what a stage that RAISED used to publish.
        """
        print("  {0} FAILED: {1}".format(name, exc))
        ctx.staging.rollback(_STAGE_PREFIX[name])
        failures.append(name)
        results.append(_existing_product(ctx, name, failure=exc))

    try:
        try:
            res, ss = run_pfss(ctx)
            results.append(res)
        except Exception as exc:
            failed("pfss", exc)

        for name, fn in (("active_regions", lambda: run_regions(ctx, ss)),
                         ("ephemeris", lambda: run_ephem(ctx))):
            try:
                results.append(fn())
            except Exception as exc:
                failed(name, exc)

        # SOFT failure, same reasoning as texture below: DONKI has no SLA and
        # must never cost us a PFSS publish.
        try:
            results.append(run_events(ctx))
        except Exception as exc:                              # noqa: BLE001
            import traceback
            if ctx.verbose:
                traceback.print_exc()
            print("  events FAILED: {0}".format(exc))
            ctx.staging.rollback(_STAGE_PREFIX["events"])
            soft_failures.append("events")
            # SOFT means "does not change the exit code", NOT "reports ok":
            # the index entry still has to say the stage raised.
            results.append(_existing_product(ctx, "events", failure=exc))

        region_count = next((r.extra.get("count") for r in results
                             if r.name == "active_regions"), None)
        try:
            results.append(run_stats(ctx, region_count))
        except Exception as exc:
            failed("stats", exc)

        if ctx.with_texture:
            try:
                results.append(run_texture(ctx))
            except Exception as exc:
                # SOFT failure: see the module docstring.  SDO's web server
                # being down must not cost us a PFSS publish.
                import traceback
                if ctx.verbose:
                    traceback.print_exc()
                print("  texture FAILED: {0}".format(exc))
                ctx.staging.rollback(_STAGE_PREFIX["texture"])
                soft_failures.append("texture")
                results.append(_existing_product(ctx, "texture", failure=exc))

        invalid = _validate_before_promote(ctx, results)

        attempt = "ok"
        rolled = failures + soft_failures + invalid
        if rolled:
            attempt = "partial:" + ",".join(rolled)
        elif any(r.status in ("degraded", "stale")
                 for r in results if r.name != "texture"):
            # The texture's own status is excluded on purpose: a 20 h old AIA
            # frame is a cosmetic wobble, not a degraded data run.
            attempt = "degraded"
        # index.json is ALWAYS written, even when everything else failed: it is
        # the app's heartbeat and its only way to learn the data is stale.
        ctx.staging.write_json("index.json",
                               build_index(ctx, results, attempt))
        moved = ctx.staging.promote()
    except Exception as exc:                                  # noqa: BLE001
        # The ONLY non-zero exit: nothing was promoted and no index was
        # written, so the app has no heartbeat and the workflow must not
        # publish.  Everything softer than this -- a stage that raised, a
        # product rolled back for failing validation -- exits 0 with an
        # honest index; see the exit-code contract in the module docstring.
        import traceback
        traceback.print_exc()
        print("[publish] NOTHING PROMOTED: {0}".format(exc))
        return 1
    finally:
        ctx.staging.cleanup()

    # OUTSIDE the try above: by now a tree WAS promoted and an index written,
    # so a prune error must not print "NOTHING PROMOTED" and exit 1 -- that
    # would skip the CI publish of a perfectly good tree. A failed prune only
    # leaves orphan files behind, which the next run's prune removes.
    try:
        _prune_orphan_frames(ctx, results)
        _prune_orphan_textures(ctx, results)
    except Exception as exc:                                  # noqa: BLE001
        print("  WARN orphan prune failed after a successful promote: "
              "{0}: {1}".format(type(exc).__name__, exc))

    print("[publish] {0} file(s) into {1}".format(len(moved), ctx.out))
    for r in results:
        print("  {0:15s} {1:9s} {2}".format(r.name, r.status, r.note or ""))
    print("  last_attempt_status {0}".format(attempt))
    return 0


_SINGLE_TO_PRODUCT = {"pfss": "pfss", "ephem": "ephemeris",
                      "regions": "active_regions", "stats": "stats",
                      "texture": "texture", "events": "events"}


def _single(args: argparse.Namespace, which: str) -> int:
    ctx = make_ctx(args)
    ctx.staging.reset()
    warn_max_frames(ctx)
    name = _SINGLE_TO_PRODUCT[which]
    results: List[ProductResult] = []
    rc = 0
    try:
        try:
            if which == "pfss":
                res, _ = run_pfss(ctx)
            elif which == "ephem":
                res = run_ephem(ctx)
            elif which == "regions":
                res = run_regions(ctx, None)
            elif which == "texture":
                res = run_texture(ctx)
            elif which == "events":
                res = run_events(ctx)
            else:
                res = run_stats(ctx, None)
            results.append(res)
            if res.status == "failed":
                rc = 1
        except Exception as exc:
            import traceback
            traceback.print_exc()
            print("  {0} FAILED: {1}".format(which, exc))
            ctx.staging.rollback(_STAGE_PREFIX[name])
            results.append(_existing_product(ctx, name, failure=exc))
            rc = 1
        if which == "texture":
            patch_index_texture(ctx, results[0])
        else:
            ctx.staging.write_json("index.json", build_index(
                ctx, results, "ok" if rc == 0 else "partial:" + which))
        moved = ctx.staging.promote()
        _prune_orphan_frames(ctx, results)
        _prune_orphan_textures(ctx, results)
    finally:
        ctx.staging.cleanup()
    print("[publish] {0} file(s) into {1}".format(len(moved), ctx.out))
    return rc


def cmd_plan(args: argparse.Namespace) -> int:
    import contextlib
    ctx = make_ctx(args)
    want_json = bool(getattr(args, "json", False))
    # With --json, stdout must be parseable, so progress chatter goes to stderr.
    with contextlib.redirect_stdout(sys.stderr if want_json else sys.stdout):
        ss = acquire_seed_set(ctx)
        slots = pfss_timeline.resolve_slots(
            ctx.now, WINDOW_HOURS, FRAME_SPACING_HOURS, GONG_TOLERANCE_HOURS,
            simulate_gong_outage=ctx.simulate_gong_outage,
            verbose=ctx.verbose)
    if want_json:
        print(json_dumps({
            "now_iso": iso_z(ctx.now),
            "seed_set_id": ss.seed_set_id,
            "n_seeds": ss.n_lines,
            "n_bg": ss.n_bg,
            "srs_epoch_date": (ss.srs_epoch.isoformat() if ss.srs_epoch
                               else None),
            "slots": pfss_timeline.slots_to_json(slots),
        }))
        return 0
    print("now {0} (snapped to {1})".format(
        iso_z(ctx.now), iso_z(pfss_timeline.snap_down(ctx.now))))
    print("seed_set_id {0}  n_seeds {1} ({2} background)  srs {3}".format(
        ss.seed_set_id, ss.n_lines, ss.n_bg,
        ss.srs_epoch.isoformat() if ss.srs_epoch else "-"))
    print(pfss_timeline.plan_table(slots))
    resolved = sum(1 for s in slots if s.resolved)
    print("{0}/{1} slot(s) resolved, {2} distinct magnetogram(s)".format(
        resolved, len(slots), len(pfss_timeline.unique_keys(slots))))
    return 0 if resolved >= MIN_FRAMES_TO_PUBLISH else 1


def cmd_probe(args: argparse.Namespace) -> int:
    ctx = make_ctx(args)
    rc = 0
    print("[SRS]")
    regions, epoch, source = srs_src.newest_regions(
        ctx.cache / "srs", simulate_outage=ctx.simulate_srs_outage)
    if epoch is None:
        print("  UNAVAILABLE")
        rc = 1
    else:
        print("  source {0}, issued {1}, {2} region(s)".format(
            source, epoch.isoformat(), len(regions)))
        for r in regions[:12]:
            print("    AR{0}  lat {1:+3d}  cLon {2:3d}  area {3:5d}  "
                  "{4:6s} {5}".format(r["rnumber"], r["lat"], r["cLon"],
                                      r["area"], r["zurich"], r["magtype"]))
        if len(regions) > 12:
            print("    ... {0} more".format(len(regions) - 12))

    print("[GONG]")
    # Say which path is being exercised. Without this, a green probe leaves you
    # unable to tell whether NSO unblocked us or the relay is doing the work --
    # and a red one leaves you unable to tell whether the relay is even wired
    # up (see docs/GONG-RELAY.md and footgun 33).
    if gong_src.relay_enabled():
        from .config import GONG_PROXY_BASE, GONG_PROXY_INDEX, GONG_PROXY_TOKEN
        print("  via relay {0} (token {1})".format(
            GONG_PROXY_BASE, "set" if GONG_PROXY_TOKEN else "MISSING"))
        # Which relay shape is in force (docs/GONG-RELAY.md): the Worker
        # (Option A) fetches gong2.nso.edu live so a directory listing just
        # works, while a static mirror (Option D) needs a synthetic index
        # file appended to every directory request -- say which so a green or
        # red probe is diagnosable instead of "should work".
        print("  directory index: {0}".format(
            GONG_PROXY_INDEX if GONG_PROXY_INDEX else "none (live listing expected)"))
    else:
        print("  direct to {0} (no relay configured)".format(GONG_BASE))
    cand = gong_src.gong_list(ctx.now)
    if not cand:
        print("  UNAVAILABLE (no listing)")
        rc = 1
    else:
        print("  {0} file(s) across 3 day directories; newest 5:".format(
            len(cand)))
        for dt, url in cand[-5:]:
            print("    {0}  age {1:5.2f} h  {2}".format(
                iso_z(dt), age_hours(dt, ctx.now),
                gong_src.gong_file_key(url)))
        newest_age = age_hours(cand[-1][0], ctx.now)
        ok = newest_age < GONG_TOLERANCE_HOURS
        print("  newest magnetogram age {0:.2f} h -> {1}".format(
            newest_age, "OK" if ok else "STALE (> tolerance)"))
        if not ok:
            rc = 1

    print("[SWPC digest endpoints]")
    from .config import F107_URL, SUNSPOTS_URL, XRAY_FLARES_URL
    from .io_utils import http_get_json
    for label, url in (("sunspots", SUNSPOTS_URL), ("flares", XRAY_FLARES_URL),
                       ("f10.7", F107_URL)):
        try:
            data = http_get_json(url)
            n = len(data) if isinstance(data, list) else 1
            print("  {0:9s} OK ({1} record(s))".format(label, n))
        except Exception as exc:
            print("  {0:9s} FAIL {1}".format(label, exc))
            rc = 1
    return rc


def cmd_validate(args: argparse.Namespace) -> int:
    from .validate import validate
    # Orphans are checked here and nowhere else: this command runs against a
    # PROMOTED tree, where the pruner has already been.  The pre-promote pass
    # inside `all` must not (an orphan is normal until the prune runs), and
    # --url mode cannot (no directory listing over HTTP).
    ok, text = validate(root=args.root, base_url=args.url,
                        strict=bool(args.strict), verbose=bool(args.verbose),
                        check_orphans=bool(args.root))
    print("[validate] {0}".format(args.url or args.root or "."))
    print(text)
    return 0 if ok else 1


# ─────────────────────────────────────────────────────────────────────────────
# Argument parsing
# ─────────────────────────────────────────────────────────────────────────────

def _add_common(p: argparse.ArgumentParser, *, pfss_flags: bool = True) -> None:
    p.add_argument("--out", default=DEFAULT_OUT,
                   help="output data root (default: %(default)s)")
    p.add_argument("--cache", default=CACHE_DIR,
                   help="cache root (default: %(default)s)")
    p.add_argument("-v", "--verbose", action="store_true")
    # Above the pfss_flags gate on purpose: the outage drill has to be
    # reachable from `pipeline events`, which does not take the PFSS flags.
    p.add_argument("--simulate-donki-outage", action="store_true",
                   help="pretend DONKI is down (exercises the events cache "
                        "and the rollback-to-published path)")
    # TEX_HIST_MAX_NEW_PER_RUN exists to protect a ~9 minute CI job. A
    # workstation has no such limit, so warming the whole 72 h window in one
    # go (95 frames, ~13 min measured) and publishing it is the fast way to
    # give CI a complete window to seed from.
    p.add_argument("--max-new-textures", type=int, default=None, metavar="N",
                   help="override the per-run cap on NEW history texture "
                        "frames (default {0}; use a large number locally to "
                        "fill the whole window)".format(
                            TEX_HIST_MAX_NEW_PER_RUN))
    if not pfss_flags:
        return
    p.add_argument("--max-frames", type=int, default=None,
                   help="LOCAL QUICK-TEST FLAG: use only the N newest slots. "
                        "It also PRUNES: every published frame f<NN>.bin at "
                        "or past N is unlinked from --out, and CI cannot "
                        "retrace field lines (footgun 33), so against a live "
                        "tree that deletion is permanent. Point --out at a "
                        "scratch directory. Deliberately NOT exposed as a "
                        "data.yml workflow_dispatch input for that reason.")
    p.add_argument("--keep-npz", action="store_true",
                   help="do not prune old traced-frame caches")
    p.add_argument("--from-cache", action="store_true",
                   help="re-export from cached npz: no network, no PFSS solve")
    p.add_argument("--force", action="store_true",
                   help="ignore traced-frame caches and retrace")
    p.add_argument("--simulate-gong-outage", type=int, default=0,
                   metavar="N", help="pretend the N newest slots have no GONG")
    p.add_argument("--simulate-srs-outage", action="store_true",
                   help="pretend SRS is down (exercises the seed cache)")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python -m pipeline",
        description="Sol data pipeline {0}".format(PIPELINE_VERSION))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser(
        "all", help="build every product + index.json",
        description="Build every product, validate the staged tree product by "
                    "product, promote what passed, and write index.json. "
                    "EXIT CODE: 0 whenever a tree was promoted and index.json "
                    "written -- including runs with a failed stage or a "
                    "rolled-back product; non-zero ONLY when nothing was "
                    "promoted. Read products.<name>.status, .last_error and "
                    "last_attempt_status in index.json to tell a clean run "
                    "from a degraded one.")
    _add_common(p)
    p.add_argument("--with-texture", action="store_true",
                   help="also build texture/ (default ON in the CI workflow)")
    p.add_argument("--with-hires", action="store_true",
                   help="also build the opt-in high-res newest-frame map per "
                        "channel (only takes effect with --with-texture; "
                        "off by default everywhere -- CI included, see "
                        "TEX_HIRES_* in config.py)")
    p.add_argument("--with-near-side", action="store_true",
                   help="also build the 4096x4096 near-side detail window for "
                        "EVERY timeline slot (only takes effect with "
                        "--with-texture). Raises the source to 4096 px for "
                        "history frames too, which is required -- at 2048 the "
                        "window would be an upsample. ~30 s per slot per "
                        "channel, so a cold 19x5 fill is ~50 min; see "
                        "TEX_NEAR_* in config.py")
    p.set_defaults(func=cmd_all)

    p = sub.add_parser("pfss", help="PFSS field-line frames")
    _add_common(p)
    p.set_defaults(func=lambda a: _single(a, "pfss"))

    p = sub.add_parser("ephem", help="spacecraft ephemerides")
    _add_common(p, pfss_flags=False)
    p.set_defaults(func=lambda a: _single(a, "ephem"))

    p = sub.add_parser("regions", help="active-region table")
    _add_common(p)
    p.set_defaults(func=lambda a: _single(a, "regions"))

    p = sub.add_parser("stats", help="solar-activity digest")
    _add_common(p, pfss_flags=False)
    p.set_defaults(func=lambda a: _single(a, "stats"))

    p = sub.add_parser("texture", help="AIA 171 Carrington sphere texture")
    _add_common(p, pfss_flags=False)
    p.add_argument("--with-hires", action="store_true",
                   help="also build the opt-in high-res newest-frame map per "
                        "channel (off by default -- see TEX_HIRES_* in "
                        "config.py; expect several extra minutes, "
                        "footgun-grade reprojection cost at 8192x4096)")
    p.add_argument("--with-near-side", action="store_true",
                   help="also build the 4096x4096 near-side detail window for "
                        "EVERY timeline slot (only takes effect with "
                        "--with-texture). Raises the source to 4096 px for "
                        "history frames too, which is required -- at 2048 the "
                        "window would be an upsample. ~30 s per slot per "
                        "channel, so a cold 19x5 fill is ~50 min; see "
                        "TEX_NEAR_* in config.py")
    p.set_defaults(func=lambda a: _single(a, "texture"))

    p = sub.add_parser("events", help="flare + CME catalog (CCMC DONKI)")
    _add_common(p, pfss_flags=False)
    p.set_defaults(func=lambda a: _single(a, "events"))

    p = sub.add_parser("plan", help="print the slot table")
    _add_common(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("probe-sources", help="upstream health check")
    _add_common(p)
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("validate", help="validate a data tree")
    p.add_argument("--root", default=None, help="local data directory")
    p.add_argument("--url", default=None, help="base URL of a published tree")
    p.add_argument("--strict", action="store_true",
                   help="treat warnings as failures")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_validate)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "validate" and not (args.root or args.url):
        args.root = DEFAULT_OUT
    try:
        return int(args.func(args))
    except PipelineError as exc:
        print("PIPELINE ERROR: {0}".format(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":                                # pragma: no cover
    raise SystemExit(main())
