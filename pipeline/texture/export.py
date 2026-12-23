"""The latest AIA 171 disk, reprojected onto a Carrington equirectangular map.

Why this product exists
----------------------
The app drapes this JPEG on a three.js sphere.  Because the texture and the
PFSS field lines are BOTH expressed in HeliographicCarrington, the app orients
both with the same per-frame ``quat_carr_to_ecl`` and they register by
construction -- no independent alignment to get wrong.

Output contract (``sol.texture/1``)
----------------------------------
2048x1024 plate carree (CAR).  Column 0's pixel CENTER is Carrington longitude
0.0879 deg -- i.e. the left EDGE of column 0 is longitude 0 -- and longitude
increases left to right to 360 at the right edge.  Row 0 is the TOP of the
picture and is +90 deg latitude (north up).  Formulae::

    lon_deg = (x + 0.5) * 360/2048           x = 0..2047, left to right
    lat_deg = 90 - (y + 0.5) * 180/1024      y = 0..1023, top to bottom

Source image: (b) from the plan
-------------------------------
The GSFC browse JPGs, not FITS via Fido.  Reasons: no VSO/JSOC dependency in
CI (Fido is the flakiest thing in the whole pipeline), 700 KB and ~1 s to
fetch, and a synthesized WCS is honest to well under one output pixel
(0.176 deg = 2200 km at disk center) which is all a 2048x1024 texture can
resolve.  Real FITS via ``Fido.search(a.Instrument.aia,
a.Wavelength(171*u.AA))`` remains the documented alternative if
sub-arcsecond WCS ever matters.

Three properties of the browse JPGs, all VERIFIED EMPIRICALLY (2026-08-23):

1. *Solar north is already up* -- the P angle is applied.  Tested by predicting
   the pixel position of the four cataloged active regions under six
   hypotheses (P applied / +P / -P, crossed with row order) and scoring each by
   the image brightness there (ARs are bright in 171).  North-up + row 0 = top
   scored 140.2; the next best hypothesis scored 110.3.  With P = 18.62 deg
   that day the test had plenty of leverage.  Consequently ``rotation_angle=0``
   and the PIL array (row 0 = top) is flipped into FITS bottom-up order.
2. *Fixed plate scale, disk centered.*  A limb-ring fit gave radius 788.9 px and
   a center 6.6 px from the image center, against 790.5 px predicted from
   sunpy's ``angular_radius`` at 1.2"/px -- 0.2% agreement.  So the nominal
   scale is used (a self-calibrated scale would be biased ~1% high by the 171
   limb-brightening shell at ~1.008 R_sun, and would jitter run to run); the
   fit is kept as a per-run SANITY CHECK that fails loudly if GSFC ever
   re-crops the browse product.
3. *The far side is genuinely absent.*  ``reproject_interp``'s default
   ``roundtrip_coords=True`` is what keeps the far side out: the forward
   transform alone would alias far-side longitudes onto their near-side
   mirrors, because the 2D Helioprojective WCS drops the distance coordinate.
   Measured finite fraction 0.4973 -- 1.0 would have meant aliasing, and that
   number is asserted every run.

Far side
--------
v1 fills it with a quiet-sun base sampled from the real image (so the seam
tracks the current brightness) and cross-fades the near side into it over the
last 15 deg.  ``far_side: "quiet"``, ``far_side_max_age_hours: null`` -- the
app must not claim the far side is observed.

FUTURE (P2.x): a rolling far-side mosaic.  Keep the last ~13 days of near-side
reprojections, composite them cos-weighted by |lon - L0_then| into the far
side, and report the real ``far_side_max_age_hours``.  Deliberately NOT built
here: it needs a cache of full reprojections and a decision about how to
handle a 13-day-old active region that has since decayed.
"""

from __future__ import annotations

import io
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import List, Optional, Tuple

import numpy as np

from ..config import (JSOC_HMI_BASE, JSOC_NATIVE_RES,
                      PIPELINE_VERSION, SCHEMA_TEXTURE, SDO_BROWSE_BASE,
                      SDO_LATEST_BASE, TEX_AR_MAX_SUBEARTH_DEG,
                      TEX_AR_OFFSET_WARN_DEG, TEX_FARSIDE_NOISE_AMP,
                      TEX_FARSIDE_NOISE_TERMS, TEX_FARSIDE_SEED,
                      TEX_FEATHER_DEG, TEX_HIRES_JPEG_QUALITY,
                      TEX_HIRES_MAX_BYTES,
                      TEX_HIRES_SRC_RES, TEX_HIRES_W,
                      TEX_HIRES_H, TEX_JPEG_QUALITY, TEX_LAT_FADE_DEG,
                      TEX_LIMB_CENTER_TOL_PX, TEX_LIMB_RADIUS_TOL,
                      TEX_MAX_BYTES, TEX_MAX_OBS_AGE_HOURS,
                      TEX_MAX_SOURCE_TRIES, TEX_MIN_DISK_MEAN, TEX_OUT_H,
                      TEX_OUT_W, TEX_HIST_H, TEX_HIST_MAX_BYTES, TEX_HIST_W,
                      TEX_HIST_TOLERANCE_HOURS,
                      TEX_POLE_FADE_DEG, TEX_POLE_FLOOR,
                      TEX_QUIET_ANNULUS_DEG, TEX_QUIET_PERCENTILE,
                      TEX_COVER_OVER_TOL, TEX_COVER_UNDER_TOL,
                      TEX_REPROJECT_BLOCK_ROWS,
                      TEX_NEAR_FULL_W, TEX_NEAR_FULL_H, TEX_NEAR_W,
                      TEX_NEAR_H, TEX_NEAR_JPEG_QUALITY,
                      TEX_NEAR_MAX_BYTES, TEX_NEAR_SRC_RES,
                      TEX_CHANNELS, TEX_OFFLIMB_INNER, TEX_OFFLIMB_QUALITY,
                      TEX_OFFLIMB_SIZE, TEX_OFFLIMB_SIZES,
                      TEX_LIMB_FIT_RES,
                      TEX_MAIN_SRC_RES, TEX_SRC_RES, tex_src_scale)
from ..io_utils import (PipelineError, age_hours, http_get_full, human_bytes,
                        iso_z, unix_s)

def jpeg_name(code: str) -> str:
    """File name for one channel's Carrington map.

    Keyed on the SDO product CODE rather than a wavelength, because HMIB and
    HMIIC have no wavelength -- they are a magnetogram and a colorized
    continuum image.
    """
    return "sdo{0}_carrington_{1}x{2}.jpg".format(code, TEX_OUT_W, TEX_OUT_H)


def slot_stamp(target: datetime) -> str:
    """Compact UTC stamp used in history-frame file names."""
    return target.astimezone(timezone.utc).strftime("%Y%m%dT%H%MZ")


def hires_jpeg_name(code: str) -> str:
    """File name for one channel's OPT-IN high-resolution Carrington map.

    Newest-frame only (no target-time stamp needed, unlike hist_jpeg_name):
    there is exactly one of these per channel at any moment, so it is
    overwritten in place on every run the same way jpeg_name's normal map is.
    """
    return "sdo{0}_carrington_hires_{1}x{2}.jpg".format(
        code, TEX_HIRES_W, TEX_HIRES_H)


def near_jpeg_name(code: str, target: datetime) -> str:
    """File name for one channel's NEAR-SIDE WINDOW at one timeline slot.

    Time-keyed for exactly the reasons hist_jpeg_name is (see below): every one
    of the 19 slots gets a window, indices shift every run, and "already
    published" has to be a filename existence check.

    Note the newest slot gets a time-keyed name here too, unlike the full-sphere
    newest map (jpeg_name), whose name is deliberately stable. That kills
    footgun 36's demotion trap for this product: when the window advances, the
    previous newest slot becomes a history slot whose published url already
    names the right file with the right content, so there is nothing to rebuild
    and no way to publish two target times pointing at one file. The cost is
    that this file is rewritten on every run while its slot is still the newest
    one, which is 5 files a run and nothing to worry about.
    """
    return "sdo{0}_carr_near_{1}x{2}_{3}.jpg".format(
        code, TEX_NEAR_W, TEX_NEAR_H, slot_stamp(target))


NEAR_NAME_RE = re.compile(
    r"^sdo(?P<code>[A-Za-z0-9]+)_carr_near_\d+x\d+_"
    r"(?P<stamp>\d{8}T\d{4}Z)\.jpg$")


def hist_jpeg_name(code: str, target: datetime) -> str:
    """File name for one channel at one timeline slot.

    Keyed on the slot's TARGET TIME, never on its index.  Indices shift every
    run -- slot 18 becomes slot 17 four hours later -- so an index-keyed name
    would make every file look new and defeat the reuse that keeps this stage
    inside the CI budget.  A time-keyed name is stable, so "already published"
    is a filename existence check and pruning is "outside the window".
    """
    return "sdo{0}_carr_{1}x{2}_{3}.jpg".format(
        code, TEX_HIST_W, TEX_HIST_H, slot_stamp(target))


HIST_NAME_RE = re.compile(
    r"^sdo(?P<code>[A-Za-z0-9]+)_carr_\d+x\d+_"
    r"(?P<stamp>\d{8}T\d{4}Z)\.jpg$")


def channel_for(code: str) -> dict:
    """The TEX_CHANNELS entry for a product code."""
    for ch in TEX_CHANNELS:
        if ch["code"] == code:
            return ch
    raise PipelineError("unknown texture channel {0!r}".format(code))


