#!/usr/bin/env python3
"""Lossless archive of a full routes/part_N/ shard, and index rows from it.

A part holds up to 100,000 routes as {id}.json + {id}.gpx files (~28 GiB). Once a
part is full we only need its files to (re)compute index.csv, so it is archived:

  part_N.gpx.xz       stream of GPX records, the track stored as numbers (see below)
  part_N.json.tar.xz  tar of the {id}.json files

GPX record: every .gpx was written by download_komoot.build_gpx with fixed number
formats (lat/lon %.7f, ele %.1f, time to the second), so its points are stored as
integer columns (lat/lon x1e7, ele x10, epoch seconds), delta + zigzag + varint
coded, plus the header/footer text verbatim. A record is kept only if decoding it
gives back the original file byte for byte; anything else is stored raw. Together
with xz -9e this is ~40x smaller than the files (vs ~20x for tar + xz).

The part folder is deleted only after both archives were written, fsynced and read
back from disk: every JSON member must match the sha256 of its file, every GPX
record the sha256 of the record whose byte-exact decoding to the original file
was checked when it was encoded.

stdlib only (plus the xz binary for multi-threaded compression).
"""
import calendar
import collections
import concurrent.futures as cf
import fcntl
import hashlib
import io
import itertools
import lzma
import multiprocessing
import os
import re
import shutil
import signal
import subprocess
import tarfile
import time

GPX_SUFFIX = ".gpx.xz"
JSON_SUFFIX = ".json.tar.xz"
TMP_SUFFIX = ".tmp"
MAGIC = b"KGPX1\n"
KIND_RAW = 0
KIND_POINTS = 1

