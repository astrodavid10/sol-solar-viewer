"""Atomic writes, JSON conventions, staging/promote, HTTP helpers.

The whole run writes into ``<out>/.staging/`` and only promotes files at the
very end.  That matters because the manifest names binary files: a run that
died between "wrote manifest" and "wrote f12.bin" would leave the app fetching
a 404 forever.  Promotion moves only the files THIS run produced, so a
partially-degraded run never deletes last-good products it didn't regenerate.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional

from .config import HEADERS

JSON_ROUND = 6
PRECISE_ROUND = 17          # effectively "don't round" for a float64

# Values whose subtree must keep full double precision.  Everything else is
# rounded to 6 decimals to keep products small and byte-stable, but the
# orientation block is CHECKED to 1e-9 (orthonormality, the closed-form
# mat3_hci . Rz(angle) identity, quaternion round-trip).  Rounding a matrix
# element to 1e-6 breaks orthonormality at 1e-6, and rounding an ANGLE to 1e-6
# deg moves the closed-form product by ~2e-8 -- both far above the tolerance.
#
# The near-side window's WCS keys are here for the same reason one step further
# on: `cdelt_deg` is 360/8192 == 0.0439453125, which is exact in binary and
# becomes 0.043945 at 6 decimals. That is only 5e-7 deg per pixel, but it is
# multiplied by 4096 pixels, so the declared span stops equalling
# cdelt * width -- and that identity IS the sampling contract the app computes
# longitude from. The validator asserts it to 1e-9 and caught this on the first
# real run, which is the argument for asserting geometry rather than trusting a
# manifest.
PRECISE_KEYS = frozenset({
    "mat3_carr_to_ecliptic_j2000", "mat3_heeq_to_ecliptic_j2000",
    "mat3_hci_to_ecliptic_j2000", "quat_carr_to_ecl",
    "l0_deg", "b0_deg", "p_deg", "hci_rot_deg", "carrington_rotation",
    "max_error_rsun", "max_error_km",
    "cdelt_deg", "crval1_deg", "crpix1", "crpix2",
    "lon_span_deg", "lat_span_deg", "lon_center_deg",
})


class PipelineError(RuntimeError):
    """Fatal, reportable pipeline problem (bad contract, oversized product)."""


# ─────────────────────────────────────────────────────────────────────────────
# Time helpers
# ─────────────────────────────────────────────────────────────────────────────

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso_z(dt: datetime) -> str:
    """RFC3339 UTC with a trailing Z and second precision."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def unix_s(dt: datetime) -> int:
    return int(dt.astimezone(timezone.utc).timestamp())


def parse_iso_z(s: str) -> Optional[datetime]:
    """Parse an ISO timestamp; a MISSING offset is read as UTC, never local.

    Every upstream this pipeline reads publishes UTC, and several of them omit
    the zone: NOAA's ``rtsw_wind_1m.json`` says ``"2026-09-02T15:23:00"`` and
    ``10cm-flux.json`` says ``"2026-09-01T20:00:00"``.  A naive datetime then
    reaches ``unix_s``, whose ``.astimezone()`` interprets it in the SYSTEM
    zone -- so on the Central-time workstation that publishes by hand every
    wind sample landed +5 h in the future.  Measured 2026-09-02: the served
    ``stats/summary.json`` was generated at 15:23:30Z and carried hourly wind
    bins out to 20:00Z, five points ahead of the clock, with a matching 5 h
    hole behind them; the poison was persistent, because
    ``_merge_wind_series`` writes the shifted keys into ``.cache/wind.json``
    and later runs merge on top of them.

    Fixing it HERE rather than at each call site is deliberate: this is the one
    function every product's timestamps pass through, and a naive datetime that
    escapes it silently corrupts ``unix_s``, ``age_hours`` and every ``>=``
    comparison downstream (Python raises on aware-vs-naive subtraction, so the
    failure mode is either a wrong number or a TypeError, never a warning).
    """
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def age_hours(dt: datetime, now: Optional[datetime] = None) -> float:
    now = now or utcnow()
    return (now - dt).total_seconds() / 3600.0


# ─────────────────────────────────────────────────────────────────────────────
# Atomic write + JSON
# ─────────────────────────────────────────────────────────────────────────────