DEFAULT_CODE = TEX_CHANNELS[0]["code"]
JPEG_NAME = jpeg_name(DEFAULT_CODE)
PRODUCT_CODE = DEFAULT_CODE
_BROWSE_RE_TMPL = r'href="(\d{{8}}_\d{{6}}_{res}_{prod}\.jpg)"'
_JSOC_RE_TMPL = r'href="(\d{{8}}_\d{{6}}_{prod}_4k\.jpg)"'


# ─────────────────────────────────────────────────────────────────────────────
# Source selection
# ─────────────────────────────────────────────────────────────────────────────

class SourceImage(object):
    """One fetched full-disk browse JPG plus its provenance."""

    def __init__(self, rgb: np.ndarray, obstime: datetime, url: str,
                 kind: str, nbytes: int) -> None:
        # (ny, nx, 3) float32, row 0 = the TOP of the picture
        self.rgb = rgb
        self.obstime = obstime
        self.url = url
        self.kind = kind                # "browse" | "latest"
        self.nbytes = nbytes


def _is_jsoc(code: str) -> bool:
    return channel_for(code).get("source") == "jsoc"


def _browse_dir(day: datetime, jsoc: bool = False) -> str:
    return "{0}/{1:04d}/{2:02d}/{3:02d}/".format(
        JSOC_HMI_BASE if jsoc else SDO_BROWSE_BASE, day.year, day.month,
        day.day)


_DAY_LISTING: dict = {}


def _day_listing(day: datetime, jsoc: bool = False) -> str:
    """One browse day-directory listing, fetched at most once per process.

    The listing is ~1.6 MB and holds every product at every resolution (11,026
    files on a measured day), so all five channels and all 19 slots come out of
    the SAME document.  Without this cache a 72 h window would re-download it
    5 x 4 = 20 times, 33 MB, for data already in hand.
    """
    base = _browse_dir(day, jsoc)
    if base not in _DAY_LISTING:
        try:
            body, _ = http_get_full(base, timeout=30.0)
            _DAY_LISTING[base] = body.decode("utf-8", "replace")
        except Exception as exc:                          # noqa: BLE001
            # Loud, not silent: a blocked or moved archive must not read the
            # same as a genuinely empty day (the lesson of footgun 32).
            print("  browse listing {0}: {1}".format(base, exc))
            _DAY_LISTING[base] = ""
    return _DAY_LISTING[base]


def browse_candidates(now: datetime, days: int = 2,
                      code: str = None, src_res: int = TEX_SRC_RES
                      ) -> List[Tuple[datetime, str]]:
    """(obstime, url) for every browse frame in the last ``days`` day dirs.

    Sorted oldest first.  Frames dated in the future are dropped: the day
    directory for "today" is written in UT and a clock skew would otherwise let
    us pick an image that does not exist yet.

    ``src_res`` selects which of SDO's published resolutions to list (2048 for
    the normal per-frame maps, 4096 -- TEX_HIRES_SRC_RES -- for the opt-in
    high-res newest map); both live in the same day-directory listing, so
    ``_day_listing``'s one-fetch-per-process cache still covers both.
    """
    code = code or DEFAULT_CODE
    jsoc = _is_jsoc(code)
    if jsoc:
        # JSOC publishes full size at 4096 only; _load_rgb downsamples to the
        # resolution the caller asked for, which reproduces GSFC's 2048 still
        # (itself the 4096 native downsampled by two).
        pat = re.compile(_JSOC_RE_TMPL.format(
            prod=re.escape(channel_for(code)["jsoc_product"])))
    else:
        pat = re.compile(_BROWSE_RE_TMPL.format(res=src_res, prod=code))
    out: List[Tuple[datetime, str]] = []
    for d in range(days):
        day = now - timedelta(days=d)
        base = _browse_dir(day, jsoc)
        for name in pat.findall(_day_listing(day, jsoc)):
            try:
                t = datetime.strptime(name[:15], "%Y%m%d_%H%M%S").replace(
                    tzinfo=timezone.utc)
            except ValueError:
                continue
            if t <= now + timedelta(minutes=5):
                out.append((t, base + name))
    out.sort(key=lambda kv: kv[0])
    return out


def fetch_source_at(target: datetime, code: str = None,
                    tolerance_hours: float = TEX_HIST_TOLERANCE_HOURS,
                    verbose: bool = False,
                    src_res: int = TEX_SRC_RES) -> SourceImage:
    """The browse frame closest to ``target``, walking outward on failure.

    Used for the history slots.  Unlike ``fetch_source`` this never falls back
    to ``latest_*.jpg``: a slot whose own hour cannot be fetched must be left
    unfilled, because silently substituting today's Sun for a three-day-old one
    is the exact dishonesty per-frame textures exist to remove.
    """
    code = code or DEFAULT_CODE
    # The target can sit in the previous UT day, so ask for both.
    cands = [(t, u) for (t, u) in browse_candidates(target, days=2, code=code,
                                                     src_res=src_res)
             if abs((t - target).total_seconds()) <= tolerance_hours * 3600.0]
    if not cands:
        raise PipelineError(
            "no {0} browse frame within {1:.1f} h of {2}".format(
                code, tolerance_hours, iso_z(target)))
    cands.sort(key=lambda kv: abs((kv[0] - target).total_seconds()))
    skipped: List[str] = []
    for t, url in cands[:TEX_MAX_SOURCE_TRIES]:
        name = url.rsplit("/", 1)[-1]
        try:
            raw, _ = http_get_full(url, timeout=60.0)
            rgb = _load_rgb(raw, src_res, code)
        except Exception as exc:                          # noqa: BLE001
            skipped.append("{0}: {1}".format(name, exc))
            continue
        mean = disk_mean(rgb)
        if mean < TEX_MIN_DISK_MEAN:
            skipped.append("{0}: disk mean {1:.1f} (eclipse?)".format(
                name, mean))
            continue
        if skipped and verbose:
            print("      skipped {0}: {1}".format(len(skipped),
                                                  "; ".join(skipped[:2])))
        return SourceImage(rgb, t, url, "jsoc" if _is_jsoc(code) else "browse",
                           len(raw))
    raise PipelineError(
        "every candidate near {0} was unusable ({1})".format(
            iso_z(target), "; ".join(skipped[:3]) or "none tried"))


def _load_rgb(raw: bytes, src_res: int, code: str) -> np.ndarray:
    """Decode one fetched still at ``src_res``.

    GSFC publishes every resolution, so its stills are asserted at exactly the
    size asked for. JSOC has only 4096 at full size: it is asserted at 4096
    and then downsampled, which is how GSFC made its own 2048 HMI still.
    """
    if not _is_jsoc(code):
        return _decode(raw, src_res=src_res)
    arr = _decode(raw, src_res=JSOC_NATIVE_RES)
    if src_res == JSOC_NATIVE_RES:
        return arr
    from PIL import Image
    img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8))
    return np.asarray(img.resize((src_res, src_res), Image.LANCZOS),
                      dtype=np.float32)


def _decode(raw: bytes, src_res: int = TEX_SRC_RES) -> np.ndarray:
    """Decode a browse JPG and assert it is ``src_res`` square.

    PARAMETERIZED rather than loosened: a silently wrong-sized source (SDO
    re-cropping the browse product, or a caller passing the wrong resolution
    for the still it actually fetched) is exactly what this assert exists to
    catch, for either the normal 2048 px source or the high-res 4096 px one.
    """
    from PIL import Image
    img = Image.open(io.BytesIO(raw))
    arr = np.asarray(img.convert("RGB"), dtype=np.float32)
    if arr.shape[0] != src_res or arr.shape[1] != src_res:
        raise PipelineError(
            "source image is {0}x{1}, expected {2}x{2}".format(
                arr.shape[1], arr.shape[0], src_res))
    return arr