MIN_FREE_BYTES = int(os.environ.get("KOMOOT_ARCHIVE_MIN_FREE_GB", "50")) * 2**30
# archives must be smaller than this share of the folder (checked for big folders)
MAX_ARCHIVE_RATIO = 0.25
RATIO_CHECK_MIN_BYTES = 64 * 2**20
CPU = os.cpu_count() or 2
WORKERS = int(os.environ.get("KOMOOT_ARCHIVE_WORKERS", str(max(1, CPU - 2))))
XZ_THREADS = int(os.environ.get("KOMOOT_XZ_THREADS", str(max(1, CPU // 2))))
XZ_LEVEL = "-9e"
CHUNK = 50               # routes per worker task
WINDOW = 4               # tasks in flight per worker
TIME_CACHE_MAX = 100_000  # minute <-> epoch memo entries before it is cleared

NAME_RE = re.compile(r"^(\d+)\.(json|gpx)$")
PT = re.compile(
    r'<trkpt lat="(-?\d+)\.(\d{7})" lon="(-?\d+)\.(\d{7})">'
    r'(?:<ele>(-?\d+)\.(\d)</ele>)?'
    r'(?:<time>(\d{4}-\d\d-\d\dT\d\d:\d\d):(\d\d)Z</time>)?</trkpt>')
LAST_PT = re.compile(r'<trkpt lat="(-?\d+\.\d+)" lon="(-?\d+\.\d+)">')
OPEN = "<trkseg>\n      "
CLOSE = "\n    </trkseg>"
SEP = "\n      "

_epoch_of_minute = {}
_minute_of_epoch = {}


class ArchiveError(Exception):
    pass


def free_bytes(path):
    return shutil.disk_usage(path).free


def log(msg):
    print(f"[archive] {msg}", flush=True)


# ---------------------------------------------------------------- varints
def _put(out, vals):
    ap = out.append
    for v in vals:
        while v > 127:
            ap((v & 127) | 128)
            v >>= 7
        ap(v)


def _get(buf, pos, n):
    res = []
    ap = res.append
    for _ in range(n):
        b = buf[pos]
        pos += 1
        if b < 128:
            ap(b)
            continue
        v = b & 127
        s = 7
        while True:
            b = buf[pos]
            pos += 1
            v |= (b & 127) << s
            if b < 128:
                break
            s += 7
        ap(v)
    return res, pos


def _zz(v):
    return (v << 1) ^ (v >> 63)


def _unzz(v):
    return (v >> 1) ^ -(v & 1)


def _deltas(vals):
    prev = 0
    out = []
    for v in vals:
        out.append(_zz(v - prev))
        prev = v
    return out


def _undeltas(vals):
    return list(itertools.accumulate(_unzz(v) for v in vals))


# ---------------------------------------------------------------- number text
def _fmt7(v):
    if v < 0:
        v = -v
        return f"-{v // 10000000}.{v % 10000000:07d}"
    return f"{v // 10000000}.{v % 10000000:07d}"


def _fmt1(v):
    if v < 0:
        v = -v
        return f"-{v // 10}.{v % 10}"
    return f"{v // 10}.{v % 10}"


def _minute_epoch(prefix):
    v = _epoch_of_minute.get(prefix)
    if v is None:
        if len(_epoch_of_minute) > TIME_CACHE_MAX:
            _epoch_of_minute.clear()
        v = calendar.timegm(time.strptime(prefix, "%Y-%m-%dT%H:%M"))
        _epoch_of_minute[prefix] = v
    return v


def _fmt_time(t):
    m = t // 60
    p = _minute_of_epoch.get(m)
    if p is None:
        if len(_minute_of_epoch) > TIME_CACHE_MAX:
            _minute_of_epoch.clear()
        p = time.strftime("%Y-%m-%dT%H:%M", time.gmtime(m * 60))
        _minute_of_epoch[m] = p
    return f"{p}:{t % 60:02d}"


# ---------------------------------------------------------------- GPX codec
def _encode_points(text):
    """build_gpx text -> KIND_POINTS payload, or None if the layout is unknown."""
    i = text.find(OPEN)
    j = text.rfind(CLOSE)
    if i < 0 or j < i + len(OPEN):
        return None
    head, foot = text[:i + len(OPEN)], text[j:]
    pts = PT.findall(text, i + len(OPEN), j)
    lat = [int(p[0] + p[1]) for p in pts]
    lon = [int(p[2] + p[3]) for p in pts]
    ele = []
    tim = []
    flags = []
    for p in pts:
        f = 0
        if p[4]:
            f = 1
            ele.append(int(p[4] + p[5]))
        if p[6]:
            f |= 2
            tim.append(_minute_epoch(p[6]) + int(p[7]))
        flags.append(f)
    runs = []
    for f, grp in itertools.groupby(flags):
        runs += [f, sum(1 for _ in grp)]
    hb, fb = head.encode(), foot.encode()
    out = bytearray()
    _put(out, [len(hb)])
    out += hb
    _put(out, [len(fb)])
    out += fb
    n = len(pts)
    _put(out, [n])
    if n:
        _put(out, [_zz(lat[0]), _zz(lon[0]), _zz(lat[-1]), _zz(lon[-1])])
    _put(out, [len(runs) // 2])
    _put(out, runs)
    _put(out, _deltas(lat))
    _put(out, _deltas(lon))
    _put(out, _deltas(ele))
    _put(out, _deltas(tim))
    return bytes(out)


def _points_header(buf):
    """-> (head, foot, n, first, last, pos after the first/last block)."""
    (hl,), pos = _get(buf, 0, 1)
    head = buf[pos:pos + hl].decode()
    pos += hl
    (fl,), pos = _get(buf, pos, 1)
    foot = buf[pos:pos + fl].decode()
    pos += fl
    (n,), pos = _get(buf, pos, 1)
    first = last = None
    if n:
        v, pos = _get(buf, pos, 4)
        first = (_unzz(v[0]), _unzz(v[1]))
        last = (_unzz(v[2]), _unzz(v[3]))
    return head, foot, n, first, last, pos


def _decode_points(buf):
    head, foot, n, _, _, pos = _points_header(buf)
    (nr,), pos = _get(buf, pos, 1)
    runs, pos = _get(buf, pos, 2 * nr)
    flags = []
    for k in range(nr):
        flags += [runs[2 * k]] * runs[2 * k + 1]
    lat, pos = _get(buf, pos, n)
    lon, pos = _get(buf, pos, n)
    ne = sum(1 for f in flags if f & 1)
    nt = sum(1 for f in flags if f & 2)
    ele, pos = _get(buf, pos, ne)
    tim, pos = _get(buf, pos, nt)
    if pos != len(buf):
        raise ArchiveError("trailing bytes in GPX record")
    lat, lon, ele, tim = _undeltas(lat), _undeltas(lon), _undeltas(ele), _undeltas(tim)
    out = []
    ei = ti = 0
    for k in range(n):
        f = flags[k]
        s = f'<trkpt lat="{_fmt7(lat[k])}" lon="{_fmt7(lon[k])}">'
        if f & 1:
            s += f"<ele>{_fmt1(ele[ei])}</ele>"
            ei += 1
        if f & 2:
            s += f"<time>{_fmt_time(tim[ti])}Z</time>"
            ti += 1
        out.append(s + "</trkpt>")
    return head + SEP.join(out) + foot


def encode_gpx(data):
    """GPX file bytes -> (kind, payload). KIND_POINTS only when decoding it gives
    back exactly `data`; otherwise the bytes are stored raw (KIND_RAW)."""
    try:
        text = data.decode("utf-8")
        payload = _encode_points(text)
        if payload is not None and _decode_points(payload).encode("utf-8") == data:
            return KIND_POINTS, payload
    except (UnicodeDecodeError, ValueError, IndexError, OverflowError, ArchiveError):
        pass
    return KIND_RAW, bytes(data)


def decode_gpx(kind, payload):
    """(kind, payload) -> the original GPX file bytes."""
    if kind == KIND_RAW:
        return bytes(payload)
    if kind == KIND_POINTS:
        return _decode_points(payload).encode("utf-8")
    raise ArchiveError(f"unknown GPX record kind {kind}")


def gpx_end(kind, payload):
    """Last track point (lat, lng) of a record, or None."""
    if kind == KIND_POINTS:
        last = _points_header(payload)[4]
        return None if last is None else (float(_fmt7(last[0])), float(_fmt7(last[1])))
    return last_point(bytes(payload).decode("utf-8", "replace"))


def last_point(text):
    """Last <trkpt lat lon> of GPX text as floats, or None."""
    i = text.rfind("<trkpt ")
    m = LAST_PT.match(text, i) if i >= 0 else None
    if m is None:
        return None
    return float(m.group(1)), float(m.group(2))


def gpx_file_end(path, tail=65536):
    """Last track point of a .gpx file read from its tail, or None (no file)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - tail))
            return last_point(f.read().decode("utf-8", "replace"))
    except OSError:
        return None


# ---------------------------------------------------------------- record stream
def _record_bytes(tid, kind, payload):
    out = bytearray()
    _put(out, [tid])
    out.append(kind)
    _put(out, [len(payload)])
    return bytes(out) + payload


def _record_sha(kind, payload):
    h = hashlib.sha256(bytes([kind]))
    h.update(payload)
    return h.digest()


def _read_varint(f, first=None):
    v = s = 0
    b = first
    while True:
        if b is None:
            b = f.read(1)
            if not b:
                raise ArchiveError("truncated varint")
        v |= (b[0] & 127) << s
        if b[0] < 128:
            return v
        s += 7
        b = None


def iter_gpx_records(path):
    """Yield (id, kind, payload) from a part_N.gpx.xz archive. Any damage
    (truncation, bad xz data, bad layout) raises ArchiveError."""
    try:
        with lzma.open(path, "rb") as raw:
            f = io.BufferedReader(raw, 1 << 20)
            if f.read(len(MAGIC)) != MAGIC:
                raise ArchiveError(f"{path}: bad magic")
            while True:
                first = f.read(1)
                if not first:                  # clean end of the xz stream
                    return
                tid = _read_varint(f, first)
                kind = f.read(1)
                if not kind:
                    raise ArchiveError(f"{path}: truncated record {tid}")
                n = _read_varint(f)
                payload = f.read(n)
                if len(payload) != n:
                    raise ArchiveError(f"{path}: truncated record {tid}")
                yield tid, kind[0], payload
    except (lzma.LZMAError, EOFError, OSError) as e:
        raise ArchiveError(f"{path}: {e}") from e


def iter_json_members(path):
    """Yield (id, json bytes) from a part_N.json.tar.xz archive. Any damage raises
    ArchiveError."""
    try:
        with lzma.open(path, "rb") as raw, tarfile.open(fileobj=raw, mode="r|") as tar:
            for m in tar:
                mm = NAME_RE.match(m.name)
                if not m.isfile() or not mm or mm.group(2) != "json":
                    raise ArchiveError(f"{path}: unexpected member {m.name}")
                yield int(mm.group(1)), tar.extractfile(m).read()
    except (lzma.LZMAError, tarfile.TarError, EOFError, OSError) as e:
        raise ArchiveError(f"{path}: {e}") from e


# ---------------------------------------------------------------- paths
def archive_paths(part_dir):
    return part_dir + GPX_SUFFIX, part_dir + JSON_SUFFIX


def _exists(path):
    """True/False for present/absent; any other stat error (EIO, ESTALE) raises,
    so a flaky filesystem is never mistaken for "no archive"."""
    try:
        os.stat(path)
        return True
    except FileNotFoundError:
        return False


def is_archived(part_dir):
    return all(_exists(p) for p in archive_paths(part_dir))


class _PartLock:
    """Exclusive per-part lock (flock on part_N.lock: held per open file, so it
    also separates two threads of one process; freed when the process dies), so
    two archivers never work on one part."""

    def __init__(self, part_dir):
        self.path = part_dir + ".lock"
        self.f = None

    def __enter__(self):
        self.f = open(self.path, "a+")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            self.f.close()
            raise ArchiveError(f"{self.path}: part is busy in another process") from e
        return self

    def __exit__(self, *exc):
        self.f.close()                       # closing releases the lock


def list_part(part_dir):
    """-> (json ids, gpx ids, total bytes); raises on any unexpected entry."""
    js, gp = set(), set()
    total = 0
    with os.scandir(part_dir) as it:
        for e in it:
            m = NAME_RE.match(e.name)
            if not m or not e.is_file(follow_symlinks=False):
                raise ArchiveError(f"{part_dir}: unexpected entry {e.name!r}")
            (js if m.group(2) == "json" else gp).add(int(m.group(1)))
            total += e.stat(follow_symlinks=False).st_size
    return js, gp, total


# ---------------------------------------------------------------- workers
def _worker_init():
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)


def _read(path):
    with open(path, "rb") as f:
        return f.read()


def _work(args):
    """Encode one chunk of routes. -> list of
    (id, json bytes|None, json sha|None, kind|None, payload|None, record sha|None, row|None)."""
    part_dir, ids, has_json, has_gpx, row_fn = args
    out = []
    for tid in ids:
        jb = jsha = kind = payload = rsha = row = None
        end = None
        if tid in has_gpx:
            # encode_gpx keeps KIND_POINTS only if it decodes back to these bytes
            kind, payload = encode_gpx(_read(os.path.join(part_dir, f"{tid}.gpx")))
            rsha = _record_sha(kind, payload)
            end = gpx_end(kind, payload)
        if tid in has_json:
            jb = _read(os.path.join(part_dir, f"{tid}.json"))
            jsha = hashlib.sha256(jb).digest()
            row = row_fn(tid, jb, end) if row_fn else None
        out.append((tid, jb, jsha, kind, payload, rsha, row))
    return out


def _row_work(args):
    """Index rows for one chunk, straight from the folder (no encoding)."""
    part_dir, ids, has_gpx, row_fn = args      # ids: routes with a .json
    rows = []
    for tid in ids:
        end = gpx_file_end(os.path.join(part_dir, f"{tid}.gpx")) if tid in has_gpx else None
        row = row_fn(tid, _read(os.path.join(part_dir, f"{tid}.json")), end)
        if row:
            rows.append(row)
    return rows


def _executor():
    """Spawned workers: no threads or open pipes inherited from the merger, and a
    worker that dies raises BrokenProcessPool instead of hanging."""
    return cf.ProcessPoolExecutor(max_workers=WORKERS, initializer=_worker_init,
                                  mp_context=multiprocessing.get_context("spawn"))


def _chunks(ids):
    ids = sorted(ids)
    return [ids[k:k + CHUNK] for k in range(0, len(ids), CHUNK)]


def _windowed(ex, fn, tasks):
    """map with at most WORKERS*WINDOW tasks in flight, results in task order."""
    pending = collections.deque()
    it = iter(tasks)
    for t in itertools.islice(it, max(1, WORKERS * WINDOW)):
        pending.append(ex.submit(fn, t))
    while pending:
        res = pending.popleft().result()
        nxt = next(it, None)
        if nxt is not None:
            pending.append(ex.submit(fn, nxt))
        yield res


# ---------------------------------------------------------------- write + verify
def _xz(out_path):
    f = open(out_path, "wb")
    try:
        # own session: Ctrl+C / SIGTERM stop the merge cleanly instead of killing xz
        p = subprocess.Popen(["xz", XZ_LEVEL, f"-T{XZ_THREADS}", "-c"],
                             stdin=subprocess.PIPE, stdout=f, start_new_session=True)
    except BaseException:
        f.close()
        raise
    return p, f


def _finish_xz(p, f):
    p.stdin.close()
    rc = p.wait()
    f.flush()
    os.fsync(f.fileno())
    f.close()
    if rc != 0:
        raise ArchiveError(f"xz exited with {rc}")


def _fsync_dir(d):
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _remove(*paths):
    for p in paths:
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


def verify_archive(part_dir, json_sha, gpx_sha, gpx_path=None, json_path=None):
    """Read both archives back from disk; every id must be there exactly once with
    the expected sha256. Raises ArchiveError on any difference."""
    g_final, j_final = archive_paths(part_dir)
    gpx_path, json_path = gpx_path or g_final, json_path or j_final
    for p in (gpx_path, json_path):
        if os.path.getsize(p) <= 0:
            raise ArchiveError(f"{p}: empty archive")
    seen = set()
    for tid, kind, payload in iter_gpx_records(gpx_path):
        if kind not in (KIND_RAW, KIND_POINTS):
            raise ArchiveError(f"{gpx_path}: record {tid} has unknown kind {kind}")
        if tid in seen or gpx_sha.get(tid) != _record_sha(kind, payload):
            raise ArchiveError(f"{gpx_path}: record {tid} does not match")
        seen.add(tid)
    if seen != set(gpx_sha):
        raise ArchiveError(f"{gpx_path}: {len(set(gpx_sha) - seen)} GPX missing")
    seen = set()
    for tid, data in iter_json_members(json_path):
        if tid in seen or json_sha.get(tid) != hashlib.sha256(data).digest():
            raise ArchiveError(f"{json_path}: member {tid} does not match")
        seen.add(tid)
    if seen != set(json_sha):
        raise ArchiveError(f"{json_path}: {len(set(json_sha) - seen)} JSON missing")


def _delete_part(part_dir, js, gp):
    for tid in js:
        os.remove(os.path.join(part_dir, f"{tid}.json"))
    for tid in gp:
        os.remove(os.path.join(part_dir, f"{tid}.gpx"))
    try:
        os.rmdir(part_dir)
    except OSError as e:
        raise ArchiveError(f"{part_dir}: archived but folder not empty ({e})")


def _resume_delete(part_dir):
    """Both archives exist (verified before they got their final names) next to a
    folder: an earlier run stopped while deleting. Every file left must be in the
    archive with the same bytes; only then the folder is deleted."""
    g, j = archive_paths(part_dir)
    js, gp, _ = list_part(part_dir)
    left_g, left_j = set(gp), set(js)
    for tid, kind, payload in iter_gpx_records(g):
        if tid in left_g:
            if decode_gpx(kind, payload) != _read(os.path.join(part_dir, f"{tid}.gpx")):
                raise ArchiveError(f"{part_dir}/{tid}.gpx differs from its archive")
            left_g.discard(tid)
    for tid, data in iter_json_members(j):
        if tid in left_j:
            if data != _read(os.path.join(part_dir, f"{tid}.json")):
                raise ArchiveError(f"{part_dir}/{tid}.json differs from its archive")
            left_j.discard(tid)
    if left_g or left_j:
        raise ArchiveError(f"{part_dir}: {len(left_g) + len(left_j)} files missing "
                           f"from its archive")
    _delete_part(part_dir, js, gp)


def _write_archives(ex, tasks, procs, mtime, should_stop):
    """Stream encoded chunks into the two xz pipes. -> (json_sha, gpx_sha, rows,
    raw GPX count), or None if should_stop() turned true."""
    (gp_proc, gp_file), (js_proc, js_file) = procs
    json_sha, gpx_sha, rows = {}, {}, []
    raw = 0
    stopped = False
    gp_proc.stdin.write(MAGIC)
    tar = tarfile.open(fileobj=js_proc.stdin, mode="w|", format=tarfile.GNU_FORMAT)
    for chunk in _windowed(ex, _work, tasks):
        for tid, jb, jsha, kind, payload, rsha, row in chunk:
            if payload is not None:
                gp_proc.stdin.write(_record_bytes(tid, kind, payload))
                gpx_sha[tid] = rsha
                raw += kind == KIND_RAW
            if jb is not None:
                ti = tarfile.TarInfo(f"{tid}.json")
                ti.size = len(jb)
                ti.mode = 0o644
                ti.mtime = mtime
                tar.addfile(ti, io.BytesIO(jb))
                json_sha[tid] = jsha
            if row:
                rows.append(row)
        if should_stop and should_stop():
            stopped = True
            break
    tar.close()
    _finish_xz(gp_proc, gp_file)
    _finish_xz(js_proc, js_file)
    return None if stopped else (json_sha, gpx_sha, rows, raw)


def archive_part(part_dir, row_fn=None, should_stop=None):
    """Archive part_dir and delete it. Returns ("archived", rows) or
    ("resumed", None) when an earlier run had archived it already.
    Raises ArchiveError (folder kept, temp files removed) on any problem;
    returns ("stopped", None) if should_stop() turned true mid-way."""
    with _PartLock(part_dir):
        return _archive_locked(part_dir, row_fn, should_stop)


def _archive_locked(part_dir, row_fn, should_stop):
    g_final, j_final = archive_paths(part_dir)
    g_tmp, j_tmp = g_final + TMP_SUFFIX, j_final + TMP_SUFFIX
    _remove(g_tmp, j_tmp)
    if is_archived(part_dir):
        _resume_delete(part_dir)
        return "resumed", None
    # a lone final archive (crash between the two renames, folder still complete)
    # is never deleted here: the os.replace below overwrites it

    if shutil.which("xz") is None:
        raise ArchiveError("xz binary not found")
    js, gp, total = list_part(part_dir)
    if not js and not gp:
        raise ArchiveError(f"{part_dir}: empty folder")
    need = MIN_FREE_BYTES + int(total * MAX_ARCHIVE_RATIO)
    free = free_bytes(os.path.dirname(part_dir) or ".")
    if free < need:
        raise ArchiveError(f"{part_dir}: only {free / 2**30:.1f} GiB free, "
                           f"need {need / 2**30:.1f} GiB")

    t0 = time.time()
    tasks = ((part_dir, c, js.intersection(c), gp.intersection(c), row_fn)
             for c in _chunks(js | gp))
    procs = []
    try:
        with _executor() as ex:
            procs.append(_xz(g_tmp))
            procs.append(_xz(j_tmp))
            try:
                res = _write_archives(ex, tasks, procs, int(t0), should_stop)
            except BaseException:
                ex.shutdown(wait=False, cancel_futures=True)
                raise
        if res is None:
            _remove(g_tmp, j_tmp)
            return "stopped", None
        json_sha, gpx_sha, rows, raw = res
        if set(json_sha) != js or set(gpx_sha) != gp:
            raise ArchiveError(f"{part_dir}: encoded set differs from the folder")
        size = os.path.getsize(g_tmp) + os.path.getsize(j_tmp)
        if total >= RATIO_CHECK_MIN_BYTES and size > total * MAX_ARCHIVE_RATIO:
            raise ArchiveError(f"{part_dir}: archive {size} B is not small vs {total} B")
        verify_archive(part_dir, json_sha, gpx_sha, g_tmp, j_tmp)
        os.replace(j_tmp, j_final)
        os.replace(g_tmp, g_final)
        _fsync_dir(os.path.dirname(part_dir) or ".")
    except BaseException:
        for p, f in procs:
            if p.poll() is None:
                p.kill()
                p.wait()
            try:
                p.stdin.close()
            except OSError:
                pass
            f.close()
        _remove(g_tmp, j_tmp)
        raise
    _delete_part(part_dir, js, gp)
    log(f"{os.path.basename(part_dir)}: {len(js)} json + {len(gp)} gpx "
        f"({raw} gpx stored raw), {total / 2**30:.2f} GiB -> {size / 2**30:.3f} GiB "
        f"({total / max(size, 1):.0f}x) in {time.time() - t0:.0f}s, folder deleted")
    return "archived", rows


def rows_from_archive(part_dir, row_fn):
    """Index rows of an archived part, streamed in memory (nothing written).
    Single process: a full --reset-index rebuild reads the parts one by one."""
    g, j = archive_paths(part_dir)
    ends = {tid: gpx_end(kind, payload) for tid, kind, payload in iter_gpx_records(g)}
    rows = []
    for tid, data in iter_json_members(j):
        row = row_fn(tid, data, ends.get(tid))
        if row:
            rows.append(row)
    return rows


def rows_from_folder(part_dir, row_fn, skip_ids=(), listing=None):
    """Index rows of a part folder (json + GPX last point), ids in skip_ids skipped.
    listing = (json ids, gpx ids) from list_part, to avoid listing twice."""
    js, gp = listing if listing is not None else list_part(part_dir)[:2]
    todo = js - set(skip_ids)
    if not todo:
        return []
    tasks = [(part_dir, c, gp.intersection(c), row_fn) for c in _chunks(todo)]
    if len(tasks) == 1:
        return _row_work(tasks[0])
    rows = []
    with _executor() as ex:
        for chunk in _windowed(ex, _row_work, tasks):
            rows += chunk
    return rows