def atomic_write(path: Path, producer: Callable[[Path], Any]) -> Path:
    """Write ``path`` via a sibling ``.tmp`` + ``os.replace``.

    ``os.replace`` is atomic within a directory on both POSIX and Windows, so a
    reader either sees the old file or the complete new one -- never a partial
    write.  The temp file MUST be a sibling for that guarantee to hold.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    producer(tmp)
    os.replace(tmp, path)
    return path


def atomic_write_bytes(path: Path, data: bytes) -> Path:
    return atomic_write(path, lambda p: p.write_bytes(data))


def _round_floats(obj: Any, nd: int = JSON_ROUND) -> Any:
    """Recursively round floats so products are byte-stable and compact.

    Also normalizes numpy scalars (json can't encode np.float32) and turns
    non-finite values into None -- NaN/Infinity are not legal JSON and would
    silently break ``JSON.parse`` in the browser.
    """
    if isinstance(obj, float):
        if obj != obj or obj in (float("inf"), float("-inf")):
            return None
        r = round(obj, nd)
        return 0.0 if r == 0 else r
    if isinstance(obj, dict):
        return {k: _round_floats(v, PRECISE_ROUND if k in PRECISE_KEYS else nd)
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_round_floats(v, nd) for v in obj]
    if hasattr(obj, "item") and not isinstance(obj, (str, bytes)):
        try:
            return _round_floats(obj.item(), nd)
        except Exception:                                   # pragma: no cover
            return obj
    return obj


def json_dumps(obj: Any) -> str:
    return json.dumps(_round_floats(obj), sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def write_json(path: Path, obj: Any) -> Path:
    text = json_dumps(obj) + "\n"
    return atomic_write(path, lambda p: p.write_text(text, encoding="utf-8"))


def read_json(path: Path) -> Optional[Any]:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ─────────────────────────────────────────────────────────────────────────────
# Staging
# ─────────────────────────────────────────────────────────────────────────────

class Staging:
    """A ``<out>/.staging`` tree that is promoted into ``<out>`` on success."""

    def __init__(self, out_dir: Path) -> None:
        self.out = Path(out_dir)
        self.dir = self.out / ".staging"
        self.produced: List[Path] = []            # paths relative to staging

    def reset(self) -> None:
        import shutil
        if self.dir.exists():
            shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True, exist_ok=True)

    def path(self, rel: str) -> Path:
        p = self.dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def note(self, rel: str) -> None:
        r = Path(rel)
        if r not in self.produced:
            self.produced.append(r)

    def write_json(self, rel: str, obj: Any) -> Path:
        p = write_json(self.path(rel), obj)
        self.note(rel)
        return p

    def write_bytes(self, rel: str, data: bytes) -> Path:
        p = atomic_write_bytes(self.path(rel), data)
        self.note(rel)
        return p

    def rollback(self, prefix: str) -> int:
        """Un-stage everything under ``prefix`` (a product that failed).

        Without this, a run that wrote ``pfss/topology.bin`` and then died
        would promote that one file and leave the SERVED manifest pointing at a
        topology from a different vertex plan -- a silently corrupt pairing.
        """
        keep, dropped = [], 0
        for rel in self.produced:
            if str(rel).replace("\\", "/").startswith(prefix):
                quiet_unlink(self.dir / rel)
                dropped += 1
            else:
                keep.append(rel)
        self.produced = keep
        return dropped

    def cleanup(self) -> None:
        """Remove the staging tree unconditionally (safe to call twice).

        Matters because ``.staging`` lives INSIDE the published directory: a
        leftover from a crashed run would otherwise be rsync'd to gh-pages.
        """
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def promote(self) -> List[Path]:
        """Move every produced file into ``out``, replacing in place.

        Only files this run produced are touched; anything else already served
        from ``out`` (e.g. last run's ephemeris when Horizons was down) stays.
        """
        moved = []
        for rel in self.produced:
            src = self.dir / rel
            dst = self.out / rel
            if not src.exists():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, dst)
            moved.append(dst)
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)
        return moved


# ─────────────────────────────────────────────────────────────────────────────
# HTTP
# ─────────────────────────────────────────────────────────────────────────────

@contextlib.contextmanager
def _ipv4_only():
    """Hide AAAA records from the resolver for the duration of a call.

    Exists for one measured problem: kauai.ccmc.gsfc.nasa.gov (DONKI) publishes
    an AAAA record that black-holes, and getaddrinfo returns it FIRST.  curl
    shrugs this off because it implements Happy Eyeballs (RFC 8305) and races
    the two families; urllib walks the list in order and eats the whole TCP
    connect timeout.  Measured 2026-08-23, same URL, same machine:

        IPv6 2001:4d0:2418:1198::44   connect FAILED after 21.06 s
        IPv4 169.154.198.44           connect OK       in   0.03 s
        curl 0.87 s   vs   urllib 21.8 s

    Two fetches per run is 42 s of a ~4 min CI budget spent on a socket that
    was never going to open.

    Patching getaddrinfo rather than subclassing HTTPSConnection because the
    connection-class route silently did not take (urllib built the handler but
    never called the override), and this is the technique that is actually
    reliable across Python versions.  Single-threaded pipeline, so the global
    patch is safe; the `finally` restores it even on error.

    Checked at the same time: services.swpc.noaa.gov and sdo.gsfc.nasa.gov also
    resolve v6-first and are FINE (0.1-0.4 s), so this stays OPT-IN rather than
    becoming the default for every source.  If a host has no A record at all
    the original resolver result is used, so an IPv6-only network still works.
    """
    real = socket.getaddrinfo

    def ipv4_first(host, port, family=0, type=0, proto=0, flags=0):
        infos = real(host, port, family, type, proto, flags)
        v4 = [i for i in infos if i[0] == socket.AF_INET]
        return v4 or infos

    socket.getaddrinfo = ipv4_first
    try:
        yield
    finally:
        socket.getaddrinfo = real


class UpstreamContractError(PipelineError):
    """An upstream answered, but not with what this pipeline asked for.

    The message always starts ``UPSTREAM MOVED:``. That prefix reaches
    ``last_error`` in index.json, and data.yml's Verdict keys on it, so a
    retired endpoint reads as one instead of as a transient. Footgun 58: CCMC
    retired the kauai DONKI base with a 301 to a 60 KB news page, urllib
    followed it, and the symptom was ``json.loads`` saying "Expecting value",
    which looked like an empty response, while the events stage quietly served
    an empty cache to guests.
    """


def _check_contract(url: str, final: str, body: bytes, headers: dict,
                    expect: str) -> None:
    from urllib.parse import urlparse
    moved = urlparse(final).hostname != urlparse(url).hostname
    ctype = (headers.get("content-type") or "").lower()
    looks_html = "text/html" in ctype or body.lstrip()[:1] == b"<"
    if moved:
        raise UpstreamContractError(
            "UPSTREAM MOVED: {0} redirected off-host to {1} ({2}, {3}); the "
            "endpoint has probably moved".format(url, final, ctype or "no type",
                                                 human_bytes(len(body))))
    if looks_html:
        raise UpstreamContractError(
            "UPSTREAM MOVED: {0} returned {1} ({2}) where {3} was expected{4}"
            .format(url, ctype or "HTML", human_bytes(len(body)), expect,
                    "" if final == url else " after a redirect to " + final))


# Retries for a connection that failed in transit. Until 2026-12-23 there were
# none, and at least three scheduled runs in the three weeks before it lost
# every surface map to a single "Network is unreachable" on one day listing.
# The budget is per host and per process: a real outage must not turn 19 slots
# x 5 channels x 10 candidate frames into an hour of polite sleeping.
RETRY_DELAYS_S = (2.0, 6.0)
RETRY_BUDGET_S = 150.0
_retry_spent: dict = {}


def _is_transient(exc: BaseException) -> bool:
    """Worth asking again? 5xx and 429 are; any other HTTP answer is final."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    # URLError wraps DNS, refused and unreachable; socket.timeout and
    # ConnectionError are OSErrors. A bad certificate is one too, but it will
    # be just as bad in two seconds.
    if isinstance(getattr(exc, "reason", exc), ssl.SSLCertVerificationError):
        return False
    return isinstance(exc, (OSError, http.client.IncompleteRead,
                            http.client.BadStatusLine))


def _get_once(url: str, timeout: float, prefer_ipv4: bool
              ) -> "tuple[bytes, dict]":
    req = urllib.request.Request(url, headers=HEADERS)
    with contextlib.ExitStack() as stack:
        if prefer_ipv4:
            stack.enter_context(_ipv4_only())
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            headers = {k.lower(): v for k, v in resp.headers.items()}
            headers["x-final-url"] = resp.geturl()
    return body, headers


def _get_with_retry(url: str, timeout: float, prefer_ipv4: bool
                    ) -> "tuple[bytes, dict]":
    host = urllib.parse.urlparse(url).hostname or ""
    for attempt in range(len(RETRY_DELAYS_S) + 1):
        t0 = time.monotonic()
        try:
            return _get_once(url, timeout, prefer_ipv4)
        except Exception as exc:                              # noqa: BLE001
            if attempt:
                _retry_spent[host] += time.monotonic() - t0
            if attempt == len(RETRY_DELAYS_S) or not _is_transient(exc):
                raise
            spent = _retry_spent.setdefault(host, 0.0)
            if spent >= RETRY_BUDGET_S:
                raise
            delay = RETRY_DELAYS_S[attempt]
            # Printed, never swallowed (footgun 32).
            print("  retry {0}/{1} in {2:.0f} s: {3}: {4}".format(
                attempt + 1, len(RETRY_DELAYS_S), delay, url, exc))
            time.sleep(delay)
            _retry_spent[host] = spent + delay
    raise AssertionError("unreachable")                       # pragma: no cover


def http_get_full(url: str, timeout: float = 30.0, prefer_ipv4: bool = False,
                  expect: Optional[str] = None) -> "tuple[bytes, dict]":
    """(body, lowercased response headers).

    The headers matter for the SDO ``latest_*.jpg`` fallback: that URL carries
    no timestamp in its name, so ``Last-Modified`` is the only honest source
    for the observation time.  (The browser cannot read it -- sdo.gsfc has no
    CORS -- but a server-side fetch can.)

    ``prefer_ipv4`` works around a host whose AAAA record black-holes; see
    _ipv4_only.  Opt-in, because it is a real (if small) loss of function.

    ``expect`` ("json" or "text") turns an off-host redirect or an HTML body
    into an :class:`UpstreamContractError`. The final URL is returned in the
    headers as ``x-final-url``.

    A transient failure is retried (``_get_with_retry``); an answer the server
    meant, such as a 404 or a moved endpoint, is not.
    """
    body, headers = _get_with_retry(url, timeout, prefer_ipv4)
    if expect:
        _check_contract(url, headers["x-final-url"], body, headers, expect)
    return body, headers


def http_get(url: str, timeout: float = 30.0) -> bytes:
    return http_get_full(url, timeout)[0]


def http_size(url: str, timeout: float = 15.0) -> Optional[int]:
    """Byte size of a remote file, or None if it is not there.

    Exists so ``validate --url`` can assert that every file a manifest names
    is actually served without downloading it: the published texture tree is
    ~28 MB across 110 files, and confirming presence is not worth 28 MB.

    HEAD first -- GitHub Pages answers it with a real ``Content-Length``.  The
    fallback is a one-byte ranged GET, because a HEAD is the request origins
    are most likely to refuse (CCMC DONKI 403s a HEAD and 200s the identical
    GET, per the data-sources notes), and a 206 carries ``Content-Range``
    whose total after the slash is the true size.  A 200 to the ranged request
    means the origin ignored the range, so the body length is the size.

    None means "could not be confirmed present", which is what the caller
    reports -- deliberately NOT distinguished from a 404, because for a
    publish decision an unreachable file and a missing one have the same
    consequence for the guest.
    """
    req = urllib.request.Request(url, headers=HEADERS, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            n = resp.headers.get("content-length")
            if n is not None:
                return int(n)
            return len(resp.read())
    except Exception:                                          # noqa: BLE001
        pass
    req = urllib.request.Request(
        url, headers=dict(HEADERS, Range="bytes=0-0"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            rng = resp.headers.get("content-range") or ""
            total = rng.rpartition("/")[2].strip()
            if total.isdigit():
                return int(total)
            body = resp.read()
            if resp.status == 200:
                return len(body)
            # A 206 with no parseable Content-Range still proves the file is
            # there and non-empty, which is all this check is for.
            return len(body) or None
    except Exception:                                          # noqa: BLE001
        return None


def http_get_text(url: str, timeout: float = 30.0) -> str:
    """A plain-text product (srs.txt). Not for HTML scraping."""
    return http_get_full(url, timeout, expect="text")[0].decode(
        "utf-8", errors="replace")


def http_get_json(url: str, timeout: float = 30.0) -> Any:
    return json.loads(http_get_full(url, timeout, expect="json")[0].decode(
        "utf-8", errors="replace"))


def quiet_unlink(*paths: Optional[Path]) -> None:
    """Best-effort delete; ignore missing / locked files (Windows sharing)."""
    for p in paths:
        try:
            if p is not None and Path(p).exists():
                Path(p).unlink()
        except OSError:
            pass


def prune_dirs(parent: Path, keep: int) -> List[Path]:
    """Keep the ``keep`` most recently modified subdirectories of ``parent``."""
    import shutil
    parent = Path(parent)
    if not parent.is_dir():
        return []
    subs = sorted((p for p in parent.iterdir() if p.is_dir()),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    removed = []
    for p in subs[keep:]:
        shutil.rmtree(p, ignore_errors=True)
        removed.append(p)
    return removed


def human_bytes(n: int) -> str:
    if n < 1024:
        return "{0} B".format(n)
    if n < 1024 * 1024:
        return "{0:.1f} KB".format(n / 1024.0)
    return "{0:.2f} MB".format(n / (1024.0 * 1024.0))


def iter_files(root: Path) -> Iterable[Path]:
    for p in sorted(Path(root).rglob("*")):
        if p.is_file():
            yield p