def disk_mean(rgb: np.ndarray) -> float:
    """Mean brightness of the central half, which is always inside the disk.

    The cheap eclipse test: SDO passes through Earth's shadow twice a year for
    up to ~72 min a day and the browse JPGs published during those windows are
    essentially black.  Reprojecting one would ship a black Sun that every
    other check would happily pass.
    """
    n = rgb.shape[0]
    return float(rgb[n // 4:3 * n // 4, n // 4:3 * n // 4].mean())


def fetch_source(now: datetime, verbose: bool = False,
                 code: str = None, src_res: int = TEX_SRC_RES) -> SourceImage:
    """Newest usable browse frame, else the ``latest_*.jpg`` fallback.

    The browse frame is strongly preferred because its FILENAME carries the
    observation time to the second; ``latest_*.jpg`` only has Last-Modified,
    which is when the JPG was written rather than when the photons arrived
    (a few minutes later, and unbounded if the pipeline behind it stalls).

    Frames that fail to download, fail to decode, or are too dark to be a real
    exposure are skipped and the next older one tried.

    ``src_res`` also serves the opt-in high-res build (TEX_HIRES_SRC_RES ==
    4096, SDO's native browse resolution): same selection logic, same
    fallback, just a bigger still.
    """
    skipped: List[str] = []
    code = code or DEFAULT_CODE
    candidates = browse_candidates(now, code=code, src_res=src_res)
    for t, url in candidates[::-1][:TEX_MAX_SOURCE_TRIES]:
        name = url.rsplit("/", 1)[-1]
        try:
            raw, _ = http_get_full(url, timeout=60.0)
            rgb = _load_rgb(raw, src_res, code)
        except Exception as exc:
            skipped.append("{0}: {1}".format(name, exc))
            continue
        mean = disk_mean(rgb)
        if mean < TEX_MIN_DISK_MEAN:
            skipped.append("{0}: disk mean {1:.1f} (eclipse?)".format(name,
                                                                      mean))
            continue
        if skipped:
            print("  skipped {0} unusable browse frame(s): {1}".format(
                len(skipped), "; ".join(skipped if verbose else skipped[:2])))
        return SourceImage(rgb, t, url, "jsoc" if _is_jsoc(code) else "browse",
                           len(raw))

    if _is_jsoc(code):
        # GSFC's latest_* fallback is frozen at 2026-09-21 for HMI, and JSOC
        # has no undated equivalent worth trusting over its own dated tree.
        raise PipelineError(
            "no usable JSOC {0} frame in 2 day(s) ({1})".format(
                code, "; ".join(skipped[:3]) or "empty listing"))

    url = "{0}/latest_{1}_{2}.jpg".format(SDO_LATEST_BASE, src_res, code)
    print("  no usable browse frame ({0}); trying latest_*.jpg".format(
        "; ".join(skipped[:3]) or "empty listing"))
    raw, headers = http_get_full(url, timeout=60.0)
    # The fallback carries no observation time of its own, only Last-Modified,
    # and it has NO age bound unless we impose one. Measured 2026-10-04: SDO
    # stopped publishing HMI browse frames on 2026-09-24 and froze every
    # latest_*.jpg at 2026-09-21, and this branch shipped those 13-day-old
    # maps as the current Visible Sun / Magnetic Map with status ok. A missing
    # Last-Modified used to become `now`, which invents an observation time.
    lm = headers.get("last-modified")
    try:
        obstime = parsedate_to_datetime(lm).astimezone(timezone.utc)
    except (TypeError, ValueError):
        raise PipelineError(
            "{0} has no usable Last-Modified ({1!r}), so its observation time "
            "is unknown -- refusing it rather than calling it current".format(
                url.rsplit("/", 1)[-1], lm))
    ceiling = max_age_hours(channel_for(code))
    age = age_hours(obstime, now)
    if age > ceiling:
        raise PipelineError(
            "no current {0} frame: the browse archive has none in {1} day(s) "
            "and {2} is {3:.1f} h old (Last-Modified {4}), past the {5:.0f} h "
            "ceiling".format(code, 2, url.rsplit("/", 1)[-1], age, lm,
                             ceiling))
    rgb = _decode(raw, src_res=src_res)
    mean = disk_mean(rgb)
    if mean < TEX_MIN_DISK_MEAN:
        raise PipelineError(
            "every candidate frame is too dark to use (latest_*.jpg disk mean "
            "{0:.1f} < {1}); SDO is probably in eclipse -- keeping the "
            "previously published texture".format(mean, TEX_MIN_DISK_MEAN))
    return SourceImage(rgb, obstime, url, "latest", len(raw))


# ─────────────────────────────────────────────────────────────────────────────
# Geometry
# ─────────────────────────────────────────────────────────────────────────────

def measure_limb(lum: np.ndarray, r_pred: float
                 ) -> Tuple[float, float, float, float, int]:
    """Fit the limb ring: (cx, cy, radius, per-ray scatter, n rays used).

    Each of 720 rays from the current center estimate is walked outward and the
    steepest intensity FALL is taken as that ray's limb; a least-squares circle
    through those points is iterated a few times.  Bright off-limb loops are
    rejected by distance from the median radius.  0-based pixel coordinates in
    the PICTURE array (row 0 = top); orientation is irrelevant to a circle.
    """
    from scipy.ndimage import map_coordinates
    ny, nx = lum.shape
    cx, cy = (nx - 1) / 2.0, (ny - 1) / 2.0
    th = np.linspace(0.0, 2.0 * np.pi, 720, endpoint=False)
    rs = np.arange(0.94 * r_pred, 1.09 * r_pred, 0.5)
    ct, st = np.cos(th), np.sin(th)
    r, resid, n_used = r_pred, float("nan"), 0
    for _ in range(4):
        px = cx + ct[:, None] * rs[None, :]
        py = cy + st[:, None] * rs[None, :]
        prof = map_coordinates(lum, [py.ravel(), px.ravel()], order=1,
                               mode="constant", cval=0.0).reshape(px.shape)
        r_edge = rs[np.argmin(np.gradient(prof, axis=1), axis=1)]
        good = np.abs(r_edge - np.median(r_edge)) < 0.02 * r_pred
        if good.sum() < 60:
            break
        a = np.stack([np.ones(int(good.sum())), ct[good], st[good]], axis=1)
        sol, *_ = np.linalg.lstsq(a, r_edge[good], rcond=None)
        r, cx, cy = float(sol[0]), cx + float(sol[1]), cy + float(sol[2])
        resid = float(np.std(r_edge[good] - a @ sol))
        n_used = int(good.sum())
    return cx, cy, r, resid, n_used


def input_header(src: SourceImage, obstime, observer,
                 channel: dict = None):
    """Synthesized level-1.5-style WCS for a browse JPG.

    Disk center at the array center, ``TEX_SRC_SCALE_ARCSEC``/px, and identity
    PC (== solar north up, solar west to increasing column) because the browse
    product already has the P rotation applied.
    """
    import astropy.units as u
    from astropy.coordinates import SkyCoord
    from sunpy.coordinates import Helioprojective
    from sunpy.map.header_helper import make_fitswcs_header

    channel = channel_for(DEFAULT_CODE) if channel is None else channel
    # Derived from the DECODED image's own shape, not a module constant: this
    # is what lets the same function serve the normal 2048 px source and the
    # opt-in 4096 px one with no extra parameter, and stay correct if either
    # ever changes.
    scale = tex_src_scale(channel["scale"], src_res=src.rgb.shape[0])
    # HMI and AIA are different telescopes at different plate scales; saying
    # "AIA" for a magnetogram would put a false instrument in the WCS that the
    # reprojection then trusts.
    detector = "HMI" if channel["code"].startswith("HMI") else "AIA"

    center = SkyCoord(0.0 * u.arcsec, 0.0 * u.arcsec, obstime=obstime,
                      observer=observer, frame=Helioprojective)
    header = make_fitswcs_header(
        (src.rgb.shape[0], src.rgb.shape[1]), center,
        scale=u.Quantity([scale, scale], u.arcsec / u.pix),
        rotation_angle=0.0 * u.deg,
        instrument=detector, telescope="SDO", observatory="SDO",
        detector=detector,
        **({"wavelength": channel["wavelength"] * u.angstrom}
           if channel["wavelength"] else {}))
    return header


def output_header(obstime, observer, out_w: int = TEX_OUT_W,
                  out_h: int = TEX_OUT_H):
    """Carrington CAR header with longitude 0 at the LEFT EDGE.

    ``make_heliographic_header`` centers the map on ``map_center_longitude``,
    so 180 deg puts 0 at the edges.  Verified: crpix1 1024.5, cdelt1 +0.17578,
    crval1 180 => column 0 center = 0.0879 deg and column 2047 = 359.912 deg,
    increasing left to right.  cdelt2 is also POSITIVE, so FITS row 0 is
    latitude -89.91: the array is flipped once on the way to the JPEG.
    """
    import astropy.units as u
    from sunpy.map.header_helper import make_heliographic_header
    return make_heliographic_header(
        obstime, observer, (out_h, out_w), frame="carrington",
        projection_code="CAR", map_center_longitude=180.0 * u.deg)


def grid(header, out_w: int = TEX_OUT_W, out_h: int = TEX_OUT_H
         ) -> Tuple[np.ndarray, np.ndarray]:
    """(lon, lat) in degrees for the OUTPUT array's columns and FITS rows."""
    lon = (header["crval1"]
           + (np.arange(out_w) + 1.0 - header["crpix1"]) * header["cdelt1"])
    lat = (header["crval2"]
           + (np.arange(out_h) + 1.0 - header["crpix2"]) * header["cdelt2"])
    return lon, lat


def near_side_header(obstime, observer, l0: float,
                     full_w: int = TEX_NEAR_FULL_W,
                     full_h: int = TEX_NEAR_FULL_H,
                     win_w: int = TEX_NEAR_W):
    """CAR header for the NEAR-SIDE WINDOW of a full_w x full_h Carrington grid.

    The window spans ``l0 +/- 90 deg`` of longitude and the full +/-90 deg of
    latitude, at the angular resolution a ``full_w``-wide full-sphere map would
    have.  So it carries the observed hemisphere at the sampling of an
    8192x4096 map while being 4096x4096 -- half the pixels, and crucially a
    largest dimension of 4096, which is the common floor for mobile
    MAX_TEXTURE_SIZE where 8192 is not.

    Why the far side does not get those pixels: it is not an observation.
    TEX_CHANNELS marks every channel's far side "quiet" (invented mottling) or
    "flat", ``compose`` synthesizes it, and the app dims it to say so.  A full
    8192x4096 map spends 4096x4096 pixels on fabricated Sun.

    HOW, and why it is exact.  ``make_heliographic_header`` cannot build a
    partial map: it derives the scale FROM the shape on the assumption that the
    shape covers the sphere, and it takes no reference-pixel argument, so CRPIX
    is always the array centre.  But CAR is linear in (lon, lat) -- constant
    CDELT both axes, identity PC, LONPOLE 0 -- so a sub-window is the SAME WCS
    with ``naxis1`` cut and ``crpix1`` translated, and nothing else touched.
    Verified against the installed sunpy: the window edges land on l0 -/+ 90
    to 1e-13 deg.

    Note ``360/8192 == 180/4096`` exactly, so one full-grid call gives square
    pixels for free -- CDELT1 == CDELT2 == 0.0439453125.

    ``shape_out`` reaches reproject from the header's NAXIS keys, so mutating
    ``naxis1`` here is both necessary and sufficient; reproject builds its
    meshgrid from the output shape alone and never iterates the input, so the
    crop really does cost proportionally less.

    Longitude wraparound needs no handling.  CRVAL1 may be anything, and the
    window's pixels can run below 0 or past 360; WCSLIB normalizes internally
    and the Carrington frame is periodic.  Verified on six dates spanning the
    full B0 range and both wrap directions: zero far-side aliasing in every
    case.  The APP is where the wrap matters -- see the manifest's
    ``lon_center_deg``.
    """
    import astropy.units as u
    from sunpy.map.header_helper import make_heliographic_header
    hdr = make_heliographic_header(
        obstime, observer, (full_h, full_w), frame="carrington",
        projection_code="CAR", map_center_longitude=float(l0) * u.deg)
    hdr["naxis1"] = int(win_w)
    hdr["crpix1"] = hdr["crpix1"] - (full_w - win_w) / 2.0
    return hdr


def sub_earth_distance(lon: np.ndarray, lat: np.ndarray, l0: float, b0: float
                       ) -> np.ndarray:
    """Great-circle distance (deg) from the sub-observer point, per pixel."""
    lo, la = np.meshgrid(np.radians(lon), np.radians(lat))
    cosd = (np.sin(la) * np.sin(np.radians(b0))
            + np.cos(la) * np.cos(np.radians(b0)) * np.cos(lo - np.radians(l0)))
    return np.degrees(np.arccos(np.clip(cosd, -1.0, 1.0)))


def reproject_rgb(src: SourceImage, in_header, out_header) -> np.ndarray:
    """(out_h, out_w, 3) float32, NaN off the visible hemisphere.

    ONE reprojection for all three color planes, not three.  The color tables
    SDO browse products use are monotone functions of intensity, so
    per-channel interpolation cannot introduce false color either way -- the
    reason to do it in one call is cost.

    Reproject's work splits into building the output->input coordinate
    transform and then sampling it.  The transform is the expensive half by a
    wide margin, and with ``roundtrip_coords=True`` (which is what keeps the
    far side out, see this module's header) it is the overwhelming half:
    measured on a 4.19 Mpx output, 4.60 s of a 5.30 s total, i.e. 87%.  The
    three planes share one WCS, so a per-plane loop rebuilt that transform
    three times and threw two of them away.

    ``reproject_interp`` accepts a broadcast (3, ny, nx) array against a 2-D
    WCS and computes the transform once (reproject/interpolation/core.py, and
    documented in its high_level.py).  Measured on a 2048x2048 output:

        3x reproject_to   14.64 s
        1x broadcast       5.30 s      2.76x

    Bit-equivalent to the loop -- max |delta| 1.5e-05, which is float32
    against float64 accumulation, and the NaN masks are identical.

    ``block_size`` is not an optimization, it is a memory bound: the broadcast
    path allocates its output as float64 (reproject/common.py), so a
    4096x4096x3 map would otherwise want ~400 MB for that array alone before
    the two coordinate grids.  Blocking cost 11% in measurement and is worth
    it to keep a CI runner off the swap.
    """
    from astropy.wcs import WCS
    from reproject import reproject_interp
    import sunpy.coordinates  # noqa: F401  registers the Carrington frame on a bare WCS

    out_w = int(out_header["naxis1"])
    out_h = int(out_header["naxis2"])
    # PIL gives row 0 = top of the picture; FITS wants row 0 = bottom.
    stack = np.ascontiguousarray(np.flipud(src.rgb)[..., :3].transpose(2, 0, 1))

    data = reproject_interp(
        (stack, WCS(dict(in_header))),
        WCS(dict(out_header)),
        shape_out=(3, out_h, out_w),
        return_footprint=False,
        block_size=(-1, TEX_REPROJECT_BLOCK_ROWS, out_w),
    )
    return np.moveaxis(np.asarray(data, dtype=np.float32), 0, -1)


# ─────────────────────────────────────────────────────────────────────────────
# Far side + compositing
# ─────────────────────────────────────────────────────────────────────────────

def quiet_sun_rgb(near: np.ndarray, valid: np.ndarray, dist: np.ndarray
                  ) -> np.ndarray:
    """Median RGB of the quiet near side -- the far side's base color."""
    lo, hi = TEX_QUIET_ANNULUS_DEG
    ann = valid & (dist > lo) & (dist < hi)
    if ann.sum() < 1000:
        raise PipelineError(
            "only {0} near-side pixels between {1} and {2} deg; the "
            "reprojection is probably empty".format(int(ann.sum()), lo, hi))
    lum = near.mean(axis=-1)
    keep = ann & (lum <= np.percentile(lum[ann], TEX_QUIET_PERCENTILE))
    return np.array([float(np.median(near[..., k][keep])) for k in range(3)])


def _smoothstep(t: np.ndarray) -> np.ndarray:
    t = np.clip(t, 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def farside_modulation(lon: np.ndarray, lat: np.ndarray) -> np.ndarray:
    """Smooth multiplicative field: band-limited noise x polar darkening.

    Built from cosine terms rather than smoothed random pixels so it is exactly
    periodic in longitude (no seam at 0/360) and identical on every platform
    for a given seed.  Two octaves: a coarse one that gives the hemisphere
    large-scale shape and a finer one at 45% amplitude, because a single
    octave reads as an out-of-focus blur rather than solar mottling.  The polar
    ramp is there because polar coronal holes really are dark in 171, so a flat
    far side would look wrong at the caps.
    """
    lo, la = np.meshgrid(np.radians(lon), np.radians(lat))
    rng = np.random.default_rng(TEX_FARSIDE_SEED)
    field = np.zeros_like(lo)
    for lo_m, hi_m, lo_n, hi_n, amp in ((1, 5, 1, 4, 1.0), (5, 13, 3, 8, 0.45)):
        for _ in range(TEX_FARSIDE_NOISE_TERMS):
            m, n = int(rng.integers(lo_m, hi_m)), int(rng.integers(lo_n, hi_n))
            p1, p2 = rng.uniform(0.0, 2.0 * np.pi, 2)
            field += amp * rng.normal() * np.cos(m * lo + p1) * np.cos(
                n * la + p2)
    std = float(field.std())
    mod = 1.0 + TEX_FARSIDE_NOISE_AMP * (field / std if std > 0 else field)

    p0, p1 = TEX_POLE_FADE_DEG
    return mod * (1.0 - (1.0 - TEX_POLE_FLOOR) * _smoothstep(
        (np.abs(np.degrees(la)) - p0) / (p1 - p0)))


def feather_weight(dist: np.ndarray, valid: np.ndarray, lat: np.ndarray
                   ) -> np.ndarray:
    """Near-side weight: raised cosine in sub-earth distance x polar taper."""
    d0, d1 = TEX_FEATHER_DEG
    w = 0.5 * (1.0 + np.cos(np.pi * np.clip((dist - d0) / (d1 - d0), 0.0, 1.0)))
    p0, p1 = TEX_LAT_FADE_DEG
    w = w * (1.0 - _smoothstep((np.abs(lat) - p0) / (p1 - p0)))[:, None]
    return np.where(valid, w, 0.0)


def compose(near: np.ndarray, valid: np.ndarray, dist: np.ndarray,
            lon: np.ndarray, lat: np.ndarray, farside: str = "quiet",
            base=None) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Blend near side over the quiet base and flip to picture row order.

    ``farside`` selects what fills the hemisphere Earth cannot see:

      "quiet"  the measured quiet-Sun color times farside_modulation's
               band-limited mottling and polar darkening. A stylization, and a
               defensible one for EUV -- a flat EUV hemisphere looks wrong.
      "flat"   the measured quiet-Sun color and nothing else.

    "flat" exists because the mottling is INVENTED. On a magnetogram it would
    be fabricated magnetic field on the half of the Sun nobody can see, drawn
    convincingly enough to be believed, and the polar ramp encodes coronal
    holes that a continuum image does not show either.

    ``base`` overrides the measured quiet-Sun colour. Only the near-side window
    passes it, and the reason is a seam: measured independently on the window it
    would land within a hair of the full map's value, and "within a hair" is
    exactly a visible edge where one is drawn over the other. Threading the full
    map's number through makes them identical by construction.

    Returns (uint8 image with row 0 = +90 lat, feather weights, base RGB).
    """
    if base is None:
        base = quiet_sun_rgb(near, valid, dist)
    if farside == "flat":
        quiet = np.broadcast_to(base[None, None, :], near.shape)
    else:
        quiet = base[None, None, :] * farside_modulation(lon, lat)[..., None]
    w = feather_weight(dist, valid, lat)[..., None]
    blend = w * np.nan_to_num(near, nan=0.0, posinf=0.0, neginf=0.0) \
        + (1.0 - w) * quiet
    img = np.flipud(np.clip(blend, 0.0, 255.0)).astype(np.uint8)
    return img, w[..., 0], base


def encode_jpeg(img: np.ndarray, quality: int = TEX_JPEG_QUALITY,
                max_bytes: int = TEX_MAX_BYTES) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.fromarray(img, "RGB").save(buf, "JPEG", quality=int(quality),
                                     optimize=True)
    blob = buf.getvalue()
    if len(blob) > max_bytes:
        raise PipelineError(
            "texture JPEG is {0} bytes, over the {1}-byte budget; lower "
            "TEX_JPEG_QUALITY".format(len(blob), max_bytes))
    return blob


# ─────────────────────────────────────────────────────────────────────────────
# AR registration guard
# ─────────────────────────────────────────────────────────────────────────────

def ar_offsets(near: np.ndarray, valid: np.ndarray, lon: np.ndarray,
               lat: np.ndarray, regions: List[dict], l0: float, b0: float
               ) -> List[dict]:
    """Where the bright 171 pixels sit relative to each cataloged AR.

    This is the check that catches a P-angle, mirror or center-longitude error:
    all of those look plausible and only show up as a systematic displacement
    of real features.  Per region, take a +/-10 deg window, drop pixels that
    are nearer some OTHER region (a 10 uH alpha spot next to a 200 uH
    beta-gamma-delta would otherwise just measure its neighbor's loops), and
    take the brightness-weighted centroid of the top 8%.

    Residual offsets of a couple of degrees are EXPECTED and not a bug: SRS
    rounds positions to 1 deg, quotes them for 00:00 UT (up to ~36 h before the
    image), and coronal loop systems are both extended and offset from the
    photospheric spot group they arch over.
    """
    from scipy.ndimage import uniform_filter
    half = 10.0
    lum = uniform_filter(np.where(valid, near.mean(axis=-1), 0.0), size=7)
    shape = lum.shape
    out: List[dict] = []
    for reg in regions:
        try:
            clon = float(reg["carr_lon_deg"])
            clat = float(reg["lat_deg"])
        except (KeyError, TypeError, ValueError):
            continue
        dlon = (lon - clon + 180.0) % 360.0 - 180.0
        dlat = lat - clat
        win = valid & (np.abs(dlon)[None, :] < half) & (np.abs(dlat)[:, None]
                                                        < half)
        mine = np.hypot(np.broadcast_to(dlon[None, :], shape),
                        np.broadcast_to(dlat[:, None], shape))
        for other in regions:
            if other is reg:
                continue
            try:
                oc = float(other["carr_lon_deg"])
                odl = (lon - oc + 180.0) % 360.0 - 180.0
                odla = lat - float(other["lat_deg"])
            except (KeyError, TypeError, ValueError):
                continue
            win &= mine <= np.hypot(np.broadcast_to(odl[None, :], shape),
                                    np.broadcast_to(odla[:, None], shape))
        d_sub = float(sub_earth_distance(np.array([clon]), np.array([clat]),
                                         l0, b0)[0, 0])
        rec = {"number": reg.get("number"), "carr_lon_deg": clon,
               "lat_deg": clat, "sub_earth_deg": round(d_sub, 2),
               "pixels": int(win.sum())}
        if win.sum() >= 200:
            sel = win & (lum >= np.percentile(lum[win], 92.0))
            wt = lum[sel] - float(np.percentile(lum[win], 92.0))
            tot = float(wt.sum())
            if tot > 0:
                olon = float((np.broadcast_to(dlon[None, :], shape)[sel] * wt
                              ).sum() / tot)
                olat = float((np.broadcast_to(dlat[:, None], shape)[sel] * wt
                              ).sum() / tot)
                rec["d_lon_deg"] = round(olon, 2)
                rec["d_lat_deg"] = round(olat, 2)
                rec["offset_deg"] = round(float(np.degrees(np.arccos(np.clip(
                    np.cos(np.radians(olat)) * np.cos(np.radians(olon)),
                    -1.0, 1.0)))), 2)
        out.append(rec)
    return out


def ar_summary(offsets: List[dict]) -> Tuple[Optional[float], int]:
    """(median offset of well-placed regions, how many were usable)."""
    good = [r["offset_deg"] for r in offsets
            if "offset_deg" in r
            and r["sub_earth_deg"] <= TEX_AR_MAX_SUBEARTH_DEG]
    if not good:
        return None, 0
    return float(np.median(good)), len(good)


# ─────────────────────────────────────────────────────────────────────────────
# Driver
# ─────────────────────────────────────────────────────────────────────────────

def offlimb_name(code: str, size: int = TEX_OFFLIMB_SIZE) -> str:
    """File name for one channel's off-limb crop at one rung of the ladder."""
    return "sdo{0}_offlimb_{1}.jpg".format(code, size)


def build_offlimb(src: SourceImage, cx: float, cy: float, r_fit: float,
                  sizes: Tuple[int, ...] = TEX_OFFLIMB_SIZES
                  ) -> Tuple[dict, float]:
    """Square crop around the disk with the disk blacked out, at every rung.

    Returns ({size: jpeg}, half_width_rsun) where half_width_rsun is how far
    from Sun center the crop's edge reaches -- the app needs it to size the
    billboard, and it is NOT a constant: it falls out of the fitted limb
    radius, which differs between AIA (~1.28 R_sun) and HMI (~1.09). It is the
    same at every rung, because they are resamplings of one crop.

    The disk is removed rather than kept because the sphere already draws it,
    at a resolution this crop cannot match. Feathered across TEX_OFFLIMB_INNER
    so the billboard does not meet the sphere on a hard ring.

    WHY A LADDER, and why 4096 is the top of it.  The crop is taken from the
    4096 px source and reaches the frame edge, so it is ~4084 px wide before
    resampling -- 4096 out is a 1.003x upsample, i.e. effectively native, and
    there is nothing above it because SDO browse stops at 4096 (6144 and 8192
    both 404, probed 2026-08-26). Below that, each rung is a real 2x.
    Measured on a live 4096 px 0171 frame -- the worst channel -- at
    TEX_OFFLIMB_QUALITY:

        1024   41.6 KB      2048  155.9 KB      4096  700.7 KB

    Growth is 3.7x per rung rather than 4x because the added area is mostly the
    black disk. Which rung the app should use is a function of how big the
    billboard is ON SCREEN, not of the device: at the home framing the quad is
    ~640-1150 px across, so 1024 is already matched and 4096 only earns its
    67 MB of RGBA once the guest has zoomed several times in.

    The DEFAULT rung stays TEX_OFFLIMB_SIZE so `off_limb.url` keeps naming the
    same file it always has -- this is additive, and nothing that reads the
    manifest today has to change or gets orphaned.
    """
    import numpy as np
    from PIL import Image

    h, w = src.rgb.shape[:2]
    # Square, centered on the FITTED disk center rather than the array center:
    # measure_limb reports offsets of 12-14 px on AIA browse frames, and a
    # billboard built around the wrong center would sit visibly off the sphere.
    half = int(min(cx, cy, w - 1 - cx, h - 1 - cy))
    if half < 32:
        raise PipelineError(
            "disk center ({0:.1f}, {1:.1f}) leaves only {2} px of square crop"
            .format(cx, cy, half))
    x0, y0 = int(round(cx)) - half, int(round(cy)) - half
    crop = src.rgb[y0:y0 + 2 * half, x0:x0 + 2 * half].astype(np.float32)

    # Radius of every pixel, in units of the solar radius.
    n = crop.shape[0]
    yy, xx = np.mgrid[0:n, 0:n]
    center = (n - 1) / 2.0
    r = np.hypot(yy - center, xx - center) / r_fit

    lo, hi = TEX_OFFLIMB_INNER
    t = np.clip((r - lo) / (hi - lo), 0.0, 1.0)
    keep = (t * t * (3.0 - 2.0 * t))[..., None]        # smoothstep
    out = np.clip(crop * keep, 0.0, 255.0).astype(np.uint8)

    full = Image.fromarray(out)
    blobs = {}
    for size in sizes:
        buf = io.BytesIO()
        # `full` is ~4084 px, so every rung including 4096 is a resample of ONE
        # masked crop -- the mask is never re-derived per rung, which is what
        # keeps the feathered inner edge identical across the ladder.
        rung = full if full.size == (size, size) else full.resize(
            (size, size), Image.LANCZOS)
        rung.save(buf, "JPEG", quality=TEX_OFFLIMB_QUALITY, optimize=True)
        blobs[size] = buf.getvalue()
    return blobs, half / r_fit


def solar_frame(src: "SourceImage"):
    """(obstime, observer, l0, b0, p_deg) for one source image.

    Everything geometric derives from ``src.obstime``, never from "now" -- which
    is exactly why a history slot needs no separate maths.
    """
    import astropy.units as u
    from astropy.time import Time
    from sunpy.coordinates import get_earth, sun
    obstime = Time(iso_z(src.obstime).replace("Z", ""), scale="utc")
    observer = get_earth(obstime)
    return (obstime, observer,
            float(sun.L0(obstime).to_value(u.deg)) % 360.0,
            float(sun.B0(obstime).to_value(u.deg)),
            float(sun.P(obstime).to_value(u.deg)))


def limb_in_band(ratio: float, channel: dict) -> bool:
    """Is a fitted limb (``r_fit / r_pred - 1``) inside this channel's guard
    band: TEX_LIMB_RADIUS_TOL either side of its measured ``limb_excess``?"""
    return abs(ratio - float(channel.get("limb_excess", 0.0)))         <= TEX_LIMB_RADIUS_TOL


def fit_limb(src: "SourceImage", channel: dict, obstime,
             quiet: bool = False):
    """Fit the disk edge and assert the synthesized WCS still applies.

    Returns (cx, cy, r_fit, r_pred, c_off, resid, n_rays).  Raises rather than
    ship a misregistered map -- see TEX_LIMB_RADIUS_TOL.

    Resolution-agnostic by construction: everything pixel-scaled is derived
    from ``src.rgb.shape`` rather than the module's TEX_SRC_RES, so this same
    function checks the normal 2048 px source and the opt-in 4096 px one
    without a resolution argument.

    """
    import astropy.units as u
    from sunpy.coordinates import sun
    src_res = src.rgb.shape[0]
    r_pred = float(sun.angular_radius(obstime).to_value(u.arcsec)
                   ) / tex_src_scale(channel["scale"], src_res=src_res)
    # Fit at a FIXED resolution, then scale the answer back up. measure_limb
    # creeps outward with sampling on a soft limb, so fitting the native pixels
    # would make the calibrated tolerance mean something different at every
    # source size -- see TEX_LIMB_FIT_RES for the measurements.
    lum = src.rgb.mean(axis=-1)
    fit_scale = 1.0
    if src_res > TEX_LIMB_FIT_RES:
        from PIL import Image
        lum = np.asarray(
            Image.fromarray(lum.astype(np.float32)).resize(
                (TEX_LIMB_FIT_RES, TEX_LIMB_FIT_RES), Image.LANCZOS),
            dtype=np.float32)
        fit_scale = src_res / float(TEX_LIMB_FIT_RES)
    cx, cy, r_fit, resid, n_rays = measure_limb(lum, r_pred / fit_scale)
    cx *= fit_scale
    cy *= fit_scale
    r_fit *= fit_scale
    resid *= fit_scale
    c_off = float(np.hypot(cx - (src_res - 1) / 2.0, cy - (src_res - 1) / 2.0))
    # TEX_LIMB_CENTER_TOL_PX was measured at TEX_SRC_RES (2048 px); a pixel
    # offset scales linearly with resolution, so the tolerance must too, or
    # the SAME real disk-center offset at 2x the pixels (the 4096 px hi-res
    # source) would fail this check for being MORE precise, not less.
    center_tol_px = TEX_LIMB_CENTER_TOL_PX * (src_res / float(TEX_SRC_RES))
    # The band sits around this channel's own measured limb offset (config:
    # limb_excess), because each wavelength's limb is emission from a
    # different height -- 0193's wanders between ~0% and ~4.6% out, which a
    # zero-centred band rejected in most runs.
    excess = float(channel.get("limb_excess", 0.0))
    ratio = r_fit / r_pred - 1.0
    in_band = limb_in_band(ratio, channel)
    if not quiet:
        print("  limb fit: r {0:.1f} px vs {1:.1f} predicted ({2:+.2%}; "
              "expected {3:+.1%}), center {4:.1f} px off, scatter {5:.1f} px "
              "({6} rays)".format(r_fit, r_pred, ratio, excess, c_off, resid,
                                  n_rays))
    if not in_band or c_off > center_tol_px:
        raise PipelineError(
            "browse JPG geometry has changed: limb radius {0:.1f} px vs "
            "{1:.1f} predicted ({2:+.1%}; expected {3:+.1%} +/- {4:.0%}), "
            "disk center {5:.1f} px from the array center (tol {6:.0f}); the "
            "synthesized WCS is no longer valid".format(
                r_fit, r_pred, ratio, excess, TEX_LIMB_RADIUS_TOL, c_off,
                center_tol_px))
    return cx, cy, r_fit, r_pred, c_off, resid, n_rays


def check_coverage(valid: np.ndarray, dist: np.ndarray, b0: float) -> float:
    """Assert the reprojection covers the visible hemisphere and nothing else.

    Returns the finite fraction, for the caller's manifest/log.

    This replaces two guards that both encoded "half a plate-carree map is the
    visible hemisphere": a fixed ``0.40 <= frac <= 0.60`` band, and a polar-cap
    test requiring the B0-lit cap to be >= 50% visible and the dark one <= 50%.

    **The cap test was a latent outage.** It compares against a hard 0.5, but
    the real lit fraction of the 86-90 deg band is a steep function of B0 near
    zero, and a real reprojection always loses a thin limb ring (reproject's
    >1 px roundtrip test rejects the outermost source pixels). Measured against
    the production 4096x2048 grid with that ~0.35 deg loss:

        B0  +0.00  lit 0.386  dark 0.386   FAILS
        B0  +0.10  lit 0.412  dark 0.363   FAILS
        B0  +0.25  lit 0.458  dark 0.330   FAILS
        B0  +0.40  lit 0.526  dark 0.300   passes

    so it raised for |B0| < ~0.4 deg -- **13 days of 2026** (astropy: Jun 4-10
    and Dec 6-11), on the DEFAULT channel, where run_texture re-raises and the
    whole texture stage dies. On ideal data it passed at B0 = 0 only because
    lit and dark both land on exactly 0.5000 and the comparisons are strict.

    The replacement asks the question the old guards were reaching for, but
    against geometry instead of a constant: ``dist <= 90`` IS the visible
    hemisphere, we already have it a line earlier, and it is correct for any
    output -- full sphere, or a longitude window, where it reduces to the right
    B0-dependent number instead of 0.5.

    Two failures, kept separate because they mean different things:

      over   finite where the Sun is not visible => far-side pixels are being
             aliased in as observation. This is the one that would ship a
             dishonest map, and it is what roundtrip_coords buys us.
      under  NaN where it should be visible => a blank source, or an output
             latitude axis flipped relative to B0.

    Strictly stronger than the cap test away from B0 = 0: it compares the whole
    2-D mask, not two bands, so a latitude flip at |B0| = 7 shows up as ~0.19 in
    BOTH numbers. At B0 ~ 0 neither test can see a flip -- the visible
    hemisphere is symmetric about the equator there -- so that is not a
    regression, just a limit worth knowing.
    """
    pred = dist <= 90.0
    over = float((valid & ~pred).mean())
    under = float((~valid & pred).mean())
    if over > TEX_COVER_OVER_TOL:
        raise PipelineError(
            "{0:.2%} of the map is finite where the Sun is not visible "
            "(B0 = {1:+.2f} deg); the far side is being aliased in as "
            "observation -- check that roundtrip_coords is still on"
            .format(over, b0))
    if under > TEX_COVER_UNDER_TOL:
        raise PipelineError(
            "{0:.2%} of the visible hemisphere came back NaN (expected <= "
            "{1:.1%} of limb loss at B0 = {2:+.2f} deg); the source is blank "
            "or the output latitude axis disagrees with B0"
            .format(under, TEX_COVER_UNDER_TOL, b0))
    return float(valid.mean())


def render_map(src: "SourceImage", channel: dict, obstime, observer,
               l0: float, b0: float, out_w: int = TEX_OUT_W,
               out_h: int = TEX_OUT_H, out_header=None,
               farside: str = None, base=None):
    """Reproject to Carrington, check the result, composite over the far side.

    Returns (img, w, base, near, valid, lon, lat, frac).  The check that
    catches a silently wrong map is `check_coverage`: the reprojected mask must
    be the visible hemisphere, which is `dist <= 90` and not a fixed fraction.

    ``out_header`` overrides the full-sphere header, for the near-side window
    (see ``near_side_header``).  ``out_w``/``out_h`` are then taken from its
    NAXIS keys, so a caller cannot state a shape that disagrees with the WCS.

    ``farside`` and ``base`` exist for that same window.  In a full-sphere map
    the invalid region is a hemisphere and wants the channel's own treatment;
    in the window it is only the thin B0-driven slivers past the terminator, so
    the caller passes ``farside="flat"`` (invented mottling next to observed
    pixels at the sharpest part of the map would be worse than a flat fill) and
    threads the FULL map's quiet-sun ``base`` through, so the window and the
    map underneath it cannot disagree about the colour by a hair and show a
    seam where the overlay ends.
    """
    in_hdr = input_header(src, obstime, observer, channel=channel)
    if out_header is None:
        out_header = output_header(obstime, observer, out_w, out_h)
    else:
        out_w = int(out_header["naxis1"])
        out_h = int(out_header["naxis2"])
    near = reproject_rgb(src, in_hdr, out_header)
    lon, lat = grid(out_header, out_w, out_h)
    dist = sub_earth_distance(lon, lat, l0, b0)
    valid = np.isfinite(near).all(axis=-1)
    frac = check_coverage(valid, dist, b0)

    img, w, base = compose(near, valid, dist, lon, lat,
                           farside or channel["farside"], base=base)
    return img, w, base, near, valid, lon, lat, frac


def near_side_meta(code: str, target: datetime, near_hdr, l0: float,
                   nbytes: int) -> dict:
    """The manifest block describing one near-side window.

    Shared by build_texture (the newest slot) and build_history_frame (the rest)
    so the two can never describe the same geometry differently.

    Both a NORMALIZED ``lon_center_deg`` in [0, 360) and the RAW ``crval1_deg``
    are published on purpose. The window legitimately runs past 360 or below 0
    depending on l0 (see near_side_header), so the raw value is what makes the
    exact WCS reconstructible, while the app wants a normalized centre for its
    uv arithmetic and should not have to invert a wrap to get one.
    """
    return {
        "url": near_jpeg_name(code, target),
        "bytes": int(nbytes),
        "width": TEX_NEAR_W,
        "height": TEX_NEAR_H,
        "lon_center_deg": float(l0) % 360.0,
        "crval1_deg": float(near_hdr["crval1"]),
        "crpix1": float(near_hdr["crpix1"]),
        "crpix2": float(near_hdr["crpix2"]),
        "cdelt_deg": float(near_hdr["cdelt1"]),
        "lon_span_deg": float(near_hdr["cdelt1"]) * TEX_NEAR_W,
        "lat_span_deg": float(near_hdr["cdelt2"]) * TEX_NEAR_H,
        "note": ("Near-side window, plate carree (CAR), HeliographicCarrington. "
                 "lon_deg = lon_center_deg + (x + 0.5 - width/2) * cdelt_deg; "
                 "lat_deg = 90 - (y + 0.5) * cdelt_deg, y = 0 at the top. "
                 "Covers the OBSERVED hemisphere only; the full-sphere frame "
                 "url carries the rest, including the synthesized far side."),
    }


def build_history_frame(target: datetime, code: str, verbose: bool = False,
                        with_near: bool = False):
    """One timeline slot's Carrington map, at history resolution.

    Returns ``(blob, meta, near_blob)``.  ``near_blob`` is None unless
    ``with_near``, in which case ``meta["near_side"]`` describes it.

    No off-limb crop -- the billboard stays newest-only, because the app keys it
    on URL identity and a per-slot crop would thrash a texture loader on every
    scrub step.  No AR registration check either: that guard is about whether
    the newest frame's synthesized geometry still holds, and running it ninety
    times a run would cost far more than it could tell us.

    With ``with_near`` this slot ALSO gets a 4096x4096 near-side window, and the
    source resolution rises to TEX_NEAR_SRC_RES for both products.  That is not
    optional: at 2048 the window would be a 2x upsample, which is exactly the
    mistake TEX_MAIN_SRC_RES exists to avoid.  Two things follow for free --
    the base map becomes a downsample of a better source, and the two products
    share one fetch and one limb fit, so they are registered by construction
    rather than by two fits agreeing.
    """
    channel = channel_for(code)
    src = fetch_source_at(target, code=code, verbose=verbose,
                          src_res=TEX_NEAR_SRC_RES if with_near else TEX_SRC_RES)
    obstime, observer, l0, b0, _p_deg = solar_frame(src)
    fit_limb(src, channel, obstime, quiet=True)
    img, _w, base = render_map(src, channel, obstime, observer, l0, b0,
                               TEX_HIST_W, TEX_HIST_H)[:3]
    blob = encode_jpeg(img, max_bytes=TEX_HIST_MAX_BYTES)
    meta = {
        "target_iso": iso_z(target),
        "url": hist_jpeg_name(code, target),
        "bytes": len(blob),
        "width": TEX_HIST_W,
        "height": TEX_HIST_H,
        "obs_iso": iso_z(src.obstime),
        "sub_earth_carr_lon_deg": l0,
        "sub_earth_lat_deg": b0,
        "source_url": src.url,
    }
    if not with_near:
        return blob, meta, None

    near_hdr = near_side_header(obstime, observer, l0)
    # farside="flat" and the full map's `base`: in the window the invalid region
    # is only the thin B0-driven slivers past the terminator, not a hemisphere,
    # so invented mottling would sit right next to observed pixels -- and the
    # colour has to match the map underneath exactly or the overlay shows a seam.
    near_img = render_map(src, channel, obstime, observer, l0, b0,
                          out_header=near_hdr, farside="flat", base=base)[0]
    near_blob = encode_jpeg(near_img, quality=TEX_NEAR_JPEG_QUALITY,
                            max_bytes=TEX_NEAR_MAX_BYTES)
    meta["near_side"] = near_side_meta(code, target, near_hdr, l0,
                                      len(near_blob))
    return blob, meta, near_blob


def build_hires_texture(now: datetime, code: str = None,
                        verbose: bool = False) -> Tuple[bytes, dict]:
    """The NEWEST frame's opt-in high-resolution Carrington map.

    Same geometry pipeline as ``build_texture`` (fetch -> solar_frame ->
    fit_limb -> render_map -> encode_jpeg), reused rather than duplicated --
    only the source/output resolutions and the JPEG budget differ. Two things
    ``build_texture`` also does are deliberately SKIPPED here:

      * the off-limb crop -- it stays newest-only at the NORMAL map's
        resolution; a second billboard crop from the same picture would cost
        bytes without changing what the guest sees (the billboard fades out
        well before any resolution difference would be visible, footgun 29);
      * the AR registration check -- that guard exists to catch build_texture's
        OWN synthesized-WCS assumptions going wrong, and fit_limb() above
        already re-derives and asserts the same geometry independently at
        this resolution. Running the (fairly expensive) region-by-region scan
        a second time would re-check a check, not the data.

    Always calls ``fetch_source`` (newest usable), never ``fetch_source_at``:
    there is no time-aligned history sequence at this resolution (hard
    constraint), so "which frame" is not a question this function answers.

    The geometry check is plain ``fit_limb``, which is resolution-independent
    (TEX_LIMB_FIT_RES) -- so the same calibrated tolerance applies here as to
    the normal map, and no special case is needed. An earlier version compared
    the 4096 fit against the 2048 one as a ratio; that was a workaround for the
    fit itself drifting with resolution, and fixing the fit removed the need.
    """
    channel = channel_for(code or DEFAULT_CODE)
    src = fetch_source(now, verbose=verbose, code=channel["code"],
                       src_res=TEX_HIRES_SRC_RES)
    obstime, observer, l0, b0, _p_deg = solar_frame(src)
    fit_limb(src, channel, obstime, quiet=not verbose)
    img = render_map(src, channel, obstime, observer, l0, b0,
                     TEX_HIRES_W, TEX_HIRES_H)[0]
    blob = encode_jpeg(img, quality=TEX_HIRES_JPEG_QUALITY,
                       max_bytes=TEX_HIRES_MAX_BYTES)
    meta = {
        "url": hires_jpeg_name(channel["code"]),
        "width": TEX_HIRES_W,
        "height": TEX_HIRES_H,
        "bytes": len(blob),
        "obs_iso": iso_z(src.obstime),
        "sub_earth_carr_lon_deg": l0,
        "sub_earth_lat_deg": b0,
        "source_url": src.url,
    }
    return blob, meta


def build_texture(now: datetime, regions: Optional[List[dict]] = None,
                  verbose: bool = False, code: str = None,
                  with_near: bool = False, near_target: datetime = None):
    """Fetch, reproject, composite, encode.

    Returns (jpeg, doc, offlimb_blobs, info, near_blob) -- near_blob is None
    unless ``with_near``, in which case ``doc["near_side"]`` describes it.

    The NEWEST slot's window is built here rather than in
    build_history_frame, because the newest slot is this map: the history loop
    runs over ``targets[:-1]`` and synthesizes the newest frame entry from this
    layer. Building it here also makes it free apart from the reprojection --
    the 4096 px source, the limb fit and the quiet-sun `base` are all already
    in hand, so there is no second fetch and no second fit to disagree with the
    first.
    """
    channel = channel_for(code or DEFAULT_CODE)
    # TEX_MAIN_SRC_RES, not TEX_SRC_RES: the newest map's near side is 2048 px
    # and a 2048 still only carries 1602 px of disk, so the old source was being
    # enlarged 1.28x. See TEX_MAIN_SRC_RES.
    src = fetch_source(now, verbose=verbose, code=channel["code"],
                       src_res=TEX_MAIN_SRC_RES)
    obs_age = age_hours(src.obstime, now)
    print("  source: {0} ({1}, {2}, obs {3}, age {4:.2f} h)".format(
        src.url.rsplit("/", 1)[-1], src.kind, human_bytes(src.nbytes),
        iso_z(src.obstime), obs_age))
    if obs_age < -0.1:
        raise PipelineError("source image is {0:.2f} h in the future".format(
            -obs_age))

    obstime, observer, l0, b0, p_deg = solar_frame(src)

    # Sanity check the assumed geometry against the image's own limb.
    cx, cy, r_fit, r_pred, c_off, resid, n_rays = fit_limb(
        src, channel, obstime)

    img, w, base, near, valid, lon, lat, frac = render_map(
        src, channel, obstime, observer, l0, b0, TEX_OUT_W, TEX_OUT_H)

    # Off-limb crop, from the SAME fitted limb the reprojection trusts, so the
    # billboard and the sphere cannot disagree about where the edge is.
    offlimb, offlimb_half_rsun = build_offlimb(src, cx, cy, r_fit)
    blob = encode_jpeg(img)

    near_blob = None
    near_meta = None
    if with_near:
        # Same window, same reasons, as build_history_frame -- and the
        # newest slot is TIME-KEYED here too, unlike this map's own
        # stable name, so a demoted slot needs no rebuild (footgun 36).
        near_hdr = near_side_header(obstime, observer, l0)
        near_img = render_map(src, channel, obstime, observer, l0, b0,
                              out_header=near_hdr, farside="flat",
                              base=base)[0]
        near_blob = encode_jpeg(near_img, quality=TEX_NEAR_JPEG_QUALITY,
                                max_bytes=TEX_NEAR_MAX_BYTES)
        # The SLOT's target time, not `now`: this map deliberately carries the
        # freshest available image rather than one snapped to the 4 h grid, but
        # the window's FILE NAME has to key on the slot it fills or the history
        # loop cannot match it up, and a demoted slot would need a rebuild.
        near_meta = near_side_meta(channel["code"], near_target or now,
                                   near_hdr, l0, len(near_blob))

    # Only meaningful in EUV: the check scores by finding BRIGHT pixels near
    # each region, and sunspots are dark in HMIIC while bright in HMIB just
    # means positive polarity (see TEX_CHANNELS.ar_check).
    offsets = (ar_offsets(near, valid, lon, lat, regions or [], l0, b0)
               if channel["ar_check"] else [])
    med, n_good = ar_summary(offsets)

    doc = {
        "schema": SCHEMA_TEXTURE,
        "pipeline_version": PIPELINE_VERSION,
        "generated_iso": iso_z(now),
        "generated_unix": unix_s(now),
        "url": jpeg_name(channel["code"]),
        "width": TEX_OUT_W,
        "height": TEX_OUT_H,
        "bytes": len(blob),
        "projection": "plate carree (CAR), HeliographicCarrington",
        "lon_at_u0_deg": 0.0,
        "north_up": True,
        "channel": channel["code"],
        "label": channel["label"],
        "wavelength_angstrom": channel["wavelength"],
        "obs_iso": iso_z(src.obstime),
        "sub_earth_carr_lon_deg": l0,
        "sub_earth_lat_deg": b0,
        "near_side_half_angle_deg": 90.0,
        # "quiet" adds farside_modulation's invented mottling; "flat" is a
        # plain fill with no fabricated structure. HMIB must never be "quiet" --
        # see TEX_CHANNELS.
        # The off-limb band, drawn as a camera-facing billboard. half_width_rsun
        # is how far the crop reaches from Sun center; it is NOT constant
        # across channels (AIA ~1.28 R_sun, HMI ~1.09) because it falls out of
        # each instrument's plate scale.
        "off_limb": {
            "url": offlimb_name(channel["code"]),
            "bytes": len(offlimb[TEX_OFFLIMB_SIZE]),
            "size": TEX_OFFLIMB_SIZE,
            "half_width_rsun": round(offlimb_half_rsun, 5),
            "note": ("Square crop centered on the fitted disk center with the "
                     "disk blacked out. Additively blended, so black is "
                     "transparent. Only valid from the sub-earth viewpoint: it "
                     "is a 2D projection of structure whose depth is unknown."),
            # ADDITIVE: the fields above still describe TEX_OFFLIMB_SIZE, so a
            # schema-4 reader is unaffected. `tiers` offers the same crop at
            # every published resolution, smallest first, for a client that
            # knows how many pixels the billboard actually occupies. Every rung
            # shares half_width_rsun -- they are resamplings of one masked crop,
            # not independent fits.
            "tiers": [
                {"size": size,
                 "url": offlimb_name(channel["code"], size),
                 "bytes": len(blob)}
                for size, blob in sorted(offlimb.items())
            ],
        },
        "far_side": channel["farside"],
        "far_side_max_age_hours": None,
        "source": ("SDO/{0} {1} JPEG from sdo.gsfc.nasa.gov ({2} px, "
                   "solar-north-up), synthesized WCS at {3:.4f}\"/px, "
                   "reprojected with sunpy + reproject").format(
                       channel["code"], src.kind, src.rgb.shape[0],
                       tex_src_scale(channel["scale"])),
        "source_url": src.url,
        "note": ("lon_deg = (x + 0.5) * 360/{0}, x = 0..{1} left to right; "
                 "lat_deg = 90 - (y + 0.5) * 180/{2}, y = 0..{3} top to "
                 "bottom. Longitude increases toward solar west (the same "
                 "sense as HeliographicCarrington), so no mirroring is needed "
                 "to match pfss/manifest.json's quat_carr_to_ecl. Observed "
                 "pixels are cross-faded into the quiet base over {4:.0f}-"
                 "{5:.0f} deg from the sub-earth point and above {6:.0f} deg "
                 "latitude, so the honestly-observed band is narrower than "
                 "near_side_half_angle_deg."
                 ).format(TEX_OUT_W, TEX_OUT_W - 1, TEX_OUT_H, TEX_OUT_H - 1,
                          TEX_FEATHER_DEG[0], TEX_FEATHER_DEG[1],
                          TEX_LAT_FADE_DEG[0]),
    }
    info = {
        "obs_age_hours": obs_age,
        "src_bytes": src.nbytes,
        "src_kind": src.kind,
        "p_deg": p_deg,
        "limb_radius_px": r_fit,
        "limb_radius_pred_px": r_pred,
        "limb_center_offset_px": c_off,
        "valid_fraction": frac,
        "near_fraction": float((w >= 1.0).mean()),
        "feather_fraction": float(((w > 0.0) & (w < 1.0)).mean()),
        "quiet_rgb": [round(float(v), 2) for v in base],
        "ar_offsets": offsets,
        "ar_offset_median_deg": med,
        "ar_offset_n": n_good,
        "brightness": {
            "mean": round(float(img.mean()), 2),
            "p50": round(float(np.percentile(img, 50)), 2),
            "p99": round(float(np.percentile(img, 99)), 2),
            "max": int(img.max()),
        },
    }
    if near_meta is not None:
        doc["near_side"] = near_meta
    # The DEFAULT channel also publishes a plain disk picture. It is what the
    # app shows behind its loading cover and on its failure card, so a guest
    # whose 3D view cannot load (WorldWide Telescope down, no WebGL, a lost
    # context) still sees today's Sun instead of a black panel (T33). Same
    # origin, so none of footgun 6's no-CORS rules apply to it.
    disk_blob = None
    if channel["code"] == DEFAULT_CODE:
        disk_blob = build_disk_still(src)
        doc["disk_still"] = {
            "url": disk_still_name(channel["code"]),
            "width": DISK_STILL_SIZE, "height": DISK_STILL_SIZE,
            "bytes": len(disk_blob), "obs_iso": iso_z(src.obstime),
            "source_url": src.url,
        }
    return blob, doc, info, offlimb, near_blob, disk_blob


DISK_STILL_SIZE = 1024


def disk_still_name(code: str) -> str:
    return "sdo{0}_disk_{1}.jpg".format(code, DISK_STILL_SIZE)


def build_disk_still(src: "SourceImage", quality: int = 80) -> bytes:
    """The source still itself, downsampled to DISK_STILL_SIZE, as a JPEG."""
    from PIL import Image
    img = Image.fromarray(np.clip(src.rgb, 0, 255).astype(np.uint8))
    img = img.resize((DISK_STILL_SIZE, DISK_STILL_SIZE), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
    return buf.getvalue()


def log_texture(info: dict, blob_len: int, verbose: bool = False) -> None:
    """Human-readable summary + the AR registration verdict."""
    print("  {0}x{1} plate carree, {2} JPEG q{3} (near side {4:.0%}, feather "
          "{5:.0%}, quiet fill {6:.0%})".format(
              TEX_OUT_W, TEX_OUT_H, human_bytes(blob_len), TEX_JPEG_QUALITY,
              info["near_fraction"], info["feather_fraction"],
              1.0 - info["near_fraction"] - info["feather_fraction"]))
    print("  quiet-sun base RGB {0}, image mean {1}, p99 {2}".format(
        info["quiet_rgb"], info["brightness"]["mean"],
        info["brightness"]["p99"]))
    med, n = info["ar_offset_median_deg"], info["ar_offset_n"]
    if med is None:
        print("  AR registration: no region within {0:.0f} deg of disk center "
              "to check against".format(TEX_AR_MAX_SUBEARTH_DEG))
    else:
        print("  AR registration: median offset {0:.2f} deg over {1} "
              "well-placed region(s){2}".format(
                  med, n, "" if med <= TEX_AR_OFFSET_WARN_DEG
                  else "  <-- WARN, expected <= {0:.0f} deg; check the P "
                       "angle, the row order and map_center_longitude"
                       .format(TEX_AR_OFFSET_WARN_DEG)))
    if verbose:
        for r in info["ar_offsets"]:
            if "offset_deg" in r:
                print("    AR{0} carr {1:6.1f} lat {2:+5.1f}  d_sub {3:5.1f}  "
                      "dlon {4:+6.2f} dlat {5:+6.2f}  offset {6:5.2f} deg{7}"
                      .format(r["number"], r["carr_lon_deg"], r["lat_deg"],
                              r["sub_earth_deg"], r["d_lon_deg"],
                              r["d_lat_deg"], r["offset_deg"],
                              "  [limb, feathered]"
                              if r["sub_earth_deg"] > TEX_AR_MAX_SUBEARTH_DEG
                              else ""))
            else:
                print("    AR{0} carr {1:6.1f} lat {2:+5.1f}  d_sub {3:5.1f}  "
                      "not measurable ({4} usable pixel(s))".format(
                          r["number"], r["carr_lon_deg"], r["lat_deg"],
                          r["sub_earth_deg"], r["pixels"]))


def max_age_hours(channel: dict) -> float:
    """Oldest source image this channel may publish (``max_age_hours`` in
    TEX_CHANNELS, else TEX_MAX_OBS_AGE_HOURS)."""
    return float(channel.get("max_age_hours", TEX_MAX_OBS_AGE_HOURS))


def texture_status(obs_age: float, ceiling: float = TEX_MAX_OBS_AGE_HOURS
                   ) -> str:
    return "ok" if obs_age < ceiling else "degraded"


__all__ = [
    "JPEG_NAME", "SourceImage", "browse_candidates", "disk_mean",
    "jpeg_name", "hires_jpeg_name", "channel_for", "DEFAULT_CODE",
    "hist_jpeg_name", "slot_stamp", "HIST_NAME_RE",
    "fetch_source", "fetch_source_at",
    "solar_frame", "fit_limb", "render_map", "build_history_frame",
    "build_hires_texture",
    "measure_limb", "input_header", "output_header", "grid",
    "sub_earth_distance", "reproject_rgb", "quiet_sun_rgb",
    "farside_modulation", "feather_weight", "compose", "encode_jpeg",
    "ar_offsets", "ar_summary", "build_texture", "log_texture",
    "texture_status", "max_age_hours", "limb_in_band",
    "build_disk_still", "disk_still_name", "DISK_STILL_SIZE",
]
